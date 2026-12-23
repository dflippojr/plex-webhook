# Offline verify contract

How to start plex-webhook and drive it with no network, no Docker and no real
light, bulb, plug, hub or Plex server. An independent verifier runs these stages
in a sandbox to check a pull request's acceptance criteria. People can run them
too.

The service has no web UI. Each stage below drives its HTTP API, reads the SQLite
store and reads the light commands the fake light backend recorded.

## The fake light backend (`LIGHT_BACKEND`)

| `LIGHT_BACKEND` | Light backend |
| --- | --- |
| unset or empty (the default) | The real controllers: Govee, Tuya and Home Assistant, exactly as before. |
| `fake` | Every `govee`, `tuya` and `hass` light goes to `FakeController` (`app/lights.py`). It sends nothing and opens no socket. It records each command it would have sent: action, brand, light id, brightness percent and `turn_on`. |
| anything else | Startup is refused. The value is case- and space-sensitive, so a typo never falls back to the real controllers or to the fake. |

The fake records every command in three places:

- **A file.** One JSON line per command goes to `fake_light_commands.jsonl`, in
  the directory that holds the database (`DB_PATH`).
- **The log.** It writes one `reason=fake_light_command` line per command.
- **The audit trail.** Each command's `light.result` row has outcome
  `unconfirmed` and transport `none`, because nothing was sent.

A fake light starts on at 100% and then follows the commands it receives. A dim
followed by a restore therefore reads back what was set, just as a real bulb
would. A light with an unknown brand still goes to `NullController`, unchanged.

**The refusal rule.** With `LIGHT_BACKEND=fake`, the service refuses to start if
real device secrets are loaded:

- any of `GOVEE_API_KEY`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_KEY`, `HASS_URL` or
  `HASS_TOKEN` is set to a non-empty value;
- the devices secrets file (`DEVICES_SECRETS_PATH`, default
  `/config/devices.secrets.yaml`) lists at least one device under `devices:`;
- that file exists but cannot be read or parsed (the check fails closed).

A missing secrets file, an empty one, or one whose `devices:` is empty is fine.

A refused start, including one refused for an unrecognised value, logs one line
and exits with status 2 before the service opens its store or binds a port. The
line names the variable, never its value. There is no traceback. For example:

```
2026-12-08 22:17:40,244 ERROR reason=light_backend_refused code=device_key_set variable=GOVEE_API_KEY
```

The three codes are `device_key_set`, `devices_secrets_loaded` (or
`devices_secrets_unreadable`) and `unrecognised_value`.

## Before the network is cut

Install once, from the repository root, with Python 3.14 (`.python-version`) or
3.12:

```sh
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes --only-binary :all: -r requirements-dev.lock
```

After that, no stage downloads anything, calls Docker, or reaches anything except
`127.0.0.1`. The stages need the loopback interface to be up. A bare network
namespace has it down: under `unshare -rn`, run `ip link set lo up` first.

## Stages

Run each stage from the repository root as one command. All stages share one data
directory, `plex-webhook-verify` under `$TMPDIR` (or `VERIFY_DIR` when set), and
`start` empties it first.

The service runs as `python -m uvicorn app.main:app` on `127.0.0.1`, on a free
port, with:

- `LIGHT_BACKEND=fake`;
- the placeholder rooms file `tests/fixtures/verify/rooms.yaml`: one room with one
  `govee`, one `tuya` and one `hass` light;
- a `DEVICES_SECRETS_PATH` that does not exist;
- `GOVEE_API_KEY`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_KEY`, `HASS_URL`, `HASS_TOKEN`,
  `WEBHOOK_TOKEN`, `ADMIN_API_TOKEN` and `LIGHT_DRY_RUN` removed from its environment.

The posted payloads are the synthetic Plex webhook bodies in
`tests/fixtures/verify/media.<event>.json`. Each is sent as multipart form data
with one `payload` field, as Plex sends it.

Each stage prints `PASS` lines and exits 0. On a failure it prints `FAIL <stage>:
<why>` and exits 1.

### 1. Start the service

```sh
python scripts/verify_offline.py start
```

```
PASS start: pid=1697118 url=http://127.0.0.1:40489 data_dir=/tmp/plex-webhook-verify
PASS start: GET /health -> {'status': 'ok'}; log has reason=fake_light_backend
```

### 2. Post play, pause, resume, stop and rate

Run each command after the previous one passes. Each post waits for the light
action that event queued to finish (its `light.action_summary` audit row) before
it checks the recorded commands.

```sh
python scripts/verify_offline.py post play
python scripts/verify_offline.py post pause
python scripts/verify_offline.py post resume
python scripts/verify_offline.py post stop
python scripts/verify_offline.py post rate
```

`play` and `resume` dim the room to 20%. `pause` and `stop` restore it to the
100% the fake read before dimming. `rate` is stored and changes no light. Passing
output for `play` and `rate`:

```
PASS post media.play: HTTP 200 {'status': 'received', 'event': 'media.play'}; stored as event id=1
PASS post media.play: dim queued; light.action_summary=unconfirmed/all_unconfirmed
  fake dim     govee verify-govee-1     brightness=20 turn_on=True
  fake dim     tuya  verify-tuya-1      brightness=20 turn_on=True
  fake dim     hass  light.verify_hub_1 brightness=20 turn_on=True
PASS post media.rate: HTTP 200 {'status': 'received', 'event': 'media.rate'}; stored as event id=5
PASS post media.rate: no light action (stored only)
```

### 3. Check the stored events and the recorded light commands

```sh
python scripts/verify_offline.py check
```

```
PASS check: 5 events stored: media.play, media.pause, media.resume, media.stop, media.rate
PASS check: 12 light commands recorded by the fake backend (dim, restore, dim, restore x govee, tuya, hass)
PASS check: 12 light.result audit rows, all unconfirmed (nothing was sent)
PASS check: no real transport (lan, local, cloud, hub) in the server log
```

To read the raw records yourself:

- the commands are in `$TMPDIR/plex-webhook-verify/fake_light_commands.jsonl`;
- the audit trail is readable with
  `python -m app.audit_cli --db "$TMPDIR/plex-webhook-verify/plex_events.db" list`;
- the server log is `$TMPDIR/plex-webhook-verify/server.log`.

### 4. Stop the service

```sh
python scripts/verify_offline.py stop
```

```
PASS stop: service pid=1697118 stopped
```

### 5. The startup refusals

This stage starts the service four times, each time in a way that must be
refused, and needs no running service. Each attempt must exit 2 with exactly one
refusal line and must not show the synthetic secret.

```sh
python scripts/verify_offline.py refuse
```

```
PASS refuse GOVEE_API_KEY set: exit 2; reason=light_backend_refused code=device_key_set variable=GOVEE_API_KEY
PASS refuse HASS_TOKEN set: exit 2; reason=light_backend_refused code=device_key_set variable=HASS_TOKEN
PASS refuse secrets file lists a device: exit 2; reason=light_backend_refused code=devices_secrets_loaded variable=DEVICES_SECRETS_PATH
PASS refuse LIGHT_BACKEND=Fake (typo): exit 2; reason=light_backend_refused code=unrecognised_value variable=LIGHT_BACKEND
```

### All of stages 1 to 4 at once

```sh
python scripts/verify_offline.py run
```

This runs start, every post, check and stop, and stops the service even when a
step fails. `tests/test_fake_backend.py` runs `run` and `refuse` in the test
suite, so CI fails if a stage drifts from this document.
