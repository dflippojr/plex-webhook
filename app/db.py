import json
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app import storage
from app.audit import WRITE_LOCK, utc_now
from app.restore_life import Life

# The events and restore-record tables as one script; app.storage owns the DDL and its migrations.
SCHEMA = storage.EVENTS_SCHEMA


# Payload values insert_event stores, as (group, field names), in the order of their
# events columns below. main's payload validation guards every value listed here.
STORED_FIELDS = (
    ("Account", ("title",)),
    ("Player", ("title", "uuid")),
    ("Metadata", ("type", "title", "grandparentTitle", "ratingKey")),
)


def stored_values(payload):
    """The STORED_FIELDS values of a payload, in table order; missing groups and fields are None."""
    for group, names in STORED_FIELDS:
        fields = (payload or {}).get(group) or {}
        for name in names:
            yield fields.get(name)


def insert_event(conn, received_at, event, payload, raw_payload_json, raw_truncated=False, attachments=None):
    """Store one event. attachments is the list of file-part metadata, saved as JSON text ("[]" for none)."""
    # ASCII-escaped JSON, so an unpaired surrogate in an unauthenticated filename cannot fail the insert.
    attachments_json = None if attachments is None else json.dumps(attachments)
    with WRITE_LOCK:
        cursor = conn.execute(
            """
            INSERT INTO events (
                received_at, event, account_title, player_title, player_uuid,
                media_type, title, grandparent_title, rating_key, raw_payload, raw_truncated, attachments
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (received_at, event, *stored_values(payload), raw_payload_json, 1 if raw_truncated else 0,
             attachments_json),
        )
        conn.commit()
        return cursor.lastrowid


def last_received_at(conn):
    row = conn.execute("SELECT MAX(received_at) FROM events").fetchone()
    return row[0] if row else None


def labeled_event_counts(conn, label):
    """Event totals keyed by label(event, player_title, player_uuid, account), with missing values as 'unknown'.

    Rows stream from the covering index and are folded as they arrive, so memory
    is bounded by the label space, not by the number of distinct stored values.
    """
    totals = {}
    rows = conn.execute(
        "SELECT event, player_title, player_uuid, account_title, COUNT(*) FROM events GROUP BY 1, 2, 3, 4"
    )
    for *values, count in rows:
        key = label(*("unknown" if value in (None, "") else value for value in values))
        totals[key] = totals.get(key, 0) + count
    return totals


def event_counts(conn):
    """Event totals per (event, player, account), labeled the way /webhook reads the payload."""
    totals = labeled_event_counts(conn, lambda event, player, _uuid, account: (event, player, account))
    return [(*key, count) for key, count in totals.items()]


def list_known_clients(conn):
    rows = conn.execute(
        """
        SELECT player_title, player_uuid, COUNT(*) as event_count, MAX(received_at) as last_seen
        FROM events
        WHERE player_title IS NOT NULL
        GROUP BY player_title, player_uuid
        ORDER BY last_seen DESC
        """
    ).fetchall()
    return [
        {"title": row[0], "uuid": row[1], "event_count": row[2], "last_seen": row[3]}
        for row in rows
    ]


# --- light restore records ----------------------------------------------------
# One record per light between a dim and its restore: what the light was before we touched it,
# what we last saw of it, and what we set it to. A light is in one room, so it is looked up by
# its id; ``room`` only says whose playback restores it. Each call owns its connection so the
# light-action worker never shares the request connection. The tables exist already: service
# startup migrated the file (app.storage.open_database).

# What a controller needs to reach a light that a reload has since removed from the rooms file.
LIGHT_FIELDS = ("brand", "id", "name", "model", "switch_dp", "brightness_dp")
_RECORDS = ("light_restore_records r LEFT JOIN light_restore_details d "
            "ON d.room = r.room AND d.light_id = r.light_id AND d.recorded_at = r.recorded_at "
            "LEFT JOIN light_restore_life l ON l.light_id = r.light_id AND l.recorded_at = r.recorded_at")
# What a pause level adds to a record's life. It is kept inside the ``light`` text, so it needs no migration,
# and an earlier release ignores it.
_FILM = "film"
_RECORD_TABLES = ("light_restore_records", "light_restore_details", "light_restore_life")


class RestoreRecords:
    """Restore records and automation owners in the service's database file."""

    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        return storage.connect(self.path)

    def get_restore_record(self, room, light_id):
        """The light's record, or None. Another room's record counts too: a reload may have moved the light.

        ``was_off`` is True (off before the dim: nothing to undo), False (last seen on) or None (not
        known to be on: a restore must not switch it on). ``restore_kelvin`` and ``dim_kelvin`` are
        there only when a dim changed the colour temperature.
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT r.was_off, r.restore_percent, r.dim_percent, d.state_known, d.restore_kelvin, d.dim_kelvin "
                f"FROM {_RECORDS} WHERE r.light_id = ? ORDER BY r.room = ? DESC LIMIT 1", (light_id, room)).fetchone()
        if row is None:
            return None
        was_off, restore_percent, dim_percent, known, restore_kelvin, dim_kelvin = row
        record = {"was_off": None if known == 0 else bool(was_off), "restore_percent": restore_percent,
                  "dim_percent": dim_percent}
        if restore_kelvin is not None:
            record.update(restore_kelvin=restore_kelvin, dim_kelvin=dim_kelvin)
        return record

    def put_restore_record(self, room, light_id, was_off, restore_percent, dim_percent, *, light=None,
                           restore_kelvin=None, dim_kelvin=None, life=Life()):
        """Store the light's one record under ``room``, replacing any earlier one; ``was_off`` as above."""
        now = utc_now()
        config = {key: light[key] for key in LIGHT_FIELDS if key in light} if light else {"id": light_id}
        film = {key: value for key in ("paused", "left_alone", "guessed") if (value := getattr(life, key))}
        config = json.dumps({**config, _FILM: film} if film else config)
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            self._delete(conn, light_id)
            conn.execute("INSERT INTO light_restore_records VALUES (?, ?, ?, ?, ?, ?)",
                         (room, light_id, 1 if was_off else 0, restore_percent, dim_percent, now))
            conn.execute("INSERT INTO light_restore_details (room, light_id, recorded_at, state_known, "
                         "restore_kelvin, dim_kelvin, light) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (room, light_id, now, 0 if was_off is None else 1, restore_kelvin, dim_kelvin, config))
            conn.execute("INSERT INTO light_restore_life (light_id, recorded_at, restoring_since, restore_sent, "
                         "commanded_at, undelivered, before, dimmed_at, off_since, seen_back) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (light_id, now, life.restoring_since, int(life.restore_sent), life.commanded_at,
                          int(life.undelivered), json.dumps(life.before), life.dimmed_at, life.off_since,
                          int(life.seen_back)))

    def life(self, light_id):
        """Where the light's record is in its life (app.restore_life).

        One from an earlier release is dimmed, and as old as its row.
        """
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT l.restoring_since, l.restore_sent, l.commanded_at, l.undelivered, l.before, "
                               "l.dimmed_at, l.off_since, l.seen_back, r.recorded_at, r.was_off, d.light "
                               f"FROM {_RECORDS} WHERE r.light_id = ?", (light_id,)).fetchone()
        if row is None:
            return Life()
        *life, recorded_at, was_off, light = row
        since, sent, commanded_at, undelivered, before, dimmed_at, off_since, seen_back = life
        film = json.loads(light or "{}").get(_FILM, {})
        paused = film.get("paused")
        if dimmed_at is None:
            dimmed_at = datetime.fromisoformat(recorded_at).timestamp()
            off_since = dimmed_at if was_off else off_since
        return Life(since, bool(sent), commanded_at, bool(undelivered),
                    tuple(tuple(state) for state in json.loads(before or "[]")), dimmed_at, off_since, bool(seen_back),
                    tuple(paused) if paused else None, film.get("left_alone", False), film.get("guessed", False))

    def set_commanded(self, light_ids, at, undelivered=()):
        """The commands for these lights ended at ``at``; those in ``undelivered`` are known to have failed."""
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            conn.executemany("UPDATE light_restore_life SET commanded_at = ?, undelivered = ? WHERE light_id = ?",
                             [(at, int(light_id in undelivered), light_id) for light_id in light_ids])

    def delete_restore_record(self, room, light_id):
        """Forget the light, whichever room its record is under (see get_restore_record)."""
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            self._delete(conn, light_id)

    @staticmethod
    def _delete(conn, light_id):
        for table in _RECORD_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE light_id = ?", (light_id,))

    def dim_times(self):
        """room -> when the latest dim of a light recorded under it was sent, in wall-clock seconds."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT r.room, l.commanded_at, l.dimmed_at, r.recorded_at "
                                f"FROM {_RECORDS}").fetchall()
        times = {}
        for room, commanded_at, dimmed_at, recorded_at in rows:
            at = next((at for at in (commanded_at, dimmed_at) if at is not None), None)
            at = datetime.fromisoformat(recorded_at).timestamp() if at is None else at
            times[room] = max(at, times.get(room, at))
        return times

    def recorded_lights(self, restoring=None):
        """room -> the lights recorded under it, as configured when they were dimmed.

        ``restoring`` keeps only those whose restore is under way (True) or not yet wanted (False). A record from before that was stored has the light's id alone.
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT r.room, r.light_id, d.light, l.restoring_since IS NOT NULL FROM {_RECORDS} "
                                "ORDER BY r.rowid").fetchall()
        found = {}
        for room, light_id, light, is_restoring in rows:
            if restoring is not None and restoring != bool(is_restoring):
                continue
            light = json.loads(light) if light else {"id": light_id}
            light.pop(_FILM, None)
            found.setdefault(room, []).append(light)
        return found

    def pauses(self):
        """room -> (since when, for how many seconds at most) its film is paused at the pause level.

        A room that an automation dimmed is paused with the room that triggered it.
        """
        owners, found = self.automation_owners(), {}
        for room, room_lights in self.recorded_lights(restoring=False).items():
            for light in room_lights:
                paused = self.life(light["id"]).paused
                if paused:
                    found[owners.get(room, room)] = paused
        return found

    def move_room(self, room, new_room):
        """A reload renamed ``room``: its records and automation ownership follow, in one transaction."""
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            for table, column in (("light_restore_records", "room"), ("light_restore_details", "room"),
                                  ("automation_room_owners", "target_room"),
                                  ("automation_room_owners", "trigger_room")):
                conn.execute(f"UPDATE OR REPLACE {table} SET {column} = ? WHERE {column} = ?", (new_room, room))

    def players(self):
        """room -> its configured player, as set_players last stored them."""
        with closing(self._connect()) as conn:
            return {room: json.loads(player) for room, player in conn.execute("SELECT room, player FROM room_players")}

    def set_players(self, players):
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM room_players")
            conn.executemany("INSERT INTO room_players VALUES (?, ?)",
                             [(room, json.dumps(player)) for room, player in players.items()])

    def clear(self):
        """Forget everything; only for a dry run's own file."""
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            for table in (*_RECORD_TABLES, "automation_room_owners", "room_players"):
                conn.execute(f"DELETE FROM {table}")

    def set_automation_owner(self, target_room, trigger_room, paused=None):
        """The latest dim owns the target's pending restore; own playback clears ownership.

        The room's film is ``paused`` from now on (see ``pauses``), or by default it is not.
        """
        with WRITE_LOCK, closing(self._connect()) as conn, conn:
            if trigger_room is None:
                conn.execute("DELETE FROM automation_room_owners WHERE target_room = ?", (target_room,))
            else:
                conn.execute("INSERT OR REPLACE INTO automation_room_owners VALUES (?, ?)",
                             (target_room, trigger_room))
            # The records of the room and of the rooms its automations dimmed.
            update = "UPDATE light_restore_details SET light = {} WHERE {} AND (room = ? OR room IN " \
                     "(SELECT target_room FROM automation_room_owners WHERE trigger_room = ?))"
            path, rooms = f"$.{_FILM}.paused", (target_room, target_room)
            conn.execute(update.format("json_remove(light, ?)", "json_type(light, ?) IS NOT NULL"), (path, path, *rooms))
            if paused:
                conn.execute(update.format("json_insert(light, ?, json('{}'))", "1"), (f"$.{_FILM}", *rooms))
                conn.execute(update.format("json_set(light, ?, json(?))", "1"), (path, json.dumps(paused), *rooms))

    def automation_owner(self, target_room):
        """The trigger room that owns the target's pending automatic restore, or None."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT trigger_room FROM automation_room_owners WHERE target_room = ?",
                               (target_room,)).fetchone()
        return row[0] if row else None

    def automation_targets(self, trigger_room):
        with closing(self._connect()) as conn:
            return {row[0] for row in conn.execute(
                "SELECT target_room FROM automation_room_owners WHERE trigger_room = ?", (trigger_room,))}

    def automation_owners(self):
        """target room -> the trigger room that owns its pending automatic restore."""
        with closing(self._connect()) as conn:
            return dict(conn.execute("SELECT target_room, trigger_room FROM automation_room_owners"))

    def rooms_with_restore_records(self):
        with closing(self._connect()) as conn:
            return {row[0] for row in conn.execute("SELECT DISTINCT room FROM light_restore_records")}
