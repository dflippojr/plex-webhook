"""Append contract for safe audit records; no device or payload imports, and of app only app.storage.

Every append owns its connection. Callers must handle failures without retrying
their side effects. There is deliberately no update/delete API here.
"""
import hashlib
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from app import deadline as deadlines, storage

# The audit table as one script; app.storage owns the DDL and its migrations.
SCHEMA = storage.AUDIT_SCHEMA

# Only fixed vocabulary, generated UUIDs, numeric legacy event IDs and counts
# enter the trail. Plex account/client claims are deliberately omitted in v1.
# Actor kinds are fixed: webhook senders are the unverified ``plex-server``
# client, denied callers stay anonymous, and a valid admin token is the verified
# ``owner-admin`` client identity (see app.auth); never a request-supplied name.
# ``playback_expiry`` is the service restoring a room whose play went stale.
ACTOR_IDS = {"plex_server": "plex-server", "admin_token": "owner-admin", "playback_expiry": "playback-expiry"}
ACTOR_VERIFIED = {"admin_token": 1}
LIGHT_FAILURE_REASONS = {
    "unsupported_brand", "missing_credentials", "missing_model", "no_address", "library_unavailable",
    "send_error", "request_failed", "tuya_rejected", "unexpected_error",
    "hub_rejected", "invalid_entity_id", "brightness_only_unsupported",
    "light_off", "manual_change", "no_record", "dry_run", "already_back", "restore_pending", "group_unsupported",
}
# Per-light brightness decisions: outcome is the decision, reason the evidence behind it.
LIGHT_DECISIONS = {
    # brightness_changed: by hand, so it stays and only the colour temperature the dim set goes back.
    # reported_late: so soon after the dim that the light may still report what it was before it.
    "restored": {"within_tolerance", "brightness_changed", "reported_late", "already_back"},
    "skipped_manual_change": {"brightness_changed", "turned_off"},
    "skipped_was_off": {"was_off"},
    # state_unknown: the dim could not read the light either, so the restore never switches it on.
    "restore_without_read": {"read_failed", "state_unknown"},
    "dim_recorded": {"read_ok", "read_failed", "at_dim_level"},
    # turned_off: a re-dim found a light off that an earlier dim had dimmed.
    "dim_skipped_off": {"was_off", "turned_off"},
    "dim_kept_original": {"record_exists", "read_failed"},
}
# Admin-route denials, in the order main.py pre-creates their metric labels.
DENIAL_REASONS = ("auth_unconfigured", "missing_credential", "invalid_credential")
CONFIG_REJECTIONS = {"invalid_config", "config_unavailable"}
OPERATIONS = {
    "webhook.receipt": ("webhook", "plex_server", "webhook", {
        "received": {"accepted", "server_not_allowed"},
        "rejected": {"missing_payload", "invalid_json", "invalid_payload", "invalid_form"},
        # A missing or wrong WEBHOOK_TOKEN; the caller is recorded as anonymous.
        "denied": {"invalid_token"},
    }),
    "rooms.reload": ("http", "anonymous", "rooms", {
        "activated": {"loaded"}, "rejected": CONFIG_REJECTIONS, "denied": set(DENIAL_REASONS),
    }),
    "rooms.validate": ("http", "anonymous", "rooms", {
        "validated": {"valid"}, "rejected": CONFIG_REJECTIONS, "denied": set(DENIAL_REASONS),
    }),
    "rooms.read": ("http", "anonymous", "rooms", {"denied": set(DENIAL_REASONS)}),
    # A read-only light check; per-light values never enter the trail.
    "lights.check": ("http", "anonymous", "room", {
        "completed": {"read"}, "rejected": {"unknown_room"},
        "failed": {"timed_out", "queue_overflow", "superseded", "shutdown", "check_error"},
        "denied": set(DENIAL_REASONS),
    }),
    "clients.read": ("http", "anonymous", "clients", {"denied": set(DENIAL_REASONS)}),
    "service.config_load": ("service", "system", "rooms", {"activated": {"loaded"}, "rejected": CONFIG_REJECTIONS}),
    # Light-action records share the originating receipt's correlation ID and carry the
    # initiating actor in ``detail.on_behalf_of``. Outcomes are transport evidence, never
    # proof of physical state: command_sent / request_accepted_by_transport / unconfirmed.
    "light.action_queued": ("dispatcher", "system", "room", {"queued": {"accepted"}}),
    "light.result": ("dispatcher", "system", "light", {
        "command_sent": {"lan_command_sent"},
        "request_accepted_by_transport": {"local_accepted", "cloud_accepted", "hub_accepted"},
        "unconfirmed": {"result_unconfirmed"},
        "failed": LIGHT_FAILURE_REASONS,
        "skipped": LIGHT_FAILURE_REASONS,
    }),
    "light.decision": ("dispatcher", "system", "light", LIGHT_DECISIONS),
    "light.action_summary": ("dispatcher", "system", "room", {
        "completed_unverified": {"all_sent"}, "partial": {"mixed_results"},
        "unconfirmed": {"all_unconfirmed", "some_unconfirmed", "no_results"},
        "failed": {"all_failed", "dispatcher_error"},
        "skipped": {"all_skipped", "no_lights", "own_playback_active", "owned_by_newer_source", "superseded",
                    "queue_overflow", "shutdown"},
    }),
}
LIGHT_REQUESTS = {"dim", "restore"}
LIGHT_TRANSPORTS = {"lan", "local", "cloud", "hub", "none"}
LIGHT_CREDENTIAL_SOURCES = {"none", "environment", "device_config"}
LIGHT_STEPS = ("turn", "brightness", "color_temp")
LABEL_LIMIT = 128
CHANGE_PATHS = {"rooms", "rooms.count", "rooms.plex_clients", "rooms.lights", "rooms.other"}
DETAIL_ACTIONS = {"light.action_queued", "light.result", "light.decision", "light.action_summary"}
RECORD_COLUMNS = ("recorded_at", "correlation_id", "source", "actor_kind", "actor_id", "actor_verified",
                  "action", "target_kind", "target_id", "outcome", "reason_code", "changed_fields", "checksum")
WRITE_LOCK = RLock()
# How long one audit write waits for another connection's SQLite write lock (seconds).
LOCK_WAIT_S = 0.25


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def correlation_id():
    return str(uuid4())


def has_detail_column(conn):
    return "detail" in {row[1] for row in conn.execute("PRAGMA table_info(audit_events)")}


def checksum(record):
    """Unkeyed per-record checksum; not proof against a machine owner."""
    content = {key: value for key, value in record.items() if key not in {"id", "checksum"}}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def configuration_changes(before, after):
    """Counts of changed room groups; paths never contain room names or values."""
    result = {}
    keys = set(before) | set(after)
    if set(before) != set(after):
        result["rooms"] = len(set(before) ^ set(after))
    if len(before) != len(after):
        result["rooms.count"] = abs(len(before) - len(after))
    for field in ("plex_clients", "lights"):
        count = sum(before.get(key, {}).get(field, []) != after.get(key, {}).get(field, []) for key in keys)
        if count:
            result[f"rooms.{field}"] = count
    count = sum(
        {k: v for k, v in before.get(key, {}).items() if k not in {"plex_clients", "lights"}}
        != {k: v for k, v in after.get(key, {}).items() if k not in {"plex_clients", "lights"}}
        for key in keys
    )
    if count:
        result["rooms.other"] = count
    return result


def _label(value):
    """Configured IDs only: bounded strings, never request or exception text."""
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid audit label")
    return value[:LABEL_LIMIT]


def _choice(value, allowed):
    if value not in allowed:
        raise ValueError("Invalid audit detail")
    return value


def _steps(value):
    value = list(value)
    if any(step not in LIGHT_STEPS for step in value) or len(set(value)) != len(value):
        raise ValueError("Invalid audit detail")
    return [step for step in LIGHT_STEPS if step in value]


def _number(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Invalid audit detail")
    return value


def clean_detail(action, detail):
    """Rebuild detail from fixed vocabulary; unknown keys and free text never pass through."""
    detail = dict(detail)
    result_outcomes = OPERATIONS["light.result"][3]
    cleaned = {"action_id": str(UUID(detail["action_id"])), "request": _choice(detail["request"], LIGHT_REQUESTS)}
    actor = _choice(detail["on_behalf_of"], ACTOR_IDS)
    cleaned["on_behalf_of"] = {"kind": actor, "id": ACTOR_IDS[actor], "verified": ACTOR_VERIFIED.get(actor, 0)}
    if detail.get("event_id") is not None:
        cleaned["event_id"] = _number(detail["event_id"], 2 ** 63 - 1)
    if action == "light.action_queued":
        cleaned["targets"] = [
            {"brand": _label(t["brand"]), "id": _label(t["id"]),
             "brightness": None if t["brightness"] is None else _number(t["brightness"], 100)}
            for t in detail["targets"]
        ]
    elif action == "light.result":
        cleaned["brand"] = _label(detail["brand"])
        cleaned["transport"] = _choice(detail["transport"], LIGHT_TRANSPORTS)
        cleaned["credential_source"] = _choice(detail["credential_source"], LIGHT_CREDENTIAL_SOURCES)
        cleaned["progress"] = _steps(detail["progress"])
        cleaned["attempts"] = [
            {"transport": _choice(a["transport"], LIGHT_TRANSPORTS),
             "credential_source": _choice(a["credential_source"], LIGHT_CREDENTIAL_SOURCES),
             "outcome": _choice(a["outcome"], result_outcomes),
             "reason_code": _choice(a["reason_code"], set().union(*result_outcomes.values())),
             "progress": _steps(a["progress"])}
            for a in detail["attempts"]
        ]
    elif action == "light.decision":
        cleaned["brand"] = _label(detail["brand"])
        for key in ("dim_percent", "restore_percent", "observed_percent"):
            value = detail.get(key)
            cleaned[key] = None if value is None else _number(value, 100)
        for key in ("dim_kelvin", "restore_kelvin", "observed_kelvin"):  # only when a colour temperature is involved
            if detail.get(key) is not None:
                cleaned[key] = _number(detail[key], 100_000)
    else:
        cleaned["counts"] = {
            _choice(key, result_outcomes): _number(value, 10 ** 6) for key, value in dict(detail["counts"]).items()
        }
    return cleaned


def append(path, *, action, outcome, reason_code, correlation, changed_fields=None, event_id=None,
           admin=False, target_id=None, detail=None, deadline=None):
    """Insert one validated record using an owned connection and bounded lock wait.

    With a ``deadline`` (a shutdown's), the WRITE_LOCK wait and the SQLite busy wait both
    end by it, and app.deadline.DeadlineExceeded is raised, writing nothing, once it passes.

    A later worker may call this contract with its own path/correlation; it must
    never share main.db_conn. Only the operations above are supported in v1.
    """
    source, actor, target, outcomes = OPERATIONS[action]
    if outcome == "denied":
        if admin:
            raise ValueError("Denied callers are never verified")
        actor = "anonymous"
    elif admin:
        actor = "admin_token"
    if reason_code not in outcomes[outcome]:
        raise ValueError("Invalid audit result")
    correlation = str(UUID(correlation))
    changes = dict(changed_fields or {})
    if any(key not in CHANGE_PATHS or type(value) is not int or value < 0 for key, value in changes.items()):
        raise ValueError("Invalid audit changes")
    if changes and outcome != "activated":
        raise ValueError("Only activation records changes")
    if event_id is not None and (action != "webhook.receipt" or type(event_id) is not int or event_id < 1):
        raise ValueError("Invalid audit target")
    if target_id is not None and target not in {"room", "light"}:
        raise ValueError("Invalid audit target")
    if (detail is None) == (action in DETAIL_ACTIONS):
        raise ValueError("Invalid audit detail")
    cleaned_detail = clean_detail(action, detail) if detail is not None else None
    record = dict(recorded_at=utc_now(), correlation_id=correlation, source=source,
                  actor_kind=actor, actor_id=ACTOR_IDS.get(actor),
                  actor_verified=ACTOR_VERIFIED.get(actor, 0), action=action,
                  target_kind="event" if event_id is not None else target,
                  target_id=str(event_id) if event_id is not None else (_label(target_id) if target_id else None),
                  outcome=outcome, reason_code=reason_code, changed_fields=changes)
    if cleaned_detail is not None:
        record["detail"] = cleaned_detail  # legacy rows have no detail key, so their checksums stay valid
    record["checksum"] = checksum(record)
    record["changed_fields"] = json.dumps(changes, sort_keys=True, separators=(",", ":"))
    detail_json = json.dumps(cleaned_detail, sort_keys=True, separators=(",", ":")) if cleaned_detail else None
    # mode=rw prevents accidentally creating a second database after a bad path. The table
    # and its detail column exist already: service startup migrated the file (app.storage).
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    deadlines.acquire(WRITE_LOCK, deadline)
    try:
        left = deadlines.remaining(deadline)
        busy = LOCK_WAIT_S if left is None else min(LOCK_WAIT_S, left)
        with closing(storage.connect(uri, uri=True, timeout=busy)) as conn, conn:
            cursor = conn.execute(
                """INSERT INTO audit_events (
                    recorded_at, correlation_id, source, actor_kind, actor_id, actor_verified,
                    action, target_kind, target_id, outcome, reason_code, changed_fields, checksum, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                tuple(record[key] for key in RECORD_COLUMNS) + (detail_json,),
            )
    finally:
        WRITE_LOCK.release()
    return cursor.lastrowid
