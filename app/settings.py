"""Service settings, read from the environment once, when the app is created.

ADMIN_API_TOKEN and the device keys (GOVEE_API_KEY, TUYA_ACCESS_ID,
TUYA_ACCESS_KEY, HASS_URL, HASS_TOKEN) are not here: they are read where they are used, so rotating
them needs no restart. Reading settings opens no file.

LIGHT_BACKEND selects the light backend: unset or empty uses the real
controllers, ``fake`` the offline FakeController (app.lights). Any other value
raises LightBackendError, so a typo never silently picks either one.
LIGHT_DRY_RUN (``true`` or ``1``) reads lights but sends them nothing; it is as strict.
"""
import os
from dataclasses import dataclass
from pathlib import Path

from app import auth


class LightBackendError(ValueError):
    """The light backend cannot start; ``reason`` is a fixed code that never holds a secret value."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def light_backend(environ):
    """``real`` when LIGHT_BACKEND is unset or empty, ``fake`` for ``fake``; else LightBackendError."""
    value = environ.get("LIGHT_BACKEND", "")
    if value == "":
        return "real"
    if value == "fake":
        return "fake"
    raise LightBackendError("code=unrecognised_value variable=LIGHT_BACKEND")


def light_dry_run(environ):
    """Whether LIGHT_DRY_RUN asks for a dry run; an unclear value is refused, so it never controls lights by mistake."""
    value = environ.get("LIGHT_DRY_RUN", "")
    if value in ("", "false", "0"):
        return False
    if value in ("true", "1"):
        return True
    raise LightBackendError("code=unrecognised_value variable=LIGHT_DRY_RUN")


def env_int(environ, name, default):
    """A positive integer from the environment, or ``default`` when unset, malformed or not positive."""
    try:
        value = int(environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


def _read_timeout(environ):
    """Seconds a light state read may take: 0 < value <= 30, else the 2 s default."""
    try:
        value = float(environ.get("LIGHT_READ_TIMEOUT_S", "2"))
    except ValueError:
        return 2.0
    return value if 0 < value <= 30 else 2.0


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path("/data/plex_events.db")
    rooms_config_path: Path = Path("/config/rooms.yaml")
    devices_secrets_path: Path = Path("/config/devices.secrets.yaml")
    # Request bounds for the unauthenticated webhook, sized for a Plex delivery.
    webhook_max_body_bytes: int = 2 * 1024 * 1024
    # The stored raw payload (events.raw_payload) is truncated here.
    raw_payload_max_bytes: int = 64 * 1024
    # Bound on queued light actions; see ActionQueue.
    dispatch_queue_limit: int = 32
    light_read_timeout_s: float = 2.0
    # Digest of WEBHOOK_TOKEN, or None when unset; only the digest is kept.
    webhook_token_digest: bytes | None = None
    # "real" (the default) or "fake"; see LIGHT_BACKEND above.
    light_backend: str = "real"
    # Log light commands instead of sending them; see LIGHT_DRY_RUN above.
    light_dry_run: bool = False

    @classmethod
    def from_env(cls, environ=None):
        """Settings from the environment.

        Raises auth.WebhookTokenError for an unusable WEBHOOK_TOKEN and LightBackendError for an
        unrecognised LIGHT_BACKEND or LIGHT_DRY_RUN.
        """
        environ = os.environ if environ is None else environ
        defaults = cls()
        return cls(
            db_path=Path(environ.get("DB_PATH", defaults.db_path)),
            rooms_config_path=Path(environ.get("ROOMS_CONFIG_PATH", defaults.rooms_config_path)),
            devices_secrets_path=Path(environ.get("DEVICES_SECRETS_PATH", defaults.devices_secrets_path)),
            webhook_max_body_bytes=env_int(environ, "WEBHOOK_MAX_BODY_BYTES", defaults.webhook_max_body_bytes),
            raw_payload_max_bytes=env_int(environ, "RAW_PAYLOAD_MAX_BYTES", defaults.raw_payload_max_bytes),
            dispatch_queue_limit=env_int(environ, "DISPATCH_QUEUE_LIMIT", defaults.dispatch_queue_limit),
            light_read_timeout_s=_read_timeout(environ),
            webhook_token_digest=auth.webhook_token_digest(environ.get("WEBHOOK_TOKEN", "")),
            light_backend=light_backend(environ),
            light_dry_run=light_dry_run(environ),
        )
