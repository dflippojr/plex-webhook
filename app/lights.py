"""Light control backends.

Two device brands, each with a hybrid local-first / cloud-fallback strategy,
and one hub:

- Govee: try LAN control (UDP) first, fall back to the Govee Cloud API.
- Tuya (Gosund-based smart plugs/bulbs): try local control via `tinytuya`
  first, fall back to the Tuya Cloud API.
- hass: a light behind a Home Assistant hub, through its REST API.

Credentials come from two places (see SETUP.md):
- Environment variables (`.env`, loaded via docker-compose `env_file`):
  GOVEE_API_KEY, TUYA_ACCESS_ID, TUYA_ACCESS_KEY, HASS_URL, HASS_TOKEN.
- config/devices.secrets.yaml (gitignored): per-device local_key/ip for
  Tuya devices, and optionally a static ip for Govee devices whose LAN
  discovery isn't reliable. See config/devices.secrets.yaml.example.
  Live room mapping (Plex client UUIDs, device ids) is local
  config/rooms.yaml, also gitignored; start from rooms.yaml.example.

Every public apply() call is defensive: missing credentials, unreachable
devices, unknown device ids, and library/network errors are all caught
and logged as warnings. Nothing here may raise, and this module must keep
working with zero real devices configured (the case today).

apply() returns a LightResult instead of None so callers can audit what
happened. Outcomes are transport evidence only, never observed bulb state:

- command_sent: UDP datagrams left this host (Govee LAN has no acknowledgement)
- request_accepted_by_transport: the local device or cloud API answered without error
- unconfirmed: the call returned but nothing establishes acceptance
- failed / skipped: an attempt errored, or could not be tried at all

Results carry fixed reason codes, transport names and credential-source kinds
only. Never put keys, tokens, library responses or exception text in them.

LIGHT_BACKEND=fake (app.settings) swaps every brand for FakeController, an
offline stand-in for the verify stages in docs/ui-testing.md: it sends nothing,
opens no socket and records each command it would have sent. Startup refuses it
while any device key or device secret is loaded (fake_backend_refusal).
"""

import json
import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, replace
from functools import partial
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import yaml

from app.rooms import DEFAULT_DIM_PERCENT, DEFAULT_RESTORE_PERCENT

logger = logging.getLogger("plex-webhook")

# --- tunables -----------------------------------------------------------

# Tuya data points. Unverified on real hardware (#4): override per light with
# `switch_dp` / `brightness_dp` in rooms.yaml. The cloud API uses fixed codes instead.
TUYA_DEFAULT_SWITCH_DP = 1
TUYA_DEFAULT_BRIGHTNESS_DP = 3
TUYA_CLOUD_SWITCH_CODE = "switch_1"
TUYA_CLOUD_BRIGHTNESS_CODE = "bright_value_v2"
TUYA_RAW_MIN, TUYA_RAW_MAX = 10, 1000


# Set from Settings at service startup (configure); the defaults match Settings'.
STATE_READ_TIMEOUT_S = 2.0

GOVEE_LAN_SCAN_PORT = 4001          # multicast scan request target port
GOVEE_LAN_SCAN_MULTICAST_ADDR = "239.255.255.250"
GOVEE_LAN_LISTEN_PORT = 4002        # devices reply here
GOVEE_LAN_CONTROL_PORT = 4003       # unicast control commands go here
GOVEE_LAN_SCAN_TIMEOUT_S = 2.0
GOVEE_DISCOVERY_TTL_S = 900         # how long a discovered address is reused
GOVEE_DISCOVERY_MISS_TTL_S = 60     # how long a device that didn't answer is not scanned for again
# Only RFC 1918 device addresses; is_private also includes special-use ranges.
GOVEE_LAN_PRIVATE_NETWORKS = tuple(IPv4Network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))

GOVEE_CLOUD_API_URL = "https://developer-api.govee.com/v1/devices/control"
GOVEE_CLOUD_STATE_URL = "https://developer-api.govee.com/v1/devices/state"

SECRETS_PATH = Path("/config/devices.secrets.yaml")

# Home Assistant: only `light.` entity ids that are safe in a URL path (fullmatch: no trailing newline).
HASS_ENTITY_ID = re.compile(r"light\.[a-z0-9_]+")
HASS_BRIGHTNESS_MAX = 255
HASS_COMMAND_TIMEOUT_S = 5


# --- secrets loading (cached) --------------------------------------------

_secrets_cache = None


def configure(secrets_path: Path, read_timeout_s: float, backend: str = "real", record_path=None,
              dry_run: bool = False) -> None:
    """Apply the service's settings; the device secrets are read again on next use.

    ``backend="fake"`` routes every brand to a new FakeController that appends its commands to
    ``record_path`` (when given); anything else restores the real controllers. ``dry_run`` puts
    a DryRunController in front of whichever is selected.
    """
    global SECRETS_PATH, STATE_READ_TIMEOUT_S, _secrets_cache, _fake_controller, _rehearsal
    SECRETS_PATH, STATE_READ_TIMEOUT_S, _secrets_cache = Path(secrets_path), read_timeout_s, None
    _fake_controller = FakeController(record_path) if backend == "fake" else None
    _rehearsal = {} if dry_run else None


SENT_OUTCOMES = ("command_sent", "request_accepted_by_transport", "unconfirmed")


@dataclass(frozen=True)
class Attempt:
    """One transport try. Truthy when it ended the light's work (no fallback needed)."""

    transport: str
    outcome: str
    reason: str
    credential_source: str = "none"
    progress: tuple = ()

    def __bool__(self):
        return self.outcome in SENT_OUTCOMES


@dataclass(frozen=True)
class LightResult:
    brand: str
    target_id: str | None
    transport: str
    credential_source: str
    outcome: str
    reason: str
    progress: tuple = ()
    attempts: tuple = ()


@dataclass(frozen=True)
class StateReading:
    """What a light reported: ``ok`` is False when it could not be read at all.

    ``transport`` names the step that answered (``lan``/``local``/``cloud``), else ``none``.
    """

    ok: bool
    on: bool | None = None
    brightness: int | None = None  # percent, 1-100
    transport: str = "none"
    # The colour temperature the light shows, and the warmest it can. None when it shows a colour
    # or has no colour temperature; only the hub and the fake backend report one.
    kelvin: int | None = None
    min_kelvin: int | None = None
    reason: str = ""  # why a light that answered is refused, as an audit reason code

    @staticmethod
    def failed():
        return StateReading(False)


def tuya_raw_to_percent(raw) -> int:
    """Tuya's 10-1000 scale to a 1-100 percent; out-of-range values are clamped."""
    return max(1, min(100, round(raw / 10)))


def tuya_percent_to_raw(percent) -> int:
    return max(TUYA_RAW_MIN, min(TUYA_RAW_MAX, int(percent * 10)))


def hass_brightness_to_percent(level) -> int:
    """Home Assistant's 0-255 brightness to a 1-100 percent (an on light is at least 1%)."""
    return max(1, min(100, round(level * 100 / HASS_BRIGHTNESS_MAX)))


def _level(action: str, brightness):
    if type(brightness) is int and 1 <= brightness <= 100:
        return brightness
    return DEFAULT_DIM_PERCENT if action == "dim" else DEFAULT_RESTORE_PERCENT


def _attempt_of(value, transport):
    """Accept the legacy bool a patched/old transport step may return."""
    if isinstance(value, Attempt):
        return value
    if value:
        return Attempt(transport, "unconfirmed", "result_unconfirmed")
    return Attempt(transport, "failed", "unexpected_error")


def _result(brand: str, light: dict, attempts: list) -> LightResult:
    """Collapse attempts: the terminal success, else the last failed attempt, else the last skip."""
    final = next((a for a in reversed(attempts) if a), None)
    if final is None:
        failed = [a for a in attempts if a.outcome == "failed"]
        final = (failed or attempts)[-1]
    return LightResult(brand, light.get("id"), final.transport, final.credential_source, final.outcome,
                       final.reason, final.progress, tuple(attempts))


def _brand_of(light: dict) -> str:
    brand = light.get("brand")
    return brand if isinstance(brand, str) and brand else "unknown"


def _fallback_result(brand: str, light: dict, outcome: str, reason: str) -> LightResult:
    attempt = Attempt("none", outcome, reason)
    return LightResult(brand, light.get("id"), "none", "none", outcome, reason, (), (attempt,))


def skipped_result(light: dict, reason: str) -> LightResult:
    """A light the dispatcher chose not to touch (off, changed by hand, nothing recorded)."""
    return _fallback_result(_brand_of(light), light, "skipped", reason)


def diagnostic_action(action: str) -> str:
    """Only known actions belong in failure diagnostics."""
    return action if action in ("dim", "restore") else "unknown"


# --- shared controller loops ----------------------------------------------


def _guarded_apply(brand: str, apply, action: str, light: dict, brightness, turn_on: bool) -> LightResult:
    """Run a controller's ``_apply``; a non-result or an exception becomes a fallback result."""
    try:
        result = apply(action, light, brightness, turn_on)
        if isinstance(result, LightResult):
            return result
        return _fallback_result(brand, light, "unconfirmed", "result_unconfirmed")
    except Exception:
        logger.warning(
            "reason=unexpected_controller_error brand=%s operation=apply action=%s id=%s",
            brand, diagnostic_action(action), light.get("id"),
        )
        return _fallback_result(brand, light, "failed", "unexpected_error")


def _apply_steps(brand: str, steps, action: str, light: dict, brightness, turn_on: bool) -> LightResult:
    """Try each ``(transport, step)`` in order until one ends the light's work."""
    device_id = light.get("id")
    name = light.get("name", device_id)
    brightness = _level(action, brightness)

    attempts = []
    for transport, step in steps:
        attempt = _attempt_of(step(light, brightness, turn_on), transport)
        attempts.append(attempt)
        if attempt:
            logger.info("%s[%s]: %s -> %sbrightness=%d%% (%s)", brand, transport, name,
                        "on, " if turn_on else "", brightness, device_id)
            return _result(brand, light, attempts)

    logger.warning(
        "reason=control_unavailable brand=%s operation=apply id=%s fallback=exhausted (could not control light)",
        brand, device_id,
    )
    return _result(brand, light, attempts)


def _read_steps(brand: str, steps, light: dict, timeout: float) -> StateReading:
    """The first ok reading from ``(transport, step)`` pairs, tagged with its transport. Never raises."""
    for transport, step in steps:
        try:
            reading = step(light, timeout)
        except Exception:
            logger.info("reason=state_read_failed brand=%s operation=read_state id=%s", brand, light.get("id"))
            continue
        if reading.ok:
            return replace(reading, transport=transport)
        if reading.reason:
            return reading
    return StateReading.failed()


def _load_secrets() -> dict:
    """Load config/devices.secrets.yaml, cached after first read.

    Missing file is expected (no credentials gathered yet) and just yields
    an empty mapping - not an error.
    """
    global _secrets_cache
    if _secrets_cache is not None:
        return _secrets_cache

    try:
        if not SECRETS_PATH.exists():
            logger.info("reason=secrets_missing operation=load_secrets fallback=no_local_credentials")
            _secrets_cache = {}
            return _secrets_cache
        with SECRETS_PATH.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        _secrets_cache = data.get("devices", {}) or {}
    except Exception:
        logger.warning("reason=secrets_load_failed operation=load_secrets fallback=no_local_credentials")
        _secrets_cache = {}

    return _secrets_cache


def _device_secret(device_id: str) -> dict:
    return _load_secrets().get(device_id, {}) or {}


# --- Govee ----------------------------------------------------------------

_clock = time.monotonic  # replaced in tests; only the discovery cache uses it

# device id -> (discovered ip, or None when it didn't answer; expiry on _clock).
# No lock: only the single light worker scans, and concurrent binds of UDP 4002
# could take each other's replies anyway.
_govee_addresses = {}


def _cached_address(device_id: str) -> tuple:
    """(hit, ip) for a live cache entry; ip None means the device didn't answer recently."""
    entry = _govee_addresses.get(device_id)
    if entry is None or entry[1] <= _clock():
        return False, None
    return True, entry[0]


def _remember_addresses(device_ids, found: dict) -> None:
    now = _clock()
    for device_id in [k for k, (_, expires) in _govee_addresses.items() if expires <= now]:
        del _govee_addresses[device_id]
    for device_id in device_ids:
        ip = found.get(device_id)
        _govee_addresses[device_id] = (ip, now + (GOVEE_DISCOVERY_TTL_S if ip else GOVEE_DISCOVERY_MISS_TTL_S))


def _static_ip(device_id) -> str | None:
    return _device_secret(device_id).get("ip") if isinstance(device_id, str) else None


def _listen_socket() -> socket.socket:
    """A UDP socket bound to the Govee reply port; closed again if setup fails."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", GOVEE_LAN_LISTEN_PORT))
    except BaseException:
        sock.close()
        raise
    return sock


def _replies(sock, deadline: float):
    """Yield (parsed json, source ip) per datagram until ``deadline``; undecodable ones are skipped."""
    while (remaining := deadline - time.monotonic()) > 0:
        sock.settimeout(remaining)
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            return
        try:
            reply = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        yield reply, addr[0]


class GoveeController:
    """Hybrid Govee control: LAN first, Govee Cloud API as fallback.

    LAN protocol (unverified against a real device - no Govee hardware
    available to test against; based on the reverse-engineered protocol
    used by community projects such as `govee_led_wez` / `python-govee-led`
    / `govee-lan-api`):

    1. Broadcast a UDP scan request to 239.255.255.250:4001:
       {"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}
    2. Devices reply on UDP port 4002 with JSON containing their `ip` and
       `device` (MAC-like id) under a `scan` response.
    3. Send unicast JSON control commands to the device's ip on port 4003,
       e.g. turn:
       {"msg": {"cmd": "turn", "data": {"value": 1}}}
       and brightness:
       {"msg": {"cmd": "brightness", "data": {"value": <1-100>}}}

    If a static `ip` is known for a device (config/devices.secrets.yaml),
    that is used directly and the discovery broadcast is skipped. Discovered
    addresses are cached (GOVEE_DISCOVERY_TTL_S), and prepare() resolves every
    light of an action with one scan.
    """

    def prepare(self, room_lights: list, timeout: float = GOVEE_LAN_SCAN_TIMEOUT_S) -> None:
        """One scan for every light that has neither a static ip nor a live cache entry."""
        pending = []
        for light in room_lights:
            device_id = light.get("id")
            if (isinstance(device_id, str) and device_id and device_id not in pending
                    and not _static_ip(device_id) and not _cached_address(device_id)[0]):
                pending.append(device_id)
        if pending:
            _remember_addresses(pending, self._discover_ips(pending, timeout))

    def _resolve(self, device_id, timeout: float) -> tuple:
        """(ip, source): the static ip, else the cache, else a scan for this one device."""
        ip = _static_ip(device_id)
        if ip:
            return ip, "device_config"
        if not isinstance(device_id, str) or not device_id:
            return None, "none"
        hit, ip = _cached_address(device_id)
        if not hit:
            ip = self._discover_ips([device_id], timeout).get(device_id)
            _remember_addresses([device_id], {device_id: ip})
        return ip, "discovery" if ip else "none"

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        return _guarded_apply("govee", self._apply, action, light, brightness, turn_on)

    def _apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True) -> LightResult:
        steps = (("lan", self._try_lan), ("cloud", self._try_cloud))
        return _apply_steps("govee", steps, action, light, brightness, turn_on)

    # --- reading state ---

    def read_state(self, light: dict, timeout: float) -> StateReading:
        """LAN ``devStatus`` first, then the cloud state API. Never raises."""
        return _read_steps("govee", (("lan", self._read_lan), ("cloud", self._read_cloud)), light, timeout)

    def _read_lan(self, light: dict, timeout: float) -> StateReading:
        device_id = light.get("id")
        deadline = time.monotonic() + timeout
        ip, source = self._resolve(device_id, timeout)
        if not ip:
            return StateReading.failed()
        reading = self._read_devstatus(ip, deadline)
        if not reading.ok and source == "discovery":
            _govee_addresses.pop(device_id, None)  # the lease may have moved: scan again next time
        return reading

    def _read_devstatus(self, ip: str, deadline: float) -> StateReading:
        sock = _listen_socket()
        try:
            sock.sendto(json.dumps({"msg": {"cmd": "devStatus", "data": {}}}).encode("utf-8"),
                        (ip, GOVEE_LAN_CONTROL_PORT))
            for reply, source_ip in _replies(sock, deadline):
                if source_ip != ip:
                    continue
                message = reply.get("msg") if isinstance(reply, dict) else None
                if isinstance(message, dict) and message.get("cmd") == "devStatus":
                    return self._parse_lan_status(message.get("data"))
        finally:
            sock.close()
        return StateReading.failed()

    @staticmethod
    def _parse_lan_status(data) -> StateReading:
        if not isinstance(data, dict):
            return StateReading.failed()
        on, level = data.get("onOff"), data.get("brightness")
        if on not in (0, 1) or type(level) is not int or not 0 <= level <= 100:
            return StateReading.failed()
        return StateReading(True, bool(on), max(1, level))

    def _read_cloud(self, light: dict, timeout: float) -> StateReading:
        api_key, model = os.environ.get("GOVEE_API_KEY"), light.get("model")
        if not api_key or not model:
            return StateReading.failed()
        import requests

        response = requests.get(GOVEE_CLOUD_STATE_URL, headers={"Govee-API-Key": api_key},
                                params={"device": light.get("id"), "model": model}, timeout=timeout)
        response.raise_for_status()
        properties = {k: v for item in response.json()["data"]["properties"] for k, v in item.items()}
        power, level = properties.get("powerState"), properties.get("brightness")
        if power not in ("on", "off") or type(level) is not int or not 0 <= level <= 100:
            return StateReading.failed()
        return StateReading(True, power == "on", max(1, level))

    def _try_lan(self, light: dict, brightness: int, turn_on: bool = True) -> Attempt:
        device_id = light.get("id")
        ip, source = self._resolve(device_id, GOVEE_LAN_SCAN_TIMEOUT_S)
        if source != "device_config":
            source = "none"  # a discovered address is not a credential source

        if not ip:
            return Attempt("lan", "skipped", "no_address")

        progress = []
        try:
            if turn_on:
                self._send_lan_command(ip, {"msg": {"cmd": "turn", "data": {"value": 1}}})
                progress.append("turn")
            self._send_lan_command(ip, {"msg": {"cmd": "brightness", "data": {"value": brightness}}})
            progress.append("brightness")
            # UDP has no acknowledgement: the datagrams were sent, nothing more is known.
            return Attempt("lan", "command_sent", "lan_command_sent", source, tuple(progress))
        except Exception:
            logger.info("reason=local_control_failed brand=govee operation=lan_control id=%s fallback=cloud", device_id)
            return Attempt("lan", "failed", "send_error", source, tuple(progress))

    def _discover_ip(self, device_id: str, timeout: float = GOVEE_LAN_SCAN_TIMEOUT_S) -> str | None:
        """Uncached scan for one device. Returns None on any failure."""
        if not device_id:
            return None
        return self._discover_ips([device_id], timeout).get(device_id)

    def _discover_ips(self, device_ids: list, timeout: float = GOVEE_LAN_SCAN_TIMEOUT_S) -> dict:
        """One best-effort multicast scan: device id -> ip for each that answered in time."""
        found = {}
        if not device_ids:
            return found

        request = json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode("utf-8")

        sock = None
        try:
            sock = _listen_socket()
            sock.settimeout(timeout)
            sock.sendto(request, (GOVEE_LAN_SCAN_MULTICAST_ADDR, GOVEE_LAN_SCAN_PORT))

            for reply, source_ip in _replies(sock, time.monotonic() + timeout):
                for device_id in device_ids:
                    ip = None if device_id in found else self._discovery_address(reply, device_id, source_ip)
                    if ip is not None:
                        found[device_id] = ip
                if len(found) >= len(device_ids):
                    break  # every requested device has answered
        except OSError:
            logger.info("reason=discovery_failed brand=govee operation=lan_discovery devices=%d fallback=cloud",
                        len(device_ids))
            return {}
        finally:
            if sock is not None:
                sock.close()

        return found

    @staticmethod
    def _discovery_address(reply, device_id: str, source_ip: str) -> str | None:
        """Accept only a matching device with a source-matched RFC 1918 IPv4 literal."""
        if not isinstance(reply, dict):
            return None
        message = reply.get("msg")
        if not isinstance(message, dict):
            return None
        payload = message.get("data")
        if not isinstance(payload, dict) or payload.get("device") != device_id:
            return None
        ip = payload.get("ip")
        if not isinstance(ip, str) or ip != source_ip:
            return None
        try:
            address = IPv4Address(ip)
        except ValueError:
            return None
        if not any(address in network for network in GOVEE_LAN_PRIVATE_NETWORKS):
            return None
        return ip

    def _send_lan_command(self, ip: str, message: dict):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(1.5)
            sock.sendto(json.dumps(message).encode("utf-8"), (ip, GOVEE_LAN_CONTROL_PORT))
        finally:
            sock.close()

    def _try_cloud(self, light: dict, brightness: int, turn_on: bool = True) -> Attempt:
        api_key = os.environ.get("GOVEE_API_KEY")
        if not api_key:
            logger.info("govee[cloud]: GOVEE_API_KEY not set, skipping cloud fallback")
            return Attempt("cloud", "skipped", "missing_credentials")

        device_id = light.get("id")
        model = light.get("model")
        if not model:
            logger.warning(
                "govee[cloud]: light id=%s has no 'model' (SKU) configured in rooms.yaml - required for cloud control",
                device_id,
            )
            return Attempt("cloud", "skipped", "missing_model", "environment")

        try:
            import requests
        except ImportError:
            logger.warning("govee[cloud]: 'requests' package not available")
            return Attempt("cloud", "skipped", "library_unavailable", "environment")

        headers = {"Govee-API-Key": api_key, "Content-Type": "application/json"}

        progress = []
        try:
            if turn_on:
                turn_body = {"device": device_id, "model": model, "cmd": {"name": "turn", "value": "on"}}
                resp = requests.put(GOVEE_CLOUD_API_URL, headers=headers, json=turn_body, timeout=5)
                resp.raise_for_status()
                progress.append("turn")

            brightness_body = {
                "device": device_id,
                "model": model,
                "cmd": {"name": "brightness", "value": brightness},
            }
            resp = requests.put(GOVEE_CLOUD_API_URL, headers=headers, json=brightness_body, timeout=5)
            resp.raise_for_status()
            progress.append("brightness")
            # HTTP completion shows the API took the request, not that the bulb changed.
            return Attempt("cloud", "request_accepted_by_transport", "cloud_accepted", "environment", tuple(progress))
        except Exception:
            logger.warning("reason=cloud_control_failed brand=govee operation=cloud_control id=%s", device_id)
            return Attempt("cloud", "failed", "request_failed", "environment", tuple(progress))


# --- Tuya -------------------------------------------------------------------


class TuyaController:
    """Hybrid Tuya/Gosund control: local (tinytuya) first, Tuya Cloud API fallback.

    Local control needs, per device, an id/local_key/ip - obtained via
    `python -m tinytuya wizard` and stored in config/devices.secrets.yaml
    (never in the public rooms.yaml). Cloud fallback needs a Tuya IoT
    Platform access id/secret (TUYA_ACCESS_ID / TUYA_ACCESS_KEY) and uses
    the same device id.
    """

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        return _guarded_apply("tuya", self._apply, action, light, brightness, turn_on)

    def _apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True) -> LightResult:
        steps = (("local", self._try_local), ("cloud", self._try_cloud))
        return _apply_steps("tuya", steps, action, light, brightness, turn_on)

    @staticmethod
    def _judge(response) -> str:
        """Classify a tinytuya return: rejected, accepted, or unconfirmed. Never keeps the response."""
        if not isinstance(response, dict):
            return "unconfirmed"
        if response.get("Error") or response.get("Err") or response.get("success") is False:
            return "rejected"
        if response.get("success") is True or "dps" in response:
            return "accepted"
        return "unconfirmed"

    def _commands(self, send_turn, send_brightness, transport: str, source: str) -> Attempt:
        """Run turn (when given) then brightness, judging each return; stop at the first explicit rejection."""
        progress = []
        verdicts = []
        for step, send in (("turn", send_turn), ("brightness", send_brightness)):
            if send is None:
                continue
            verdict = self._judge(send())
            if verdict == "rejected":
                return Attempt(transport, "failed", "tuya_rejected", source, tuple(progress))
            progress.append(step)
            verdicts.append(verdict)
        if all(v == "accepted" for v in verdicts):
            return Attempt(transport, "request_accepted_by_transport", f"{transport}_accepted", source, tuple(progress))
        return Attempt(transport, "unconfirmed", "result_unconfirmed", source, tuple(progress))

    @staticmethod
    def _dps(light: dict) -> tuple:
        return (light.get("switch_dp", TUYA_DEFAULT_SWITCH_DP), light.get("brightness_dp", TUYA_DEFAULT_BRIGHTNESS_DP))

    # --- reading state ---

    def read_state(self, light: dict, timeout: float) -> StateReading:
        """Local ``status()`` first, then the Tuya cloud status API. Never raises."""
        return _read_steps("tuya", (("local", self._read_local), ("cloud", self._read_cloud)), light, timeout)

    def _read_local(self, light: dict, timeout: float) -> StateReading:
        secret = _device_secret(light.get("id"))
        if not secret.get("local_key") or not secret.get("ip"):
            return StateReading.failed()
        import tinytuya

        device = tinytuya.OutletDevice(light.get("id"), secret["ip"], secret["local_key"])
        device.set_version(3.3)
        device.set_socketTimeout(timeout)
        response = device.status()
        switch_dp, brightness_dp = self._dps(light)
        dps = response.get("dps") if isinstance(response, dict) and not response.get("Error") else None
        if not isinstance(dps, dict):
            return StateReading.failed()
        return self._reading(dps.get(str(switch_dp)), dps.get(str(brightness_dp)))

    def _read_cloud(self, light: dict, timeout: float) -> StateReading:
        access_id, access_key = os.environ.get("TUYA_ACCESS_ID"), os.environ.get("TUYA_ACCESS_KEY")
        if not access_id or not access_key:
            return StateReading.failed()
        import tinytuya

        cloud = tinytuya.Cloud(apiRegion="us", apiKey=access_id, apiSecret=access_key)
        response = cloud.getstatus(light.get("id"))
        if not isinstance(response, dict) or response.get("success") is False:
            return StateReading.failed()
        values = {item.get("code"): item.get("value") for item in response["result"]}
        return self._reading(values.get(TUYA_CLOUD_SWITCH_CODE), values.get(TUYA_CLOUD_BRIGHTNESS_CODE))

    @staticmethod
    def _reading(switch, raw) -> StateReading:
        if type(switch) is not bool:
            return StateReading.failed()
        if not switch:
            return StateReading(True, False, None)
        if type(raw) is not int:
            return StateReading.failed()  # on, but no readable level
        return StateReading(True, True, tuya_raw_to_percent(raw))

    def _try_local(self, light: dict, brightness: int, turn_on: bool = True) -> Attempt:
        device_id = light.get("id")
        secret = _device_secret(device_id)
        local_key = secret.get("local_key")
        ip = secret.get("ip")

        if not local_key or not ip:
            logger.info("tuya[local]: no local_key/ip configured for id=%s in devices.secrets.yaml", device_id)
            return Attempt("local", "skipped", "missing_credentials", "device_config")

        try:
            import tinytuya
        except ImportError:
            logger.warning("tuya[local]: 'tinytuya' package not available")
            return Attempt("local", "skipped", "library_unavailable", "device_config")

        try:
            device = tinytuya.OutletDevice(device_id, ip, local_key)
            device.set_version(3.3)
            device.set_socketTimeout(3)
            # DP 1 is the conventional switch and DP 3 the brightness dp for Tuya dimmers/bulbs;
            # scale is 10-1000 on most firmware. Both are unverified (#4), hence per-light overrides.
            switch_dp, brightness_dp = self._dps(light)
            send_turn = None
            if turn_on:
                send_turn = device.turn_on if switch_dp == TUYA_DEFAULT_SWITCH_DP else (lambda: device.set_value(switch_dp, True))
            return self._commands(send_turn,
                                  lambda: device.set_value(brightness_dp, tuya_percent_to_raw(brightness)),
                                  "local", "device_config")
        except Exception:
            logger.info("reason=local_control_failed brand=tuya operation=local_control id=%s fallback=cloud", device_id)
            return Attempt("local", "failed", "send_error", "device_config")

    def _try_cloud(self, light: dict, brightness: int, turn_on: bool = True) -> Attempt:
        access_id = os.environ.get("TUYA_ACCESS_ID")
        access_key = os.environ.get("TUYA_ACCESS_KEY")
        if not access_id or not access_key:
            logger.info("tuya[cloud]: TUYA_ACCESS_ID/TUYA_ACCESS_KEY not set, skipping cloud fallback")
            return Attempt("cloud", "skipped", "missing_credentials")

        device_id = light.get("id")

        try:
            import tinytuya
        except ImportError:
            logger.warning("tuya[cloud]: 'tinytuya' package not available")
            return Attempt("cloud", "skipped", "library_unavailable", "environment")

        try:
            cloud = tinytuya.Cloud(apiRegion="us", apiKey=access_id, apiSecret=access_key)
            return self._commands(
                (lambda: cloud.sendcommand(device_id, [{"code": TUYA_CLOUD_SWITCH_CODE, "value": True}]))
                if turn_on else None,
                lambda: cloud.sendcommand(device_id, [{"code": TUYA_CLOUD_BRIGHTNESS_CODE,
                                                       "value": tuya_percent_to_raw(brightness)}]),
                "cloud", "environment")
        except Exception:
            logger.warning("reason=cloud_control_failed brand=tuya operation=cloud_control id=%s", device_id)
            return Attempt("cloud", "failed", "request_failed", "environment")


# --- Home Assistant -------------------------------------------------------------


# How a Home Assistant state says it is a group: a list of member entities, or one of these.
HASS_GROUP_FLAGS = ("is_hue_group", "is_deconz_group")


class HassController:
    """Lights behind a Home Assistant hub, through its REST API (option b of #181).

    The light's ``id`` is a Home Assistant entity id (``light.<name>``). HASS_URL (the
    hub's base URL) and HASS_TOKEN (a long-lived access token) come from the
    environment, read on each call like the other brands' keys. The token goes only
    into the Authorization header: never into a log line, a result, the audit trail
    or an exception message this module writes. Redirects are not followed, so the
    header never travels to another address.
    """

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        def apply_hub(action, light, brightness, turn_on):
            step = partial(self._try_hub, kelvin=kelvin) if kelvin else self._try_hub
            return _apply_steps("hass", (("hub", step),), action, light, brightness, turn_on)

        return _guarded_apply("hass", apply_hub, action, light, brightness, turn_on)

    def read_state(self, light: dict, timeout: float) -> StateReading:
        """``GET /api/states/<entity_id>``. Never raises."""
        return _read_steps("hass", (("hub", self._read_hub),), light, timeout)

    @staticmethod
    def _hub():
        """(base url, token), or None when either is unset or the url is not an http(s) address."""
        url, token = os.environ.get("HASS_URL", "").strip(), os.environ.get("HASS_TOKEN", "").strip()
        if not url or not token:
            return None
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
            return None
        return url.rstrip("/"), token

    @staticmethod
    def _entity_id(light: dict) -> str | None:
        """The light's id when it is a safe ``light.`` entity id for a URL path, else None."""
        entity_id = light.get("id")
        if isinstance(entity_id, str) and HASS_ENTITY_ID.fullmatch(entity_id):
            return entity_id
        return None

    def _get_state(self, entity_id: str | None, timeout: float):
        """The hub's state object for one entity, or None without one."""
        hub = self._hub()
        if hub is None or entity_id is None:
            return None
        import requests

        url, token = hub
        response = requests.get(f"{url}/api/states/{entity_id}", headers={"Authorization": f"Bearer {token}"},
                                timeout=timeout, allow_redirects=False)
        return response.json() if response.status_code == 200 else None

    def _read_hub(self, light: dict, timeout: float) -> StateReading:
        entity_id = self._entity_id(light)
        return self._reading(self._get_state(entity_id, timeout), entity_id)

    def sun_is_up(self, timeout: float) -> bool | None:
        """The hub's ``sun.sun``: True above the horizon, False below it, None when it says neither. May raise."""
        body = self._get_state("sun.sun", timeout)
        state = body.get("state") if isinstance(body, dict) else None
        return {"above_horizon": True, "below_horizon": False}.get(state) if isinstance(state, str) else None

    @staticmethod
    def _reading(body, entity_id=None) -> StateReading:
        """Map a state object: ``off``, or ``on`` with a 0-255 ``brightness``; anything else is unreadable.

        A group is refused: it reads as on when one member is, and a command switches on every member.
        """
        if not isinstance(body, dict):
            return StateReading.failed()
        attributes = body.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        if isinstance(attributes.get("entity_id"), list) or any(attributes.get(flag) is True
                                                                for flag in HASS_GROUP_FLAGS):
            logger.warning("reason=group_unsupported brand=hass id=%s (a group would switch on lamps that are off; "
                           "list its single lamps in rooms.yaml)", entity_id)
            return StateReading(False, reason="group_unsupported")
        state = body.get("state")
        if state == "off":
            return StateReading(True, False, None)
        if state != "on":
            return StateReading.failed()  # unavailable, unknown, or not a light state
        level = attributes.get("brightness")
        if type(level) is not int or not 0 <= level <= HASS_BRIGHTNESS_MAX:
            return StateReading.failed()
        kelvin, warmest = (attributes.get(key) for key in ("color_temp_kelvin", "min_color_temp_kelvin"))
        if attributes.get("color_mode") != "color_temp" or type(kelvin) is not int or kelvin <= 0:
            kelvin = None  # brightness only, or a colour that a colour temperature could not put back
        return StateReading(True, True, hass_brightness_to_percent(level), kelvin=kelvin,
                            min_kelvin=warmest if kelvin and type(warmest) is int and warmest > 0 else None)

    def _try_hub(self, light: dict, brightness: int, turn_on: bool = True, kelvin: int | None = None) -> Attempt:
        hub = self._hub()
        if hub is None:
            logger.info("hass[hub]: HASS_URL/HASS_TOKEN not set or not usable, skipping")
            return Attempt("hub", "skipped", "missing_credentials")
        entity_id = self._entity_id(light)
        if entity_id is None:
            logger.warning("reason=invalid_entity_id brand=hass operation=apply (expected light.<name>)")
            return Attempt("hub", "skipped", "invalid_entity_id", "environment")
        if not turn_on:
            # light.turn_on would switch an off light on; there is no brightness-only call.
            return Attempt("hub", "skipped", "brightness_only_unsupported", "environment")

        body, progress = {"entity_id": entity_id, "brightness_pct": brightness}, ("turn", "brightness")
        if kelvin is not None:
            body["color_temp_kelvin"] = kelvin
            progress += ("color_temp",)
        try:
            import requests

            url, token = hub
            response = requests.post(f"{url}/api/services/light/turn_on",
                                     headers={"Authorization": f"Bearer {token}"},
                                     json=body,
                                     timeout=HASS_COMMAND_TIMEOUT_S, allow_redirects=False)
        except Exception:
            logger.warning("reason=hub_request_failed brand=hass operation=apply id=%s", entity_id)
            return Attempt("hub", "failed", "request_failed", "environment")
        if not 200 <= response.status_code < 300:
            logger.warning("reason=hub_rejected brand=hass operation=apply id=%s status=%d",
                           entity_id, response.status_code)
            return Attempt("hub", "failed", "hub_rejected", "environment")
        # The hub took the service call; that is not proof the bulb changed.
        return Attempt("hub", "request_accepted_by_transport", "hub_accepted", "environment", progress)


# --- dispatch table ---------------------------------------------------------


@runtime_checkable
class LightController(Protocol):
    """What the dispatcher needs from a brand's controller. Structural: no base class to inherit.

    Neither method raises: ``apply`` returns one LightResult per light and ``read_state`` one StateReading.
    """

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        """Act on one light; the result says what was attempted and how far it got.

        ``kelvin`` is a colour temperature to set as well. The dispatcher passes one only for a light
        whose reading reported one, so a controller that never reports it may ignore it.
        """

    def read_state(self, light: dict, timeout: float) -> StateReading:
        """The light's current state, or StateReading.failed() when it cannot be read."""


class NullController:
    """Fallback for an unknown/misconfigured brand - logs and does nothing."""

    def read_state(self, light: dict, timeout: float) -> StateReading:
        return StateReading.failed()

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        logger.warning(
            "reason=controller_unavailable brand=unknown operation=apply action=%s id=%s",
            diagnostic_action(action), light.get("id"),
        )
        return _fallback_result(_brand_of(light), light, "skipped", "unsupported_brand")


class FakeController:
    """Every brand's stand-in when LIGHT_BACKEND=fake: sends nothing, opens no socket, records each command.

    Each command (action, brand, id, brightness, turn_on) is kept in ``commands``, logged as
    ``reason=fake_light_command`` and appended as one JSON line to ``record_path`` when set, so a
    stage in another process can read it back. Lights start on at 100% and follow the commands,
    so a dim then a restore reads back what it set. Results are ``unconfirmed``: nothing was sent.
    """

    def __init__(self, record_path=None):
        self.record_path = Path(record_path) if record_path is not None else None
        self.commands = []
        self._states = {}
        self.sun_up = None  # what sun_is_up answers; a test sets it
        self._kelvins = {}  # lights given a colour temperature; a test sets one to make a light support it
        self._lock = threading.Lock()

    @staticmethod
    def _key(light: dict) -> tuple:
        return _brand_of(light), str(light.get("id"))

    def read_state(self, light: dict, timeout: float) -> StateReading:
        with self._lock:
            on, brightness = self._states.get(self._key(light), (True, 100))
            kelvin = self._kelvins.get(self._key(light))
        return StateReading(True, on, brightness, kelvin=kelvin if on else None)

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        brand, level = _brand_of(light), _level(action, brightness)
        command = {"action": diagnostic_action(action), "brand": brand, "id": light.get("id"),
                   "brightness": level, "turn_on": bool(turn_on)}
        if kelvin is not None:
            command["color_temp_kelvin"] = kelvin
        with self._lock:
            on, _ = self._states.get(self._key(light), (True, 100))
            self._states[self._key(light)] = (on or command["turn_on"], level)
            if kelvin is not None:
                self._kelvins[self._key(light)] = kelvin
            self.commands.append(command)
            self._write(command)
        logger.info("reason=fake_light_command brand=%s action=%s id=%s brightness=%d turn_on=%s",
                    brand, command["action"], light.get("id"), level, command["turn_on"])
        attempt = Attempt("none", "unconfirmed", "result_unconfirmed")
        return LightResult(brand, light.get("id"), "none", "none", attempt.outcome, attempt.reason, (), (attempt,))

    def sun_is_up(self, timeout: float) -> bool | None:
        return self.sun_up

    def _write(self, command: dict) -> None:
        if self.record_path is None:
            return
        try:
            with self.record_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(command, default=str) + "\n")
        except OSError:
            logger.warning("reason=fake_record_failed operation=apply")


class DryRunController:
    """LIGHT_DRY_RUN: reads the light through its real controller, but only logs what it would be told.

    ``rehearsal`` (key -> what the light really read, and what it would show had the commands been
    sent) outlives the instance, so a rehearsed restore finds the level the rehearsed dim set. Once
    the light really changes, by hand say, its real state counts again.
    """

    def __init__(self, controller, rehearsal: dict):
        self._controller, self._rehearsal = controller, rehearsal

    def read_state(self, light: dict, timeout: float) -> StateReading:
        real = self._controller.read_state(light, timeout)
        if not real.ok:
            return real
        before, shown = self._rehearsal.get(FakeController._key(light), (None, None))
        if before is None or real != replace(before, transport=real.transport):
            before = shown = real
        self._rehearsal[FakeController._key(light)] = before, shown
        return shown

    def sun_is_up(self, timeout: float) -> bool | None:
        return self._controller.sun_is_up(timeout)

    def apply(self, action: str, light: dict, brightness: int | None = None, turn_on: bool = True,
              kelvin: int | None = None) -> LightResult:
        brand, level, key = _brand_of(light), _level(action, brightness), FakeController._key(light)
        before, shown = self._rehearsal.get(key, (None, StateReading.failed()))
        logger.info("reason=dry_run action=%s brand=%s id=%s turn_on=%s brightness=%s->%d color_temp_kelvin=%s->%s "
                    "(nothing sent)", diagnostic_action(action), brand, light.get("id"), bool(turn_on),
                    shown.brightness, level, shown.kelvin, kelvin or shown.kelvin)
        if before is not None:
            self._rehearsal[key] = before, replace(shown, brightness=level, kelvin=kelvin or shown.kelvin)
        return skipped_result(light, "dry_run")


# Any of these set non-empty means real device credentials are loaded.
DEVICE_KEY_VARIABLES = ("GOVEE_API_KEY", "TUYA_ACCESS_ID", "TUYA_ACCESS_KEY", "HASS_URL", "HASS_TOKEN")


def fake_backend_refusal(environ, secrets_path) -> str | None:
    """Why the fake backend may not start, as fixed ``code=... variable=...`` text, or None when it may.

    Refused while a device key variable is non-empty, or while the devices secrets file lists a
    device or cannot be read (fail closed). A missing file, or one without devices, is fine.
    Names the variable, never its value.
    """
    for name in DEVICE_KEY_VARIABLES:
        if environ.get(name):
            return f"code=device_key_set variable={name}"
    path = Path(secrets_path)
    try:
        if not path.exists():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return "code=devices_secrets_unreadable variable=DEVICES_SECRETS_PATH"
    if data is None:
        return None
    if not isinstance(data, dict):
        return "code=devices_secrets_unreadable variable=DEVICES_SECRETS_PATH"
    if data.get("devices"):
        return "code=devices_secrets_loaded variable=DEVICES_SECRETS_PATH"
    return None


_controllers: dict[str, LightController] = {
    "govee": GoveeController(),
    "tuya": TuyaController(),
    "hass": HassController(),
}
_null_controller: LightController = NullController()
# Set by configure() when LIGHT_BACKEND=fake; then it serves every brand in _controllers.
_fake_controller: FakeController | None = None
# Set by configure() for a dry run; every controller that could send something is then wrapped.
_rehearsal: dict | None = None


def get_controller(brand: str) -> LightController:
    """The only way to a controller, so a dry run has one place to hold every command back."""
    controller = _controllers.get(brand, _null_controller)
    if controller is _null_controller:
        return controller
    if _fake_controller is not None:
        controller = _fake_controller
    return controller if _rehearsal is None else DryRunController(controller, _rehearsal)


def prepare(room_lights: list) -> None:
    """Resolve the Govee LAN addresses an action needs with one scan. Never raises.

    Optional: read_state and apply_action resolve through the same cache without it.
    The fake backend has no addresses to resolve, so nothing is scanned.
    """
    if _fake_controller is not None:
        return
    try:
        govee = [light for light in room_lights if isinstance(light, dict) and light.get("brand") == "govee"]
        if govee:
            _controllers["govee"].prepare(govee)
    except Exception:
        logger.info("reason=discovery_failed brand=govee operation=prepare fallback=per_light")


def read_state(light: dict, timeout: float | None = None) -> StateReading:
    """Current on/off and brightness percent of one light; any failure is ``StateReading.failed()``."""
    try:
        reading = get_controller(light.get("brand")).read_state(light, timeout or STATE_READ_TIMEOUT_S)
    except Exception:
        return StateReading.failed()
    return reading if isinstance(reading, StateReading) else StateReading.failed()


def sun_is_up() -> bool | None:
    """Whether the hub says the sun is up; None when there is no hub, or it does not say so in time. Never raises."""
    try:
        return get_controller("hass").sun_is_up(STATE_READ_TIMEOUT_S)
    except Exception:
        logger.info("reason=state_read_failed brand=hass operation=sun_is_up")
        return None


def apply_action(action: str, lights: list, brightness=None, turn_on: bool = True, kelvin=None) -> list:
    """Apply to every light in order; one failure never stops the rest. Returns LightResults.

    ``brightness`` is a percent for all lights, or a dict of light id -> percent.
    ``turn_on=False`` sends the brightness command alone, for a light that may be off.
    ``kelvin`` is a dict of light id -> colour temperature for the lights that also get one.
    """
    prepare(lights)
    results = []
    for light in lights:
        level = brightness.get(light.get("id")) if isinstance(brightness, dict) else brightness
        colour = {"kelvin": kelvin[light.get("id")]} if kelvin and light.get("id") in kelvin else {}
        try:
            result = get_controller(light.get("brand")).apply(action, light, level, turn_on, **colour)
        except Exception:
            result = None
        if not isinstance(result, LightResult):
            result = _fallback_result(_brand_of(light), light, "failed", "unexpected_error")
        results.append(result)
    return results
