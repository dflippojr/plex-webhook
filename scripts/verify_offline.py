"""Offline verify stages for plex-webhook: see docs/ui-testing.md.

Run from the repository root:

    python scripts/verify_offline.py start          # service on a temp data dir, LIGHT_BACKEND=fake
    python scripts/verify_offline.py post play      # also pause, resume, stop, rate
    python scripts/verify_offline.py check          # stored events and recorded light commands
    python scripts/verify_offline.py stop
    python scripts/verify_offline.py refuse         # the startup refusals
    python scripts/verify_offline.py run            # start, every post, check, stop

Standard library only. The service listens on 127.0.0.1 and selects the fake light backend,
so no light command leaves the process; nothing here downloads anything or uses Docker.
The data dir is plex-webhook-verify under TMPDIR (or VERIFY_DIR when set); start empties it.
Every stage prints PASS lines and exits 0, or prints FAIL and exits 1.
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "verify"
DIR = Path(os.environ.get("VERIFY_DIR") or Path(tempfile.gettempdir()) / "plex-webhook-verify")
EVENTS = ("play", "pause", "resume", "stop", "rate")
# What each posted event makes the room do; media.rate is stored and changes no light.
LIGHT_ACTIONS = {"play": "dim", "pause": "restore", "resume": "dim", "stop": "restore", "rate": None}
LIGHTS = (("govee", "verify-govee-1"), ("tuya", "verify-tuya-1"), ("hass", "light.verify_hub_1"))
LEVELS = {"dim": 20, "restore": 100}
# Never handed to the service: the fake backend refuses to start beside them.
STRIPPED = ("GOVEE_API_KEY", "TUYA_ACCESS_ID", "TUYA_ACCESS_KEY", "HASS_URL", "HASS_TOKEN",
            "WEBHOOK_TOKEN", "ADMIN_API_TOKEN", "LIGHT_BACKEND", "LIGHT_DRY_RUN")
WAIT_S = 30


class StageFailed(Exception):
    pass


def check(condition, message):
    if not condition:
        raise StageFailed(message)


def service_env(**extra):
    env = {key: value for key, value in os.environ.items() if key not in STRIPPED}
    env.update(DB_PATH=str(DIR / "plex_events.db"), ROOMS_CONFIG_PATH=str(DIR / "rooms.yaml"),
               DEVICES_SECRETS_PATH=str(DIR / "devices.secrets.yaml"), LIGHT_BACKEND="fake")
    env.update(extra)
    return env


def uvicorn_command(port):
    return [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)]


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def base_url():
    return f"http://127.0.0.1:{(DIR / 'server.port').read_text().strip()}"


def server_log():
    path = DIR / "server.log"
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def query(sql, params=()):
    uri = (DIR / "plex_events.db").resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def summaries():
    return query("SELECT outcome, reason_code FROM audit_events WHERE action = 'light.action_summary' ORDER BY id")


def commands():
    path = DIR / "fake_light_commands.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def start():
    if DIR.exists():
        stop(quiet=True)
        shutil.rmtree(DIR)
    DIR.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "rooms.yaml", DIR / "rooms.yaml")
    port = free_port()
    (DIR / "server.port").write_text(str(port))
    with (DIR / "server.log").open("w") as log:
        process = subprocess.Popen(uvicorn_command(port), cwd=ROOT, env=service_env(), stdout=log,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    (DIR / "server.pid").write_text(str(process.pid))
    deadline = time.monotonic() + WAIT_S
    while True:
        check(process.poll() is None, f"service exited with {process.returncode}:\n{server_log()}")
        try:
            with urllib.request.urlopen(base_url() + "/health", timeout=2) as response:
                health = json.load(response)
            break
        except (urllib.error.URLError, ConnectionError):
            check(time.monotonic() < deadline, f"service did not answer /health in {WAIT_S}s:\n{server_log()}")
            time.sleep(0.2)
    check(health == {"status": "ok"}, f"unexpected /health answer {health!r}")
    check("reason=fake_light_backend" in server_log(), "the service did not log that the fake backend is selected")
    print(f"PASS start: pid={process.pid} url={base_url()} data_dir={DIR}")
    print("PASS start: GET /health -> {'status': 'ok'}; log has reason=fake_light_backend")


def multipart(payload):
    """The body Plex sends: multipart/form-data with one JSON ``payload`` field."""
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="payload"\r\n'
            f"Content-Type: application/json\r\n\r\n{payload}\r\n--{boundary}--\r\n").encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def post(event):
    check(event in EVENTS, f"unknown event {event!r}; use one of {', '.join(EVENTS)}")
    payload = (FIXTURES / f"media.{event}.json").read_text(encoding="utf-8")
    before_summaries, before_commands = len(summaries()), len(commands())
    body, content_type = multipart(payload)
    request = urllib.request.Request(base_url() + "/webhook", data=body, method="POST",
                                     headers={"Content-Type": content_type})
    with urllib.request.urlopen(request, timeout=WAIT_S) as response:
        status, answer = response.status, json.load(response)
    check(status == 200 and answer == {"status": "received", "event": f"media.{event}"},
          f"POST /webhook answered {status} {answer!r}")
    stored = query("SELECT id, event FROM events ORDER BY id DESC LIMIT 1")
    check(stored and stored[0][1] == f"media.{event}", f"media.{event} was not stored: {stored!r}")
    print(f"PASS post media.{event}: HTTP 200 {answer}; stored as event id={stored[0][0]}")
    action = LIGHT_ACTIONS[event]
    if action is None:
        time.sleep(1)  # time for a wrongly queued action to show up
        check(len(summaries()) == before_summaries and len(commands()) == before_commands,
              f"media.{event} must not change a light")
        print(f"PASS post media.{event}: no light action (stored only)")
        return
    deadline = time.monotonic() + WAIT_S
    while len(summaries()) == before_summaries:
        check(time.monotonic() < deadline, f"no light.action_summary for media.{event} in {WAIT_S}s")
        time.sleep(0.1)
    outcome, reason = summaries()[-1]
    new = commands()[before_commands:]
    expected = [{"action": action, "brand": brand, "id": light_id, "brightness": LEVELS[action], "turn_on": True}
                for brand, light_id in LIGHTS]
    check(new == expected, f"media.{event} recorded {new!r}, expected {expected!r}")
    print(f"PASS post media.{event}: {action} queued; light.action_summary={outcome}/{reason}")
    for command in new:
        print(f"  fake {command['action']:<7} {command['brand']:<5} {command['id']:<18} "
              f"brightness={command['brightness']} turn_on={command['turn_on']}")


def check_stage():
    events = [row[0] for row in query("SELECT event FROM events ORDER BY id")]
    check(events == [f"media.{event}" for event in EVENTS], f"stored events {events!r}")
    print(f"PASS check: {len(events)} events stored: {', '.join(events)}")
    expected = [{"action": action, "brand": brand, "id": light_id, "brightness": LEVELS[action], "turn_on": True}
                for action in (LIGHT_ACTIONS[event] for event in EVENTS) if action
                for brand, light_id in LIGHTS]
    recorded = commands()
    check(recorded == expected, f"recorded light commands {recorded!r}, expected {expected!r}")
    print(f"PASS check: {len(recorded)} light commands recorded by the fake backend "
          "(dim, restore, dim, restore x govee, tuya, hass)")
    outcomes = sorted({row[0] for row in query(
        "SELECT outcome FROM audit_events WHERE action = 'light.result'")})
    check(outcomes == ["unconfirmed"], f"light.result outcomes {outcomes!r}")
    results = query("SELECT COUNT(*) FROM audit_events WHERE action = 'light.result'")[0][0]
    print(f"PASS check: {results} light.result audit rows, all unconfirmed (nothing was sent)")
    transports = ("[lan]", "[local]", "[cloud]", "[hub]")
    sent = [line for line in server_log().splitlines() if any(transport in line for transport in transports)]
    check(not sent, f"a real transport logged a command: {sent!r}")
    print("PASS check: no real transport (lan, local, cloud, hub) in the server log")


def alive(pid):
    """Whether ``pid`` still runs; reaps it when it is this process's own child (the run stage)."""
    try:
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def stop(quiet=False):
    pid_file = DIR / "server.pid"
    if not pid_file.exists():
        if not quiet:
            print("PASS stop: no service running")
        return
    pid = int(pid_file.read_text())
    if alive(pid):
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + WAIT_S
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if alive(pid):
            os.kill(pid, signal.SIGKILL)
    pid_file.unlink()
    if not quiet:
        print(f"PASS stop: service pid={pid} stopped")


def refuse():
    """Each refused start: exit 2, one reason line, never the value, no traceback, nothing bound."""
    DIR.mkdir(parents=True, exist_ok=True)
    secrets = DIR / "refuse.devices.secrets.yaml"
    secrets.write_text("devices:\n  verify-tuya-1:\n    local_key: synthetic-local-key\n", encoding="utf-8")
    cases = [
        ("GOVEE_API_KEY set", {"GOVEE_API_KEY": "synthetic-govee-key"}, "synthetic-govee-key",
         "code=device_key_set variable=GOVEE_API_KEY"),
        ("HASS_TOKEN set", {"HASS_TOKEN": "synthetic-hass-token"}, "synthetic-hass-token",
         "code=device_key_set variable=HASS_TOKEN"),
        ("secrets file lists a device", {"DEVICES_SECRETS_PATH": str(secrets)}, "synthetic-local-key",
         "code=devices_secrets_loaded variable=DEVICES_SECRETS_PATH"),
        ("LIGHT_BACKEND=Fake (typo)", {"LIGHT_BACKEND": "Fake"}, None,
         "code=unrecognised_value variable=LIGHT_BACKEND"),
    ]
    for name, extra, secret, reason in cases:
        result = subprocess.run(uvicorn_command(free_port()), cwd=ROOT, env=service_env(**extra),
                                capture_output=True, text=True, timeout=WAIT_S, stdin=subprocess.DEVNULL)
        output = (result.stdout + result.stderr).strip()
        lines = output.splitlines()
        check(result.returncode == 2, f"{name}: exit {result.returncode}, expected 2:\n{output}")
        check(len(lines) == 1 and f"ERROR reason=light_backend_refused {reason}" in lines[0],
              f"{name}: expected one refusal line, got:\n{output}")
        check(secret is None or secret not in output, f"{name}: the output shows the secret value")
        print(f"PASS refuse {name}: exit 2; {lines[0].split(' ERROR ')[1]}")
    secrets.unlink()


def run():
    start()
    try:
        for event in EVENTS:
            post(event)
        check_stage()
    finally:
        stop()


def main(argv):
    stages = {"start": start, "check": check_stage, "stop": stop, "refuse": refuse, "run": run}
    try:
        if len(argv) == 2 and argv[0] == "post":
            post(argv[1])
        elif len(argv) == 1 and argv[0] in stages:
            stages[argv[0]]()
        else:
            print((__doc__ or "").strip(), file=sys.stderr)
            return 2
    except (StageFailed, OSError, sqlite3.Error) as exc:
        print(f"FAIL {' '.join(argv)}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
