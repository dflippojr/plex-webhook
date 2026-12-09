"""LIGHT_BACKEND=fake (#202): an opt-in offline light backend, refused beside real device secrets.

Unset, every brand uses its real controller as before. Set to ``fake``, govee, tuya and hass
lights go to FakeController, which records each command and opens no socket. Any other value,
a non-empty device key or a secrets file that lists a device stops startup with one log line.
"""
import dataclasses
import json
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from app import audit, lights, main
from app.service import FAKE_RECORD_NAME
from app.settings import LightBackendError, Settings
from conftest import drain, payload, records

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify_offline.py"

THREE_BRANDS_YAML = """
rooms:
  living_room:
    name: Living Room
    plex_clients:
      - title: Living Room TV
        uuid: uuid-living
    lights:
      - {brand: govee, id: "AA:BB", name: Lamp, model: H6159}
      - {brand: tuya, id: plug1, name: Plug}
      - {brand: hass, id: light.synthetic_lamp, name: Hub Lamp}
      - {brand: acme, id: odd1, name: Unknown Brand}
"""

SECRET = "synthetic-secret-value-0123456789"


@pytest.fixture
def fake_settings(settings, rooms_file):
    rooms_file.write_text(THREE_BRANDS_YAML, encoding="utf-8")
    return dataclasses.replace(settings, light_backend="fake")


@pytest.fixture
def no_sockets(monkeypatch):
    """Every socket a light action would create is recorded and refused."""
    created = []

    class NoSocket:
        def __init__(self, *args, **kwargs):
            created.append(args)
            raise RuntimeError("socket created during a fake-backend light action")

    for module_socket in (socket, lights.socket):
        monkeypatch.setattr(module_socket, "socket", NoSocket)
    monkeypatch.setattr(socket, "create_connection", NoSocket)
    return created


# --- selection ---------------------------------------------------------------


@pytest.mark.parametrize("environ, expected", [({}, "real"), ({"LIGHT_BACKEND": ""}, "real"),
                                               ({"LIGHT_BACKEND": "fake"}, "fake")],
                         ids=["unset", "empty", "fake"])
def test_backend_is_read_from_the_environment(environ, expected):
    assert Settings.from_env(environ).light_backend == expected


@pytest.mark.parametrize("value", ["Fake", "FAKE", "fake ", " fake", "mock", "real", "true", "1", "off"])
def test_unrecognised_value_is_refused(value):
    """A typo never falls back to the real controllers or the fake."""
    with pytest.raises(LightBackendError) as raised:
        Settings.from_env({"LIGHT_BACKEND": value})
    assert raised.value.reason == "code=unrecognised_value variable=LIGHT_BACKEND"


def test_default_service_uses_the_real_controllers(make_service):
    make_service()
    assert lights._fake_controller is None
    assert isinstance(lights.get_controller("govee"), lights.GoveeController)
    assert isinstance(lights.get_controller("tuya"), lights.TuyaController)
    assert isinstance(lights.get_controller("hass"), lights.HassController)
    assert isinstance(lights.get_controller("acme"), lights.NullController)


def test_fake_service_routes_every_brand_to_the_fake(make_service, fake_settings, caplog):
    caplog.set_level(logging.WARNING)
    make_service(fake_settings)
    fake = lights._fake_controller
    assert isinstance(fake, lights.FakeController)
    assert all(lights.get_controller(brand) is fake for brand in ("govee", "tuya", "hass"))
    assert isinstance(lights.get_controller("acme"), lights.NullController)  # unknown brand: unchanged
    assert "reason=fake_light_backend" in caplog.text


def test_restarting_without_the_fake_restores_the_real_controllers(make_service, fake_settings):
    make_service(fake_settings)
    make_service(dataclasses.replace(fake_settings, light_backend="real"))
    assert lights._fake_controller is None
    assert isinstance(lights.get_controller("govee"), lights.GoveeController)


# --- the fake records and sends nothing ------------------------------------


def test_playback_records_every_command_and_opens_no_socket(make_service, fake_settings, no_sockets):
    service = make_service(fake_settings)
    service.playback.handle_event(payload("media.play", uuid="uuid-living"),
                                  service.light_audit_context(audit.correlation_id(), None))
    drain(service)
    service.playback.handle_event(payload("media.pause", uuid="uuid-living"),
                                  service.light_audit_context(audit.correlation_id(), None))
    drain(service)

    expected = [{"action": action, "brand": brand, "id": light_id, "brightness": level, "turn_on": True}
                for action, level in (("dim", 20), ("restore", 100))
                for brand, light_id in (("govee", "AA:BB"), ("tuya", "plug1"), ("hass", "light.synthetic_lamp"))]
    assert lights._fake_controller.commands == expected
    assert no_sockets == []
    path = fake_settings.db_path.parent / FAKE_RECORD_NAME
    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == expected

    rows = [row for row in records(fake_settings.db_path) if row["action"] == "light.result"]
    fake_rows = [row for row in rows if row["target_id"] != "odd1"]
    assert len(fake_rows) == 6
    assert {(row["outcome"], row["reason_code"]) for row in fake_rows} == {("unconfirmed", "result_unconfirmed")}
    assert {row["outcome"] for row in rows if row["target_id"] == "odd1"} == {"skipped"}
    assert service.metrics.audit_failures._value.get() == 0


def test_dim_then_restore_reads_back_what_the_fake_set(make_service, fake_settings):
    make_service(fake_settings)
    fake, light = lights._fake_controller, {"brand": "tuya", "id": "plug1"}
    assert lights.read_state(light) == lights.StateReading(True, True, 100)
    lights.apply_action("dim", [light], 20)
    assert lights.read_state(light) == lights.StateReading(True, True, 20)
    assert fake.commands[-1] == {"action": "dim", "brand": "tuya", "id": "plug1", "brightness": 20, "turn_on": True}


def test_brightness_only_command_keeps_the_light_state(make_service, fake_settings):
    make_service(fake_settings)
    light = {"brand": "hass", "id": "light.synthetic_lamp"}
    [result] = lights.apply_action("dim", [light], 30, turn_on=False)
    assert (result.outcome, result.transport, result.brand) == ("unconfirmed", "none", "hass")
    assert lights.read_state(light) == lights.StateReading(True, True, 30)
    assert lights._fake_controller.commands[-1]["turn_on"] is False


def test_prepare_scans_nothing_with_the_fake(make_service, fake_settings, monkeypatch):
    make_service(fake_settings)
    monkeypatch.setattr(lights._controllers["govee"], "prepare",
                        lambda found: pytest.fail("Govee discovery ran with the fake backend"))
    lights.prepare([{"brand": "govee", "id": "AA:BB"}])


def test_unwritable_record_file_still_returns_a_result(tmp_path, caplog):
    fake = lights.FakeController(tmp_path / "missing-dir" / FAKE_RECORD_NAME)
    result = fake.apply("restore", {"brand": "govee", "id": "AA:BB"}, None)
    assert result.outcome == "unconfirmed"
    assert fake.commands == [{"action": "restore", "brand": "govee", "id": "AA:BB", "brightness": 100,
                              "turn_on": True}]
    assert "reason=fake_record_failed" in caplog.text


# --- refusal -----------------------------------------------------------------


@pytest.mark.parametrize("name", lights.DEVICE_KEY_VARIABLES)
def test_device_key_refuses_the_fake(monkeypatch, fake_settings, name):
    monkeypatch.setenv(name, SECRET)
    with pytest.raises(LightBackendError) as raised:
        main.create_app(fake_settings)
    assert raised.value.reason == f"code=device_key_set variable={name}"
    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("name", lights.DEVICE_KEY_VARIABLES)
def test_empty_device_key_is_not_loaded(monkeypatch, fake_settings, name):
    monkeypatch.setenv(name, "")
    assert main.create_app(fake_settings).state.settings.light_backend == "fake"


def test_device_key_does_not_affect_the_real_backend(monkeypatch, settings):
    monkeypatch.setenv("GOVEE_API_KEY", SECRET)
    assert main.create_app(settings).state.settings.light_backend == "real"


@pytest.mark.parametrize("text, reason", [
    ("devices:\n  plug1:\n    local_key: synthetic-local-key\n", "code=devices_secrets_loaded"),
    ("devices: [plug1]\n", "code=devices_secrets_loaded"),
    ("devices: {unclosed\n", "code=devices_secrets_unreadable"),
    ("- just\n- a list\n", "code=devices_secrets_unreadable"),
], ids=["device", "device-list", "malformed", "not-a-mapping"])
def test_secrets_file_refuses_the_fake(fake_settings, text, reason):
    fake_settings.devices_secrets_path.write_text(text, encoding="utf-8")
    with pytest.raises(LightBackendError) as raised:
        main.create_app(fake_settings)
    assert raised.value.reason == f"{reason} variable=DEVICES_SECRETS_PATH"
    assert "synthetic-local-key" not in str(raised.value)


def test_unreadable_secrets_path_refuses_the_fake(fake_settings):
    fake_settings.devices_secrets_path.mkdir()  # exists, but is not a readable file
    with pytest.raises(LightBackendError) as raised:
        main.create_app(fake_settings)
    assert raised.value.reason == "code=devices_secrets_unreadable variable=DEVICES_SECRETS_PATH"


@pytest.mark.parametrize("text", [None, "", "devices:\n", "devices: {}\n", "# no devices yet\n"],
                         ids=["missing", "empty", "null-devices", "empty-devices", "comment-only"])
def test_secrets_file_without_devices_allows_the_fake(fake_settings, text):
    if text is not None:
        fake_settings.devices_secrets_path.write_text(text, encoding="utf-8")
    assert main.create_app(fake_settings).state.settings.light_backend == "fake"


def test_entry_point_logs_one_line_and_exits(monkeypatch, caplog):
    monkeypatch.setenv("LIGHT_BACKEND", "mock")
    with pytest.raises(SystemExit) as raised:
        main._entry_app()
    assert raised.value.code == 2
    lines = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert lines == ["reason=light_backend_refused code=unrecognised_value variable=LIGHT_BACKEND"]


def _uvicorn(tmp_path, **extra):
    env = {**os.environ, "DB_PATH": str(tmp_path / "data" / "plex_events.db"),
           "ROOMS_CONFIG_PATH": str(tmp_path / "rooms.yaml"),
           "DEVICES_SECRETS_PATH": str(tmp_path / "devices.secrets.yaml"), **extra}
    result = subprocess.run([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return result, (result.stdout + result.stderr).strip()


@pytest.mark.parametrize("extra, reason", [
    ({"LIGHT_BACKEND": "fake", "TUYA_ACCESS_KEY": SECRET}, "code=device_key_set variable=TUYA_ACCESS_KEY"),
    ({"LIGHT_BACKEND": "fake", "SECRETS_FILE": "yes"}, "code=devices_secrets_loaded variable=DEVICES_SECRETS_PATH"),
    ({"LIGHT_BACKEND": "fakee"}, "code=unrecognised_value variable=LIGHT_BACKEND"),
], ids=["env-var", "secrets-file", "typo"])
def test_refusal_stops_the_server_with_one_line(tmp_path, extra, reason):
    """The real entry point: exit 2 before binding, one reason line, no traceback, never the value."""
    if extra.pop("SECRETS_FILE", None):
        (tmp_path / "devices.secrets.yaml").write_text(f"devices:\n  plug1:\n    local_key: {SECRET}\n")
    result, output = _uvicorn(tmp_path, **extra)
    assert result.returncode == 2
    assert len(output.splitlines()) == 1 and output.endswith(f"ERROR reason=light_backend_refused {reason}")
    assert "Traceback" not in output and SECRET not in output
    assert not (tmp_path / "data").exists()  # refused before the store opened


# --- the documented stages (docs/ui-testing.md) -------------------------------


def _stage(tmp_path, *args):
    env = {**os.environ, "VERIFY_DIR": str(tmp_path / "verify")}
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=180, stdin=subprocess.DEVNULL)


def test_documented_stages_pass(tmp_path):
    """The start, post, check and stop stages, in order, as docs/ui-testing.md runs them."""
    result = _stage(tmp_path, "run")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert not [line for line in lines if line.startswith("FAIL")]
    assert "PASS check: 5 events stored: media.play, media.pause, media.resume, media.stop, media.rate" in lines
    assert any(line.startswith("PASS check: 12 light commands recorded by the fake backend") for line in lines)
    assert lines[-1].startswith("PASS stop: service pid=")


def test_documented_refusal_stage_passes(tmp_path):
    result = _stage(tmp_path, "refuse")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [line.split(":")[0] for line in result.stdout.splitlines()] == [
        "PASS refuse GOVEE_API_KEY set", "PASS refuse HASS_TOKEN set", "PASS refuse secrets file lists a device",
        "PASS refuse LIGHT_BACKEND=Fake (typo)"]


def test_stage_without_a_service_fails_cleanly(tmp_path):
    result = _stage(tmp_path, "check")
    assert result.returncode == 1 and result.stdout.startswith("FAIL check:")
    assert _stage(tmp_path, "post", "seek").stdout.startswith("FAIL post seek: unknown event")
    assert _stage(tmp_path, "stop").stdout == "PASS stop: no service running\n"
    assert _stage(tmp_path, "bogus").returncode == 2


def test_fake_without_a_record_file_keeps_commands_in_memory(tmp_path):
    fake = lights.FakeController()
    fake.apply("dim", {"brand": "tuya", "id": "plug1"}, 25)
    assert fake.commands == [{"action": "dim", "brand": "tuya", "id": "plug1", "brightness": 25, "turn_on": True}]
    assert list(tmp_path.iterdir()) == []
