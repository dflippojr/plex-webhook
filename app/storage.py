"""The one SQLite file: its connections, WAL mode and numbered schema migrations.

Standard library only, so app.audit and the offline CLI can import it. Service
startup calls open_database once: it switches the file to WAL and applies every
migration newer than the file's PRAGMA user_version. Every other connection
comes from connect(), which sets per-connection pragmas and runs no DDL.
"""
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger("plex-webhook")

# How long a connection waits for another writer's lock before failing (seconds).
BUSY_TIMEOUT_S = 5

EVENTS_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    event TEXT,
    account_title TEXT,
    player_title TEXT,
    player_uuid TEXT,
    media_type TEXT,
    title TEXT,
    grandparent_title TEXT,
    rating_key TEXT,
    raw_payload TEXT NOT NULL,
    raw_truncated INTEGER NOT NULL DEFAULT 0,
    attachments TEXT
)""",
    """CREATE TABLE IF NOT EXISTS light_restore_records (
    room TEXT NOT NULL,
    light_id TEXT NOT NULL,
    was_off INTEGER NOT NULL CHECK(was_off IN (0, 1)),
    restore_percent INTEGER,
    dim_percent INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (room, light_id)
)""",
    """CREATE TABLE IF NOT EXISTS automation_room_owners (
    target_room TEXT PRIMARY KEY,
    trigger_room TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_events_event ON events(event)",
    "CREATE INDEX IF NOT EXISTS idx_events_received_at ON events(received_at)",
    # Replaced by idx_events_player_labels_cover: plain columns let the counter re-seed
    # read only the index, where the old expression index still looked up every row,
    # and player_uuid lets the re-seed resolve rooms by uuid the way dispatch does.
    "DROP INDEX IF EXISTS idx_events_counts_cover",
    "DROP INDEX IF EXISTS idx_events_labels_cover",
    """CREATE INDEX IF NOT EXISTS idx_events_player_labels_cover
    ON events(event, player_title, player_uuid, account_title)""",
    """CREATE INDEX IF NOT EXISTS idx_events_clients_cover
    ON events(player_title, player_uuid, received_at)
    WHERE player_title IS NOT NULL""",
)

AUDIT_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    source TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    actor_id TEXT,
    actor_verified INTEGER NOT NULL CHECK(actor_verified IN (0, 1)),
    action TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT,
    outcome TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    changed_fields TEXT NOT NULL,
    checksum TEXT NOT NULL,
    detail TEXT
)""",
    "CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_correlation ON audit_events(correlation_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action, id)",
)


def _script(statements):
    return "".join(f"{statement};\n" for statement in statements)


# The same DDL as scripts, for tests and tools that build a table set directly.
EVENTS_SCHEMA = _script(EVENTS_STATEMENTS)
AUDIT_SCHEMA = _script(AUDIT_STATEMENTS)


def _create_tables(conn):
    for statement in EVENTS_STATEMENTS + AUDIT_STATEMENTS:
        conn.execute(statement)


def _add_column(table, name, definition):
    def step(conn):
        if name not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    return step


def _create_restore_details(conn):
    """What light_restore_records cannot hold, and each room's player.

    app.db.RestoreRecords pairs records and details by ``recorded_at``.

    A table of its own, so an earlier release still runs on the file: it inserts
    light_restore_records rows by position, and a details row it left behind matches none of them.
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS light_restore_details (
    room TEXT NOT NULL,
    light_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    state_known INTEGER NOT NULL CHECK(state_known IN (0, 1)),
    restore_kelvin INTEGER,
    dim_kelvin INTEGER,
    light TEXT NOT NULL,
    PRIMARY KEY (room, light_id)
)""")
    _create_room_players(conn)


def _create_room_players(conn):
    # Each room's player as of the last valid rooms file, so a restart recognizes a renamed room.
    conn.execute("CREATE TABLE IF NOT EXISTS room_players (room TEXT PRIMARY KEY, player TEXT NOT NULL)")


def _create_restore_life(conn):
    """Where each restore record is in its life; app.restore_life has the rule.

    Paired with its record by ``recorded_at`` like light_restore_details, for the same reason.
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS light_restore_life (
    light_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    restoring_since REAL,
    restore_sent INTEGER NOT NULL CHECK(restore_sent IN (0, 1)),
    commanded_at REAL,
    undelivered INTEGER NOT NULL CHECK(undelivered IN (0, 1)),
    before TEXT NOT NULL
)""")


def _complete_restore_life(conn):
    """When each record's clocks started, and the room_players table a file from an early build of step 5 lacks."""
    _add_column("light_restore_life", "dimmed_at", "REAL")(conn)
    _add_column("light_restore_life", "off_since", "REAL")(conn)
    _create_room_players(conn)


# Migration N is MIGRATIONS[N - 1]; a file at user_version N has run 1..N. Never edit
# or reorder a released step, including the DDL above that step 1 runs: append a new one.
# Steps 2-4 are the column checks that ran on every open before versioning, so a file
# from any earlier release upgrades exactly as it did then. Rows stored before a column
# existed keep its default: not truncated, attachments and detail unknown (NULL).
MIGRATIONS = (
    _create_tables,
    _add_column("events", "raw_truncated", "INTEGER NOT NULL DEFAULT 0"),
    _add_column("events", "attachments", "TEXT"),
    _add_column("audit_events", "detail", "TEXT"),
    _create_restore_details,
    _create_restore_life,
    _complete_restore_life,
    _add_column("light_restore_life", "seen_back", "INTEGER NOT NULL DEFAULT 0"),
)


def connect(database, *, timeout=None, uri=False):
    """A connection with the service's pragmas. It runs no DDL; open_database did that at startup.

    timeout is the busy wait in seconds, BUSY_TIMEOUT_S unless given.
    """
    conn = sqlite3.connect(database, timeout=BUSY_TIMEOUT_S if timeout is None else timeout, uri=uri)
    _set_synchronous(conn, conn.execute("PRAGMA journal_mode").fetchone()[0])
    return conn


def _set_synchronous(conn, mode):
    # Under WAL, NORMAL syncs at checkpoints instead of on every commit. A power cut can
    # lose the last few commits but leaves the file consistent; a process crash loses none.
    # SQLite gives that guarantee only under WAL: a rollback-journal file keeps FULL.
    conn.execute("PRAGMA synchronous=NORMAL" if mode == "wal" else "PRAGMA synchronous=FULL")


def enable_wal(conn):
    """Put the file in WAL mode, so readers never block writers; returns the resulting mode.

    The mode persists in the file, but startup sets it every time: a file restored from a
    backup, or converted back with journal_mode=DELETE, returns to WAL on the next start.
    A file that cannot switch (another process holds it, or a network filesystem) keeps
    working in its old mode, with a warning.
    """
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    except sqlite3.OperationalError:
        mode = None
    if mode != "wal":
        logger.warning("reason=wal_unavailable")
    _set_synchronous(conn, mode)
    return mode


def migrate(conn):
    """Apply every migration newer than the file's user_version, each in its own transaction.

    An up-to-date file takes no write lock. Each step re-reads the version under the
    write lock, so two processes starting at once never run a step twice. A file from
    newer code (a higher version) is left alone.

    A rollback-journal file that another connection is reading cannot commit. If the
    file already has everything the pending steps would add (a file from before
    versioning, whose start-time checks already ran), startup goes on with the version
    unrecorded and the next start records it. Otherwise the lock error is raised.
    """
    while _user_version(conn) < len(MIGRATIONS):
        try:
            _apply_next(conn)
        except sqlite3.OperationalError as error:
            conn.rollback()
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or not _pending_steps_change_nothing(conn):
                raise
            logger.warning("reason=migration_deferred version=%d", _user_version(conn))
            return


def _apply_next(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        version = _user_version(conn)
        if version < len(MIGRATIONS):  # else another process ran it since migrate's check
            MIGRATIONS[version](conn)
            conn.execute(f"PRAGMA user_version = {version + 1}")


def _pending_steps_change_nothing(conn):
    """Run the pending steps and roll them back: True if they changed no schema and no rows."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = (_schema_version(conn), conn.total_changes)
        for step in MIGRATIONS[_user_version(conn):]:
            step(conn)
        return (_schema_version(conn), conn.total_changes) == before
    finally:
        conn.rollback()


def _schema_version(conn):
    return conn.execute("PRAGMA schema_version").fetchone()[0]


def _user_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def open_database(path):
    """The service's startup connection: creates the file if needed, enables WAL and migrates."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    enable_wal(conn)
    migrate(conn)
    return conn
