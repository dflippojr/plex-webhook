# plex-webhook

A Plex Pass webhook receiver that captures play/pause/stop/rate events and
can dim/restore lights per room based on which Plex client is playing.

Phases 1–3 are built. Open work is tracked as GitHub issues, mirrored from
`docs/backlog.yaml` (finished items stay there marked `status: done`):

- [#2](https://github.com/dflippojr/plex-webhook/issues/2) wire live `rooms.yaml` and device credentials, then dim on real playback
- [#3](https://github.com/dflippojr/plex-webhook/issues/3) verify Govee LAN control against a real bulb (blocked on #2)
- [#4](https://github.com/dflippojr/plex-webhook/issues/4) verify Tuya/Gosund DPS indices against a real device (blocked on #2)
- [#189](https://github.com/dflippojr/plex-webhook/issues/189) remove the legacy `events.jsonl` pruning code one release after #183 stopped writing the log
- prune stored events and audit rows without stopping the service, now that the database runs in WAL mode (backlog `online-retention`, not filed yet)
- delete the light tolerance code and the test-only functions, after #184 declared the controller contract (backlog `light-controller-cleanup`, not filed yet)
- remove the Govee and Tuya controllers once the #2 exit test has passed through the Home Assistant hub (#181 stage 3, backlog `remove-device-controllers`, not filed yet)

The next planned steps are those three hardware checks; they need the owner's devices
and accounts.

## Run

Run these from the repository root on the Linux host. The container runs as an
unprivileged user (uid 10001), so `./data` must be writable by that uid. Docker
creates a missing bind-mount directory owned by root, so hand it over once,
before the first start:

```sh
mkdir -p data
sudo chown -R 10001 data
docker compose up -d --build
```

#### Who can reach the service

The compose file publishes the service on the host's loopback only
(`127.0.0.1:9800`), for Plex Media Server on the same host, and publishes no LAN
port. The loopback mapping is not the only way in, though. Two groups of callers
can reach the service:

- processes on the host, through the loopback mapping;
- other containers on the Docker network the service shares with the
  monitoring stack (it is there for the `/metrics` scrape), which reach the
  container directly.

The admin routes always need `ADMIN_API_TOKEN`. The webhook needs a secret only
when `WEBHOOK_TOKEN` is set, so set it (see [Webhook token](#webhook-token)).
`/health` and `/metrics` stay open to both groups.

Dependencies install from `requirements.lock`, which locks every
transitive package with hashes. After editing the direct pins in
`requirements.txt`, regenerate it with `./scripts/lock_requirements.sh`
(needs Docker) and commit both files.

## Govee LAN setup

**For Docker bridge networking, reserve each Govee bulb's address in DHCP and
set its static `ip` in `config/devices.secrets.yaml`.** Multicast discovery may
not reach bulbs across Docker networks, VLANs, or AP isolation. A configured
static IP skips discovery. Discovered addresses are cached for 15 minutes, but
a static `ip` is still the recommendation. Start from
[`config/devices.secrets.yaml.example`](config/devices.secrets.yaml.example)
and follow [the LAN Control setup](SETUP.md#2-enable-govee-lan-control-primary-per-device).

Discovery accepts only a private (RFC 1918) IPv4 literal matching the reply's
source address. Malformed or invalid replies are ignored; if discovery finds
no usable address, control falls back to the cloud when `GOVEE_API_KEY` and
the light's `model` are configured.

## Configure in Plex

Plex web UI → Settings → Account → Webhooks → Add Webhook. With `WEBHOOK_TOKEN`
set (recommended; see [Webhook token](#webhook-token)), put the token at the end
of the path:

```
http://127.0.0.1:9800/webhook/<WEBHOOK_TOKEN>
```

Without a token the URL is `http://127.0.0.1:9800/webhook`.

(Requires Plex Pass, confirmed active on this account.)

## Endpoints

- `POST /webhook/{token}` — Plex webhook target when `WEBHOOK_TOKEN` is set (see Webhook token).
- `POST /webhook` — Plex webhook target when `WEBHOOK_TOKEN` is unset (unauthenticated; see Route permissions).
- `GET /health` — liveness check (public).
- `GET /metrics` — Prometheus metrics (public, for monitoring).
- `GET /clients` (admin token) — every distinct Plex client (`title` + `uuid`) seen in
  captured events, with event count and last-seen time. Use this to find
  the exact identifiers to put in your local `config/rooms.yaml`.
- `GET /rooms` (admin token) — the currently loaded room config.
- `GET /rooms/{room}/lights` (admin token) — read-only check of every light configured for
  a room: whether it answered, on/off, brightness and which transport answered, without
  playing anything. See "Checking a room's lights" under Phase 3.
- `POST /rooms/validate` (admin token) — check the configured room file without activating it.
- `POST /rooms/reload` (admin token) — reload `config/rooms.yaml` without restarting the
  container (edits to the file otherwise only take effect on restart).

### Route permissions

| Route | Access | Audit actor |
| --- | --- | --- |
| `GET /health`, `GET /metrics` | public | none |
| `POST /webhook/{token}` | `WEBHOOK_TOKEN` in the URL path, when it is set | `plex-server`, unverified |
| `POST /webhook` | unauthenticated when `WEBHOOK_TOKEN` is unset; otherwise always 404 | `plex-server`, unverified; a denied request is anonymous |
| `GET /rooms`, `GET /rooms/{room}/lights`, `GET /clients`, `POST /rooms/validate`, `POST /rooms/reload` | `Authorization: Bearer <ADMIN_API_TOKEN>` | `owner-admin`, verified |

Missing or wrong credentials return 401; an unset or shorter-than-16-character
`ADMIN_API_TOKEN` fails closed with 503 `{"detail":"Admin authentication
unavailable"}`. The token is only read from the environment, compared in
constant time, and never logged or audited. The examples below read the token
from the `ADMIN_API_TOKEN` shell variable; `set -a; . ./.env; set +a` exports
it from `.env`. Example:

```sh
curl -X POST -H "Authorization: Bearer $ADMIN_API_TOKEN" http://127.0.0.1:9800/rooms/reload
```

What this establishes: the caller holds the shared secret (`owner-admin` is a
client identity, not a named person). Request-supplied actor headers,
`X-Forwarded-*` and Plex `Account.title`/`Player` fields are never used for
identity; `plex-server` is a label for the webhook route and proves nothing
about who sent it. Without `WEBHOOK_TOKEN`, any caller that can reach the
service (see [Who can reach the service](#who-can-reach-the-service)) can post
a webhook. Denied admin requests are counted in
`plex_webhook_admin_denials_total{reason}` and audited with fixed reason codes
(`missing_credential`, `invalid_credential`, `auth_unconfigured`). Denied
admin and webhook requests share one cap of 20 audit rows per minute; every
one is still counted. No attempted token, header, IP or body is stored. `/metrics` labels carry only fixed or
configured values (see Phase 2 below), never Plex-supplied names. Rotation: change `ADMIN_API_TOKEN` in `.env` and
redeploy; there is no live rotation.

### Webhook token

Plex sends no credential with a webhook, but it accepts any webhook URL, so a
secret in the URL is how the webhook authenticates. To turn it on:

1. Generate a token. It must be at least 32 characters from `A-Z`, `a-z`,
   `0-9`, `-`, `_`, `.` and `~`:
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Set `WEBHOOK_TOKEN` in `.env` and recreate the container:
   `docker compose up -d`.
3. In Plex (Settings → Account → Webhooks), replace the webhook URL with
   `http://127.0.0.1:9800/webhook/<WEBHOOK_TOKEN>` and save. Plex delivers to the
   new URL from then on.

With the token set, only `POST /webhook/<WEBHOOK_TOKEN>` is accepted. The
token goes in the path only; a `?token=` query is not accepted. A request with
no token or a wrong one gets **404** `{"detail":"Not Found"}`, the same answer
as a route that does not exist, before its body is read. It stores no `events`
row and runs no light action. It is counted in
`plex_webhook_rejected_requests_total{reason="invalid_token"}` and audited as
`webhook.receipt` `denied/invalid_token` with an anonymous actor, within the
shared cap above.

The token is read from the environment once at startup and kept only as a
digest. The comparison runs in constant time. The token never appears in
responses, audit rows or metrics, and the access log shows webhook paths as
`/webhook/[redacted]`. A value shorter than 32 characters, or one with other
characters, stops the service at startup with an error that does not include
it. When `WEBHOOK_TOKEN` is unset or empty, `POST /webhook` takes any request
as before, `/webhook/{token}` answers 404, and startup logs a warning
(`reason=webhook_token_unset`).

Rotation: change `WEBHOOK_TOKEN` in `.env`, recreate the container and update
the Plex URL; deliveries fail with 404 between those two steps. Rollback: unset
`WEBHOOK_TOKEN`, recreate the container and point Plex back at
`http://127.0.0.1:9800/webhook`.

Both room operations read the same file (`ROOMS_CONFIG_PATH`, default
`/config/rooms.yaml`). Validation returns HTTP 200 with
`{"status":"valid","rooms":["living_room","bedroom"]}`; reload retains
`{"status":"reloaded","rooms":["living_room","bedroom"]}`. Validation never
changes the active mapping, playback state, gauges, or lights. Reload publishes
the mapping only after the entire candidate succeeds. A reload while a room is
dimmed never strands its lights; see "Reloading while a room is dimmed" under
Phase 3.

Invalid YAML or schema returns HTTP 422, for example:

```json
{"detail":[{"path":"rooms.den.plex_clients[0]","code":"expected_mapping"}]}
```

Paths identify the field to fix (`$` means the document root). Codes include
`invalid_yaml`, `recursive_yaml`, `duplicate_key`, `expected_mapping`,
`expected_list`, `expected_string`, `expected_string_or_null`, and
`expected_nonempty_string`. `conflicting_client` reports both entries when a
UUID or a trimmed, lowercase nonempty title belongs to different rooms;
UUID matches take precedence over titles. `expected_one_player` rejects a room
whose `plex_clients` does not hold exactly one entry (the error says to create one
room per player). `light_in_multiple_rooms` reports both paths when a light `id`
appears more than once. `expected_percent` / `expected_integer` reject a
brightness or data-point value that is not a whole number in range (booleans and
strings are not numbers). Errors omit client identifiers, light values, YAML
source fragments, and filesystem details.

The root, `rooms`, and each room must be mappings. When present, `plex_clients`
and `lights` must be lists of mappings. Client UUID/title and optional light
name/model accept strings or null; light brand/id require nonempty strings.
Each room has exactly one Plex player, and each light belongs to exactly one room.
Extra fields and unknown light brands are preserved. Empty files, omitted
`rooms`, and `rooms: {}` are valid empty configurations.

A missing or unreadable file returns HTTP 503 with
`{"detail":"Rooms configuration unavailable"}`. Every failed validate/reload
preserves the last valid mapping and dispatcher state. Invalid startup config
logs a sanitized error and starts with empty mappings, keeping raw webhook
capture available; a missing startup file also leaves dispatch disabled.

## Phase 1 — raw event capture

Each accepted delivery is stored as one row of the `events` table in
`./data/plex_events.db` (SQLite): `received_at`, `event` type, the decoded
payload as JSON text in `raw_payload`, and the metadata of any file part (e.g. a
thumbnail) in `attachments`, a JSON list of `field`, `filename` and
`content_type` (`[]` when there is none; the file bytes are not kept). Rows
stored before the column existed have `attachments` NULL. This includes
deliveries whose payload is missing or not valid JSON, including JSON nested too deeply to parse and the non-standard
`NaN`, `Infinity` and `-Infinity` tokens (`invalid_json`), and a
payload SQLite cannot store, such as a lone UTF-16 surrogate or an integer beyond
64 bits in a stored field (`invalid_payload`); both return 200 and are not dispatched.
It does **not** include requests rejected before storage:
`invalid_form` (400), oversized requests (413) and handler crashes leave no
`events` row (the audit trail and metrics still note them where applicable).

Earlier releases also appended each delivery to `./data/events.jsonl`. That file
is no longer written; an existing one is left in place and is still trimmed by the
retention command below, so its old lines age out.

### Request and storage bounds

The webhook may be unauthenticated (see Webhook token), so one request is
bounded before it is parsed or stored. Over-limit requests get **413**, are counted in
`plex_webhook_rejected_requests_total{reason}` and persist nothing.

| Bound | Value | `reason` |
|---|---|---|
| Body size (`Content-Length`, and bytes actually read) | `WEBHOOK_MAX_BODY_BYTES`, default 2 MiB | `body_too_large` |
| Form fields | 10 | `too_many_fields` |
| Files (thumbnail) | 2 | `too_many_files` |
| Size of one non-file field | 512 KiB | `field_too_large` |

A malformed `Content-Length` gets 400. The stored `raw_payload` is capped at
`RAW_PAYLOAD_MAX_BYTES` (default 64 KiB of UTF-8). A longer payload is cut at the
cap; the parsed columns and the dispatched event are unaffected. Truncated rows
have `raw_truncated = 1`, and their `raw_payload` is the cut JSON text, which no
longer parses. Existing databases gain the `raw_truncated` column (default 0) and
the `attachments` column (NULL) on the next service start.

Stored events are pruned with the owner-run offline retention command in
[`docs/audit.md`](docs/audit.md#retention-maintenance-owner-only).

## Phase 2 — structured storage + metrics

Each `events` row also holds parsed columns (player, account, media type,
title and rating key) and the events are exposed as Prometheus metrics (`plex_webhook_events_total`,
`plex_webhook_last_event_timestamp_seconds`), scraped by the existing
`observability-stack` Prometheus and shown on the "Plex Webhook" Grafana
dashboard in the "Basement PC" folder.

`plex_webhook_events_total` labels are bounded because webhook payloads are
unauthenticated:

- `event`: one of the event names Plex documents for webhooks (`media.play`,
  `media.pause`, `media.resume`, `media.stop`, `media.scrobble`, `media.rate`,
  `library.on.deck`, `library.new`, `admin.database.backup`,
  `admin.database.corrupted`, `device.new`, `playback.started`), else `other`;
  `unknown` when the payload has none.
- `player`: the room the event resolves to, matched the way dispatch matches
  it (`Player.uuid` first, then `Player.title`, case-insensitive), exported as
  that room's configured `plex_clients` `title` (as configured), or as the room
  key (for example `living_room`) when that entry has `title: null`. So a player
  renamed in Plex still counts under its room while its uuid matches. Anything
  else is `other`, or `unknown` when the payload sends no player title. A rename
  in `rooms.yaml` takes effect for new events on reload and for history on the
  next restart.
- `account`: `known` when Plex sent an account title, else `other`. Account names
  are not exported.

On startup the counters are re-seeded from SQLite with the same mapping, so the
series count stays bounded however many distinct values are stored.

On first open, existing databases automatically gain two indexes for counter
seeding and client discovery (and drop the seeding indexes earlier releases used:
an expression index, and a title-only index without `player_uuid`, so upgrading
rebuilds the seeding index once). Index creation adds startup work once;
subsequent opens reuse them, and all existing event history is retained. These
queries still scale with history, but the counter re-seed groups by event,
player title, player uuid and account, reads only the covering index and holds
one entry per label set. On a synthetic 100,000-event Windows fixture, the
indexes added 8,069,120 bytes (5.65%) and first open took about 294 ms. Maintaining them
also adds write work to each insert, within disk/cache variance on that fixture.

Reproduce read medians (one warmup, seven trials), query plans, database sizes,
first/second-open costs and 300 per-event commit samples with:

```bash
python -m scripts.benchmark_sqlite_indexes
```

The benchmark imports only `app.db`, creates synthetic 10k/100k histories with
1,024-byte raw payloads in system temp, and cleans up afterwards. It accepts no
existing database path and never starts the app. Results vary by environment;
CI checks correctness and query plans without timing thresholds.

### Storage: WAL and schema migrations

One SQLite file (`DB_PATH`, `./data/plex_events.db` on the host) holds the
events, the light restore records and the [audit trail](docs/audit.md).
`app/storage.py` owns it.

- **Migrations.** Startup applies numbered migrations and records the last one
  in `PRAGMA user_version`. A database from an earlier release (version 0)
  upgrades as it did before: missing tables and indexes are created, the
  replaced seeding indexes are dropped, and `events.raw_truncated`,
  `events.attachments` and `audit_events.detail` are added if missing. Step 5
  adds the `light_restore_details` and `room_players` tables; pending restore
  records are kept and work as before. Step 6 adds the `light_restore_life` table for
  them, and steps 7 and 8 what its rule needs to know about their light. Rows are kept. Webhook, audit and restore-record writes run no DDL.
- **WAL.** Startup puts the file in WAL mode, so a reader (the audit CLI, a
  backup, `list` paused in a pager) never blocks a webhook or audit write. If
  the file cannot switch (another process holds it open, or it sits on a
  network filesystem, where WAL does not work), the service logs
  `reason=wal_unavailable`, keeps running in the old rollback-journal mode and
  tries again on the next start. Keep `data/` on a local disk. In that mode a
  reader still blocks writes, migrations included; see the next point.
- **First upgrade: close readers first.** Stop the audit CLI and any other tool
  that has `plex_events.db` open before the first start of this release, so the
  file can switch to WAL and record its version. If a reader still holds the
  file, startup waits out two 5-second lock timeouts and logs
  `reason=wal_unavailable`. If the file is not in WAL mode and still needs a table
  or column, startup then fails with `database is locked`: close the reader and
  start again. If only its version is unrecorded, the service logs
  `reason=migration_deferred version=N`, runs, and records the version on the next
  start with the reader gone. A file already in WAL mode upgrades with readers open.
- **Sidecar files.** WAL keeps `plex_events.db-wal` and `plex_events.db-shm`
  beside the database. Recent commits live in the `-wal` file, so never back up
  or move `plex_events.db` alone; use the backup in
  [`docs/audit.md`](docs/audit.md#consistent-backup-and-restore). What a shell
  user needs to read the database is under
  [Access the reader needs](docs/audit.md#access-the-reader-needs-wal).
- **Durability.** In WAL mode connections use `synchronous=NORMAL`: a power cut
  can lose the last few commits, but the file stays consistent, and a process
  crash loses nothing. SQLite guarantees that only under WAL, so while the file
  is still in rollback-journal mode (see `reason=wal_unavailable` above) every
  connection keeps `synchronous=FULL`, as earlier releases did.
- **Other readers.** Any SQLite 3.7 or later reads a WAL database if it can reach
  both sidecars; a read-only reader needs SQLite 3.22 or later. A tool that opens
  `plex_events.db` (see the media-tracker-sync note in `docs/audit.md`) needs
  that access too.
- **Rollback.** An earlier release runs on the WAL file unchanged, pending restore
  records included (it ignores the tables of steps 5 and 6; do not do this during a
  [dry run](#dry-run-a-rehearsal-that-changes-nothing)). To convert the
  file back to rollback-journal mode, stop the service and run, as uid 10001,
  `python -c "import sqlite3; print(sqlite3.connect('/path/to/plex-webhook/data/plex_events.db').execute('PRAGMA journal_mode=DELETE').fetchone()[0])"`
  (it prints `delete`). This release switches the file back to WAL on its next
  start.

## Phase 3 — room-based light dispatcher

Copy `config/rooms.yaml.example` to `config/rooms.yaml` (gitignored — it
will hold real Plex client UUIDs). That file maps each room to the Plex
clients that live there and the lights that should react:

```yaml
rooms:
  living_room:
    name: "Living Room"
    plex_clients:
      - title: "Living Room Apple TV"   # match by title, or...
        uuid: null                       # ...uuid, once known (more stable)
    lights:
      - brand: govee
        id: "device-id-once-known"
        name: "Couch Lamp"
    dim_brightness_percent: 20          # optional, integer 1-100, default 20
    restore_brightness_percent: 100     # optional, integer 1-100, default 100 (fallback only)
    dim_color_temp_kelvin: 2200         # optional, integer 1000-6500, omit to leave colours alone
    dim_media_types: [movie, episode]   # optional, omit (or null) to dim for every media type
    pause_brightness_percent: 50        # optional, integer 1-100, not below the dim level; omit for a full restore on pause
    pause_limit_minutes: 10             # optional, integer 1-1440, default 10; only with a pause level
    dim_only_after_sunset: true         # optional, true or false (the default); needs a Home Assistant hub
```

The last three are explained under
[A gentler level on pause, and dimming only after sunset](#a-gentler-level-on-pause-and-dimming-only-after-sunset).

**Dimming only for some media.** `dim_media_types` lists the Plex `Metadata.type`
values that dim the room, matched trimmed and case-insensitive (Plex sends
`movie`, `episode`, `track`, `photo` and `clip` among others; any string is
accepted). A `media.play`/`media.resume` of another type, or with no
`Metadata.type`, never dims the room: it does not mark the player active, set an
expiry or trigger dim automations, though it is still stored, counted in
`plex_webhook_events_total` and audited as `webhook.receipt` `received/accepted`.
With no playback in the room it dispatches nothing. From the player that dimmed the
room it ends that playback as a stop would, restore automations included, and
`media.pause` and `media.stop` are never filtered, so switching from a film to music
on the same player restores the room and leaves it restored, whether or not Plex
sends a stop between the two. An empty list is rejected on validate/reload.

**One room per Plex player, and lights are not shared.** A room's `plex_clients`
must hold exactly one entry, and a light `id` may appear in only one room. Several
players in the same physical space need several rooms, each with its own lights;
rooms are independent unless an explicit automation is configured. A config that breaks these rules is rejected on
validate/reload, the previous mapping is kept, and the error names the field path.

Workflow to fill it in: play something on the target device, hit
`GET /clients` (admin token) to read off its real `title`/`uuid`, add it under the right
room in the local `config/rooms.yaml`, then validate and reload:

```sh
curl -X POST -H "Authorization: Bearer $ADMIN_API_TOKEN" http://127.0.0.1:9800/rooms/validate
# Only after validation returns 200 with status "valid":
curl -X POST -H "Authorization: Bearer $ADMIN_API_TOKEN" http://127.0.0.1:9800/rooms/reload
```

Fix any reported errors and validate again before reloading. Do not
commit that file.

Then check that each light answers, and over which path, without playing anything:

```sh
curl -H "Authorization: Bearer $ADMIN_API_TOKEN" http://127.0.0.1:9800/rooms/living_room/lights
```

### Checking a room's lights

`GET /rooms/{room}/lights` (admin token) reads every light configured for the room,
in config order, and returns:

```json
{"room": "living_room", "lights": [
  {"id": "device-id", "brand": "govee", "name": "Couch Lamp",
   "read": {"ok": true, "on": true, "brightness_percent": 60, "transport": "lan"},
   "restore_record": false}
]}
```

`transport` is the step that answered: `lan` or `cloud` for Govee, `local` or `cloud`
for Tuya, and `none` when the read failed (`ok: false`, `on` and `brightness_percent`
null). `brightness_percent` is null for a Tuya light that is off. `restore_record`
says whether a dim left a pending restore for the light. The check never changes a
light, a restore record or player state, and the response carries only configured
identifiers and fixed values, never addresses, keys, device replies or errors.

The reads run on the light-action worker behind any queued dim or restore, because
Govee LAN reads and discovery share UDP port 4002. Each light can take up to
`LIGHT_READ_TIMEOUT_S` (default 2 s) per transport. Responses: 404 `{"detail":"Unknown
room"}` for a room key not in the loaded config, 504 `{"detail":"Light check timed
out"}` when the reads take longer than 30 s, and 503 when the action queue is full
(`queue_overflow`, the check never pushes out a queued light action) or a newer
check of the same room replaced it. Each call is audited as `lights.check` with the
`owner-admin` actor and the room key as target (`completed/read`,
`rejected/unknown_room`, `failed/timed_out`, `failed/queue_overflow`, or `denied`
like the other admin routes); per-light values are not audited.

Dispatch logic (`app/dispatcher.py`): the room's player starting triggers a `dim`
action for the room's lights; pause/stop triggers `restore` (a pause does not in a room with
a pause level, see the next section).

### A gentler level on pause, and dimming only after sunset

Two optional settings per room. Without them nothing changes.

**`pause_brightness_percent`**: on a pause, the lights that the film dimmed rise to this
level, so that people can find the kitchen, and a resume dims them again.

- A light never gets brighter than it was before the film. One that was off stays off. A
  dimmed colour temperature stays warm until the full restore.
- A stop ends in the normal full restore. So does a pause longer than `pause_limit_minutes`
  (default 10). The limit counts from the pause, also when the service restarts meanwhile. A
  resume after it dims the room as a new film does. If the pause can only be read some time
  after a restart, a stop or play that came in before that counts, and not the old pause.
- The room's `restore` automations fire at that full restore or at the stop, never at the
  pause level. The rooms that its `dim` automations dimmed stay dimmed until then too, and
  other rooms' automations skip a paused room as they skip a playing one.
- A light that a person changes, in the film or in the pause, is left alone until the film
  ends: a resume does not dim it and the stop does not restore it. One that may just be slow
  to report is looked at again after 30 seconds or more, and then gets the level it missed.
  A look that fails, for example on a database error, is made again, with the same waits as a
  restore that fails.
- A light whose level could not be read before the dim or at the pause stays dimmed in the
  pause, since nobody knows how bright it may get, or whether a person changed it.
- What it cannot tell: a light that a person sets back to the level it had before the last
  pause or resume, within a minute of it, looks as if it had missed the command.

**`dim_only_after_sunset: true`**: at each play and resume the service asks the Home
Assistant hub (`HASS_URL` and `HASS_TOKEN`) for the state of its `sun.sun` entity.

- *Sun up* (`above_horizon`): the room does not dim, its automations do not fire, and the
  later pause or stop changes nothing. An automation of another room does not dim it either.
  The exception is what an earlier film dimmed and what is not restored yet: a film resumed in
  daylight ends in the full restore, with the `restore` automations. The same goes for a
  restore that failed, also for one room only, or that a new play replaced while it waited in
  the queue: the daylight play does it, or the background check, or else its pause or stop.
- *Sun down* (`below_horizon`): the room dims as always.
- *No hub, no such entity, any other state, an error, or no answer within
  `LIGHT_READ_TIMEOUT_S`*: the room dims as always.
- Nothing happens at sunset itself: a film that began in daylight dims the room at its next
  resume.

In the audit trail, going to the pause level is a `dim` request with that level. A play in
daylight is summarized as `skipped/all_skipped`, and the log says `reason=sun_up`. A full
restore at the limit logs `reason=pause_limit` and is audited on behalf of `playback-expiry`.

### Dry run: a rehearsal that changes nothing

Set `LIGHT_DRY_RUN=true` in `.env` and recreate the container (`docker compose up
-d`). The service then handles real playback and reads the real lights, but sends
them no command. It logs what each one would have been:

```
reason=dry_run action=dim brand=hass id=light.example turn_on=True brightness=70->20 color_temp_kelvin=4000->2200 (nothing sent)
```

- A light that would be left alone (off, or changed by hand) gets no such line; its
  `light.decision` audit row says why. Every command held back is a `light.result`
  row `skipped/dry_run`.
- The restore is rehearsed as if the dim had happened. If someone really changes the
  light meanwhile, its real state counts.
- Restore records go to `dry_run_records.db` beside the database, emptied at each start.
  A light that really was dimmed when the dry run began keeps its record, and is restored
  by the room's first pause or stop after the dry run ends.
- Startup logs `reason=light_dry_run`. `false`, `0`, empty or unset means live. Any other
  value stops startup (`code=unrecognised_value variable=LIGHT_DRY_RUN`), so a typo
  never controls lights during a rehearsal.

To go live, unset it and recreate the container.

**Do not roll back to an earlier release during a rehearsal.** A release from before
`LIGHT_DRY_RUN` ignores the setting and controls the lights for real. To keep them
untouched, stop the service, or empty `HASS_URL` and `HASS_TOKEN` (and the Govee and
Tuya keys and `config/devices.secrets.yaml`) first.

### Reloading while a room is dimmed

A `POST /rooms/reload`, or a restart with a changed `rooms.yaml`, always leaves a
dimmed light a way back:

- **Room renamed** (its player now belongs to another room key): the playback, the
  restore records and any automation ownership move to the new key. The next
  pause/stop restores the lights.
- **Light taken out of its room**: the room's restore still puts it back, using its
  configuration from when it was dimmed.
- **Light moved to another room**: its original level moves with it. Whichever of the
  two rooms dimmed it last restores it.
- **Room removed** (its player belongs to no room now): it is restored when its play
  expires (see below), or right away if nothing is playing there, as after a restart.
  A light that now belongs to a room that is playing waits for that room's restore.

An invalid `rooms.yaml` at startup changes none of this until a valid reload.

### Stale playback expiry

A play with no matching pause/stop (a dropped webhook, a player that lost power)
cannot keep a room dimmed forever. Each play/resume sets an expiry for that player:
five minutes past the remaining runtime when the payload carries
`Metadata.duration` (less `Metadata.viewOffset`, capped at 24 hours), otherwise the
idle period below. A background check every 30 seconds drops expired players; when
a room's last player expires, the normal restore runs (restore automations
included), audited on behalf of `playback-expiry`, and
`plex_dispatcher_expired_players_total{room}` is incremented. A real pause/stop
still restores immediately.

```yaml
playback_idle_minutes: 360   # optional top-level, integer 1-10080, default 360 (6 hours)
```

Player state lives in memory only. After a restart, every room that still has a
pending restore and no play expires one idle period after its last dim, but at least 4
hours after it, since the length of the film is not known any more. More restarts do not
start that time again, so it is restored even if no pause/stop ever comes. Restore
records that cannot be read at startup are read again every 30 seconds. A room that an automation dimmed is restored with
the room that triggered it.

### Optional Plex server allow-list

```yaml
allowed_server_uuids:        # optional top-level; omit (or null) to accept every server
  - "your-plex-server-machine-identifier"
```

When set, only events whose `Server.uuid` is on the list are dispatched. Events
from any other server, or with no `Server.uuid`, are still stored (an `events`
row), counted in `plex_webhook_events_total` and
`plex_webhook_unlisted_server_events_total`, and audited as
`webhook.receipt` `received/server_not_allowed`, but never change any light. An
empty list is rejected on validate/reload so a typo cannot silently ignore every
event. Find your server's UUID in any captured event (`Server.uuid` in
an `events` row's `raw_payload`), or as `machineIdentifier` at `http://<plex>:32400/identity`.

### Optional cross-room automations

Add a top-level `automations` list to `rooms.yaml` to make one room's playback
affect another room. Omit it (or use `[]`) to keep every room independent:

```yaml
automations:
  - trigger: {room: living_room, event: dim}
    target_room: bedroom
    action: 40
  - trigger: {room: living_room, event: restore}
    target_room: bedroom
    action: restore
```

`trigger.room` and `target_room` are exact keys under `rooms`. `trigger.event`
is `dim` (play/resume) or `restore` (pause/stop), fired only on a room lifecycle
transition; repeated play or stop events do not retrigger it. `action` is either
a whole brightness percent **1–100** or the string `restore`. A brightness action
uses the same dim behavior as playback: it leaves off lights off and records
each light's prior brightness. `restore` restores existing records; it does
nothing to lights without a record. Automation actions do not emit new triggers.

The target room's own playback always wins. Automations skip a target with an
active player, including playback that starts while an automation is queued.
Starting playback in an automated target takes over its restore records, keeps
the original brightness, and uses that room's own dim level. Its eventual
pause/stop restores those records.

Between automations targeting a room, the latest applied trigger wins (entries
for the same trigger run in list order). It retains the brightness from before
the first dim and updates the expected dim level for the manual-change check.
Only the latest source owns the pending automatic restore: restoring an older
source cannot undo a newer automation. A source's restore first puts back its
owned targets, then runs its explicit `restore` entries. On a `restore` trigger, an
explicit `restore` entry acts only on a target the source owns or nobody owns; it
skips a target owned by another source (audited as `skipped/owned_by_newer_source`),
leaving that source's automation for its own restore. An explicit `restore` entry on
a `dim` trigger still applies, as the latest trigger. Thus a brightness
action on a restore trigger remains until the source's next restore or a newer
action on the target. A manual brightness change or switching a light off blocks
restoration, using the same five-point tolerance described below (a light that was
switched off gets its level back when it comes on again).

Restore records and the latest source ownership are persisted in SQLite, so the
source's next pause/stop also cleans up after a restart. Removing an automation
and reloading still permits that cleanup. Queued actions retain their configuration snapshot.

Validation rejects unknown rooms (`unknown_room`), self-targets (`self_target`),
unsupported events (`expected_lifecycle_event`), invalid actions
(`expected_automation_action`), and cycles of any length across dim and restore
rules (`automation_cycle`). Rooms still have one player each and never share
lights. Validate/reload uses the same admin endpoints above and preserves the
previous configuration on failure. The tests cover this feature with fake
lights; checking real devices is an owner step after deployment.

**Brightness.** All comparisons are in percent (Tuya's 10-1000 scale is converted;
Govee is already percent).

- *On dim*, each light is read first (on/off and brightness, 2 s per light, override
  with `LIGHT_READ_TIMEOUT_S`). An **on** light has its brightness stored as its restore
  value and is dimmed to the room's `dim_brightness_percent`. An **off** light is
  recorded as `was_off` and left off; a light is never turned on to dim it. If the read
  fails the light might be off, so it gets the brightness command alone (no `turn`/switch
  command, so it is not deliberately switched on) and the room's
  `restore_brightness_percent` is its restore value. Whether a brightness-only command
  wakes an off bulb is unverified on hardware (#3, #4). Home Assistant has no such command,
  so an unread `hass` light is not dimmed at all. A light already at the dim level goes
  back to that level.
- *On a re-dim* before the light is known to be back (an automation dimmed the room
  first, the service restarted, or a restore has not arrived yet), each light is read
  again and keeps its original value, unless a person has changed it since: then what it
  shows now is its new original. One that was
  **switched off by hand** in the meantime stays off (`dim_skipped_off/turned_off`). It
  keeps its record.
- *On restore*, each recorded light is read again. If its brightness differs from the dim
  level by **more than 5 points**, it was changed by hand and is left alone; within 5
  points (inclusive) it is set to its stored value. If it is off, it stays off. If that
  read fails, the light may have been switched off since, so it gets the brightness
  command alone (`restore_without_read`), once; an unread `hass` light gets nothing yet.
  Only a light that was just read as **on** is ever sent a `turn` command.
- *Colour temperature.* With `dim_color_temp_kelvin`, a dim also warms each light that
  currently shows a colour temperature (only `hass` lights report one), no further than
  the light can go, and the restore puts the original back. A light showing a colour, or
  already as warm, is dimmed by brightness alone. If the colour was changed by hand while
  dimmed (more than 150 K from what the dim set), the restore leaves it and puts back only
  the brightness. If the brightness was changed by hand, that stays and only the colour
  goes back (`restored/brightness_changed`).
- *When a restore is done.* A light has one record, in SQLite, from its dim until
  **a reading shows it is back, or shows that a person changed it**, and not before. What a
  command returned never ends a record, and neither does a failed read. Until then the
  30-second background check looks again, and so does the room's next pause/stop:
  - Only a reading at least **30 seconds after the last command** ends a record, since a hub
    may report a command as done although the light missed it.
  - A light still at the dim level (a failed or lost command) is sent its restore again.
    A light that cannot be read is only read again (and gets the brightness command alone
    again if the last one is known to have failed). While that keeps failing, the waits
    double from 30 seconds up to 15 minutes. A pause/stop does not wait.
  - A light that is **off** is left off and looked at every 30 seconds. When it comes on
    at the dim level, it gets its original level back. One that was seen back right after
    its restore and is off at the next look was switched off by a person: its record ends.
  - For 30 seconds after a command, a light or its hub may still report an older state.
    Such a reading ends nothing and is not taken for a change by hand. A level that is
    neither the old nor the new one is looked at once more after those 30 seconds.
  - A room that is playing again waits for its own next restore, with its original levels.
  - *Old records.* When a record is **24 hours past its dim, or 12 hours past the first
    time its light was seen off**, a light that is still as the dim left it is sent one last
    restore, any other is left alone, and the record ends. No stop, play or restart starts
    either clock again. If the light is not back by then, the log says
    `reason=restore_gave_up` with the room and the light's id. A light that cannot be read
    at that moment gets up to about 15 more minutes, for a hub that starts after the service.
  - A restore that a database error or a full queue stopped is run again, for 24 hours.

  What it cannot tell: a hub that goes on reporting "on" for a light that was switched off
  by hand can have it switched on again; a level that a person sets within seconds of a
  pause/stop can pass for a late report, if the hub lags, and be overwritten by the restore;
  and a light that a person dims to about the dim level (within 5 points) in the 30 to 60
  seconds after a pause/stop looks as if it had missed its restore, also with a prompt hub,
  and is raised again.

  The rule is in `app/restore_life.py`.
- *Groups.* **List single lamps, not groups.** A Home Assistant group reads as on when one
  member is on, and a command to it switches on every member. A light entity that says it is
  a group (it lists member entities, or is a Hue or deCONZ group) is refused: never dimmed or
  recorded, `skipped/group_unsupported` in the audit trail and `reason=group_unsupported`
  in the log. A group that does not say so in its state cannot be recognized.
- Reads: Govee LAN `devStatus`, then the Govee cloud state API (needs `GOVEE_API_KEY` and
  the light's `model`); Tuya local `status()`, then the Tuya cloud status API.
- Tuya data points are **unverified on real hardware ([#4](https://github.com/dflippojr/plex-webhook/issues/4))**: the switch
  and brightness data points default to 1 and 3 and can be overridden per light with
  `switch_dp` / `brightness_dp`. The cloud API uses the fixed codes `switch_1` and
  `bright_value_v2`.
- Every decision is an audit record (`light.decision`) and is counted in
  `plex_dispatcher_light_decisions_total{room,decision}`.

Light actions run on a single background worker thread, in arrival order, so a slow
or unreachable light never blocks `/health`, `/metrics` or the next webhook; a failed
action is logged and does not stop later ones. A burst of play and stop events cannot
build a backlog: when a newer action for a room is queued before the older one starts,
the older one is dropped and only the latest state is applied (its brightness is the one
resolved when it was queued). A room's queued automations coalesce the same way. Different
rooms never coalesce. The queue holds at most `DISPATCH_QUEUE_LIMIT` actions (default 32);
on overflow the oldest queued action is dropped, logged once as
`reason=dispatch_queue_overflow` and counted. Every dropped action is counted in
`plex_dispatcher_actions_dropped_total{room,reason}` (`superseded` or `queue_overflow`). Tests: `pip install --require-hashes --only-binary :all: -r requirements-dev.lock && pytest`.

Light control (`app/lights.py`) now has real per-brand controllers:

- **`GoveeController`**: hybrid control — tries LAN control (UDP) first,
  falls back to the Govee Cloud API if LAN discovery/control fails or
  isn't supported on that device.
- **`TuyaController`** (covers Gosund-based lights): hybrid control via
  the `tinytuya` package — local control (device id + local key + IP)
  first, Tuya Cloud API fallback.
- **`HassController`** (brand `hass`): a light behind a Home Assistant hub,
  read with `GET /api/states/<entity_id>` and set with the `light/turn_on`
  service, using `HASS_URL` and a long-lived `HASS_TOKEN` from the
  environment. The light's `id` is its entity id (`light.<name>`).

All controllers catch every failure internally (missing credentials,
unreachable device, network error) and log a warning rather than raising,
so the dispatcher keeps working with zero devices configured. No real
credentials exist in this repo — see **[SETUP.md](SETUP.md)** for how to
gather your own Govee API key, enable Govee LAN Control per device, and
set up a Tuya IoT Platform project + run `tinytuya wizard` to get local
keys for your devices.

Dispatcher activity is also exported as Prometheus metrics
(`plex_dispatcher_room_active_sessions`, `plex_dispatcher_actions_total`,
`plex_dispatcher_light_decisions_total`, `plex_dispatcher_actions_dropped_total`,
`plex_dispatcher_light_results_total`) and shown on the same Grafana dashboard.
`plex_dispatcher_room_active_sessions` has a series only for configured rooms: a
`POST /rooms/reload` that removes or renames a room drops its series (counters keep theirs).
`plex_dispatcher_actions_total` counts dispatcher calls that completed; it is **not** a
verified per-device success counter (a call where every light was skipped or failed still
counts). Per-light results are in the [audit trail](docs/audit.md#light-actions) and are
counted in `plex_dispatcher_light_results_total{room,brand,transport,outcome}`, once per
`light.result` the trail records, even when the audit write fails:

- `brand`: `govee`, `tuya`, `hass` or `other` (any other configured brand).
- `transport`: `lan`, `local`, `cloud`, `hub` (Home Assistant) or `none`. A light the dispatcher chose not to touch
  (`no_record`, `light_off`, `manual_change`, `already_back`, `restore_pending`, `group_unsupported`) counts as `transport="none", outcome="skipped"`.
- `outcome`: `command_sent`, `request_accepted_by_transport`, `unconfirmed`, `failed` or
  `skipped`. Outcomes are transport evidence, **never observed bulb state**:
  `command_sent` means Govee LAN UDP datagrams were sent with no acknowledgement, and
  `request_accepted_by_transport` means cloud HTTP completed, the local/cloud Tuya reply
  held no error, or the Home Assistant hub answered 2xx to the `light/turn_on` call.

An action whose backend reported nothing counts no per-light results. Govee lights that
fall back to the cloud show up as `transport="cloud"` where `lan` was expected.

Application-owned failure logs in `app/lights.py` and `app/dispatcher.py`
use fixed `reason` and `operation` fields:

- `secrets_load_failed`: secret-file read or YAML parsing failed; continue
  with no local credentials. `secrets_missing` is informational and expected.
- `discovery_failed`: Govee LAN discovery failed; try cloud fallback.
- `local_control_failed`: Govee LAN or Tuya local control failed; try cloud.
- `cloud_control_failed`: the selected brand's cloud request failed.
- `unexpected_controller_error`: a public controller caught an unexpected failure.
- `dispatcher_action_failed`: a queued action failed; later actions continue.
- `dispatch_queue_overflow`: the action queue was full; the oldest queued action was dropped.
- `control_unavailable`: both transports were unavailable or failed.
- `controller_unavailable`: no controller supports the configured brand.

Failure diagnostics include fixed brand/transport context, selected fallback,
and configured device IDs where applicable. Actions are limited to `dim`,
`restore`, or `unknown`; unknown brands are reported as `unknown`. Free-text
light names, arbitrary action/brand inputs, configured secret paths, device IPs,
credentials, exception messages, raw responses, YAML source, and tracebacks
are omitted. Harmless success logs retain their existing context. Investigate
configuration and connectivity using the reason/stage and target ID.

This sanitizes these application logging boundaries only. Third-party libraries
may emit their own logs; their internals and logging configuration are unchanged.
The existing JSONL and SQLite event history still stores full webhook payloads
as described above. The separate [owner audit trail](docs/audit.md) records safe
webhook receipts and configuration observations in SQLite, with an offline
review/export CLI, explicit 90-day retention and backup/restore instructions.
Audit failures warn and increment a counter while webhooks/reloads continue.

## Tests

An offline pytest suite covers the webhook receiver, the room dispatcher, the
SQLite event store and the Govee and Tuya controllers. Devices, `requests` and
`tinytuya` are replaced by fakes, and any non-loopback network access fails
the test. No `/data`, `/config` or `.env` is needed: each test builds its own
service with `create_app(settings)` (or a `Service`) whose `Settings` point at
its temporary directory. Importing `app.main` opens no file: `create_app()` reads
`DB_PATH` and `ROOMS_CONFIG_PATH` from the environment, and the service opens them
when it starts (unset, they default to `/data/plex_events.db` and
`/config/rooms.yaml`, as in the container).
With `LIGHT_BACKEND=fake`, `create_app()` also reads the devices secrets file, so
that it can refuse to start next to real devices.

```bash
pip install --require-hashes --only-binary :all: -r requirements-dev.lock   # Python 3.12
pytest --cov=app --cov-report=xml
```

Coverage of `app/` below the floor (`fail_under` in `.coveragerc`) fails the
run. `.github/workflows/ci.yml` runs the suite with that floor on
GitHub-hosted runners and ends in one `gate` job, which fails unless every
other CI job passed; require `gate` on `master`. Agent rules live in
[`AGENTS.md`](AGENTS.md). The development lock is
constrained by `requirements.lock`, so tests use the production dependency
versions. After changing either requirements input or the base-image digest,
run `./scripts/lock_requirements.sh` to regenerate both hash locks.

### Offline verify stages

[`docs/ui-testing.md`](docs/ui-testing.md) is the offline verify contract. It
starts the real service on a temporary data directory with `LIGHT_BACKEND=fake`,
an opt-in fake light backend that sends nothing and records each command. It then
posts synthetic Plex payloads and checks the stored events and the recorded light
commands. It needs no network, no Docker and no device. Leave `LIGHT_BACKEND` unset
in production. The service refuses to start with `fake` while any device key or
device secret is loaded.

## Code analysis

SonarCloud is the main analysis path. `.github/workflows/sonar.yml` scans
every pull request and every push to `master` on GitHub-hosted runners
(project `dflippojr_plex-webhook`). The quality gate is informational for
now, so the check fails only if the scan itself errors. Pull requests from
forks skip the scan. When `SONAR_TOKEN` is absent, CI emits a notice and a
job summary explaining that no analysis ran; a green workflow in that case
does not establish a passing SonarCloud quality gate. The offline pytest suite
runs first (see [Tests](#tests)) and its `coverage.xml` is passed to the scan.

Store an authorized analysis token as `SONAR_TOKEN` in both repository secret
stores under **Settings → Secrets and variables**: **Actions** for ordinary
PRs and pushes, and **Dependabot** for Dependabot-triggered PRs. GitHub selects
the appropriate store for the triggering actor; Actions secrets are unavailable
to Dependabot runs. Never put token values in configuration or logs.

`.github/dependabot.yml` schedules weekly updates at the repository root for
pip (`requirements.txt`, `requirements-dev.txt` and the compiled requirements),
Docker (`Dockerfile` and `docker-compose.yml`) and GitHub Actions (workflow
action references). Review Python updates against `requirements.lock`, which
the production image installs; regenerate it with `./scripts/lock_requirements.sh`
if an update changes direct pins without refreshing both lockfiles.

After merging the configuration, verify a default-branch scan and a real
Dependabot PR scan in Actions, then confirm the matching commit/PR analysis
in [SonarCloud](https://sonarcloud.io/project/overview?id=dflippojr_plex-webhook).
Adding a secret alone does not publish analysis; rerun the affected workflow.
CI configuration changes need no live-stack commands or container restart.

## Container constraints

The base image is digest-pinned and installs only hash-verified wheels; no C
compiler is needed. The build context includes only the Dockerfile, production
lock and application source. Local configuration, device keys, event data and
Git metadata are excluded. `devices.json` from the Tuya wizard is also gitignored.

Compose runs as UID 10001 with all capabilities dropped and
`no-new-privileges`. Its root filesystem is read-only; `/data` remains writable
through the existing bind mount, `/config` remains read-only, and `/tmp` is a
64 MiB tmpfs with mode 1777, noexec and nosuid. The service is capped at 512 MiB
memory and one CPU. A Python standard-library healthcheck calls the existing
`/health` endpoint every 30 seconds (3-second request timeout, 5-second check
timeout, 20-second startup grace, three failures before unhealthy). Docker
reports health status; the restart policy does not restart an unhealthy process.

The owner applies this change on the production host after merging, from the
repository checkout (replace `/path/to/plex-webhook` with that path):

```sh
cd /path/to/plex-webhook
git switch master
git pull --ff-only
docker compose config --quiet
docker compose build plex-webhook
docker compose up -d --no-deps plex-webhook
docker compose ps plex-webhook
docker inspect --format '{{.State.Health.Status}}' plex-webhook
curl --fail http://127.0.0.1:9800/health
```

Allow up to one minute for health to become healthy. Keep the existing `.env`,
`data/` and `config/`; the bind-mounted data directory must remain writable by
UID 10001. These apply commands recreate the service and are owner-run only.
