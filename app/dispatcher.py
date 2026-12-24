"""Playback state: which rooms are playing, and the light actions their transitions queue.

``PlaybackState`` holds the per-room player state and turns webhook events and the
expiry sweep into dim and restore actions on its ``ActionQueue``. The service
(app.service) builds one at startup; nothing here runs at import.
"""
import copy
import logging
import math
import threading
import time
from collections import Counter as OutcomeCounter
from concurrent.futures import Future
from dataclasses import dataclass, replace
from typing import Callable

from app import audit, lights, restore_life
from app.deadline import DeadlineExceeded
from app.restore_life import BACK, CHANGED, DIMMED, LATE, OFF, UNREAD, UNSURE, Life
from app.rooms import DEFAULT_DIM_PERCENT, DEFAULT_RESTORE_PERCENT

logger = logging.getLogger("plex-webhook")

ACTIVATE_EVENTS = {"media.play", "media.resume"}
DEACTIVATE_EVENTS = {"media.pause", "media.stop"}

METRIC_BRANDS = {"govee", "tuya", "hass"}
LIGHT_OUTCOMES = set(audit.OPERATIONS["light.result"][3])

# Skipped results after which there is nothing to deliver again.
NOTHING_TO_DELIVER = {"dry_run", "brightness_only_unsupported"}

# A play that reports its media duration expires this long after the remaining runtime.
DURATION_GRACE_SECONDS = 5 * 60
# Upper bound on a duration-based expiry, so an implausible duration cannot pin a room.
MAX_DURATION_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class AuditContext:
    """Receipt correlation and initiating actor carried across the worker boundary.

    ``record`` appends one audit record, owns its connection and never raises;
    a failure must not cause a light command to be retried or skipped.
    """

    record: Callable
    correlation: str
    event_id: int | None = None
    actor: str = "plex_server"


@dataclass
class _Look:
    """One light in a restore: what was read, what it means and what is done about it."""

    light: dict
    light_id: str
    record: dict | None = None
    life: Life = Life()
    dim: int | None = None  # the dim level, also when only the colour goes back
    reading: lights.StateReading = lights.StateReading.failed()
    standing: str | None = None  # app.restore_life; None for a light that was off before the dim
    colour: bool = False  # the colour temperature goes back too
    decision: str = ""
    reason: str = ""
    send: bool = False
    skipped: str | None = None  # the result's reason when nothing is sent
    ends: bool = False
    failed: bool = False  # its command is known not to have arrived
    pause: float = 0.0  # it is still dimmed, but its next command is this many seconds away
    store: bool = False
    untouched: Life = Life()  # the record's life if the light turns out not to be commanded


class CheckDropped(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Sun:
    """Whether the sun is up at one play or resume. Read once, on the worker, by whichever action needs it first."""

    def __init__(self):
        self._read, self.is_up = False, False

    def up(self):
        """False also when the hub does not say: then the room dims."""
        if not self._read:
            self._read, self.is_up = True, lights.sun_is_up() is True
        return self.is_up


def _client_id(payload: dict) -> str:
    player = (payload or {}).get("Player") or {}
    return player.get("uuid") or player.get("title") or "unknown"


def _milliseconds(value):
    if type(value) not in (int, float):
        return None
    try:
        finite = math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return None
    return value if finite and value >= 0 else None


def _text(value):
    return value if isinstance(value, str) and value else "unknown"


def _record(context, name, outcome, reason, target, action, action_id, *, deadline=None, **detail):
    """Append one light record through ``context``. With a shutdown ``deadline`` the write must end by
    it; DeadlineExceeded propagates so the queue counts the record as unaudited."""
    if context is None or action not in audit.LIGHT_REQUESTS:
        return
    detail.update(action_id=action_id, request=action, on_behalf_of=context.actor, event_id=context.event_id)
    fields = dict(action=name, outcome=outcome, reason_code=reason, correlation=context.correlation,
                  target_id=target if isinstance(target, str) and target else None, detail=detail)
    if deadline is not None:
        fields["deadline"] = deadline
    try:
        context.record(**fields)
    except DeadlineExceeded:
        raise
    except Exception:
        logger.warning("reason=audit_write_failed")


def _summary(context, outcome, reason, target, action, action_id, deadline=None):
    """A terminal record for an action that touched no light."""
    _record(context, "light.action_summary", outcome, reason, target, action, action_id, deadline=deadline,
            counts={})


def _record_queued(context, room_key, action, action_id, room_lights, level):
    _record(context, "light.action_queued", "queued", "accepted", room_key, action, action_id,
            targets=[{"brand": _text(light.get("brand")), "id": _text(light.get("id")),
                      "brightness": level} for light in room_lights])


def _request(action):
    """What the audit trail calls an action: going to the pause level is a dim, to a lighter level."""
    return "dim" if action == "pause" else action


def _colours(kelvins):
    """apply_action's optional colour argument: light id -> kelvin, left out when no light needs one."""
    return {"kelvin": kelvins} if kelvins else {}


def _summarize(results):
    """Room-level outcome from per-light evidence; sent/accepted is never physical verification."""
    if not results:
        return "skipped", "no_lights"
    counts = OutcomeCounter(result.outcome for result in results)
    sent = counts["command_sent"] + counts["request_accepted_by_transport"]
    bad = counts["failed"] + counts["skipped"]
    if bad == len(results):
        return ("skipped", "all_skipped") if counts["skipped"] == len(results) else ("failed", "all_failed")
    if bad:
        return "partial", "mixed_results"
    if counts["unconfirmed"]:
        return "unconfirmed", "all_unconfirmed" if not sent else "some_unconfirmed"
    return "completed_unverified", "all_sent"


class PlaybackState:
    """Per-room player state and the light actions its transitions queue.

    ``registry`` is the rooms configuration, ``metrics`` the service's collectors,
    ``queue`` the one ActionQueue every light action and check runs on, and
    ``records`` the restore records in the database. ``clock`` is monotonic time for
    play expiry and ``wall`` the time stored with a record; tests pass fakes.
    """

    def __init__(self, registry, metrics, queue, records, clock=time.monotonic, wall=time.time):
        self.registry = registry
        self.metrics = metrics
        # One worker applies every light action in the order it was queued, so a restore
        # can never overtake an earlier dim for the same room, and a slow or unreachable
        # light only delays later actions, never the event loop. A room's queued action is
        # replaced by a newer one for the same room, and the queue is bounded.
        self.queue = queue
        self.records = records
        self.clock = clock
        self.wall = wall
        # room_key -> {client identifier: clock time after which its play is presumed over}
        self.active_clients: dict[str, dict[str, float]] = {}
        # room_key -> the unlisted uuid of the latest title-matched play, which may also end the room's
        # playback. One per room, dropped when the room's playback ends.
        self.activating_uuids: dict[str, str] = {}
        # Rooms that may still hold restore records: dimmed and not yet restored, including
        # before a restart, when the in-memory player state is gone but the records are not.
        self.pending_rooms: set[str] = set()
        # room_key -> its configured player, as of the last valid rooms file (stored, so a restart knows
        # it too): a renamed room is recognized by its player.
        self._players: dict[str, dict] = {}
        # Rooms to restore without a stop: room_key -> (clock time, whether its restore automations run too).
        # For rooms dimmed before a restart, and for a restore that a database error or a full queue lost.
        self._expiries: dict[str, tuple[float, bool]] = {}
        # What is being tried again after such an error -> (clock time of its first failure, last wait).
        self._failures: dict[tuple, tuple[float, float]] = {}
        # What a restart left in the database and could not be read yet: "records", "players".
        self._unloaded: set[str] = set()
        # Rooms with an event since the start, while that is so: what they do now, a late read does not know.
        self._heard: set[str] = set()
        # light id -> (clock time to look again whether its restore arrived, the wait until then if it failed).
        self._retries: dict[str, tuple[float, float]] = {}
        # Rooms whose film is paused at the room's pause level, with an expiry at its limit -> whether this
        # process saw it play. If not, any stop with the player's title ends it, as after any restart.
        self._paused: dict[str, bool] = {}
        # room_key -> the sun at its latest play, if the room dims only after sunset.
        self._suns: dict[str, _Sun] = {}
        # Rooms whose dim automations ran and whose restore automations have not run to their end since. Only the
        # worker knows: an event cannot say whether the batch of the event before it ran, or was replaced in the
        # queue, or failed. A play in daylight, or its stop, does what is still owed, and else nothing.
        self._owed: set[str] = set()
        # Rooms with a pause level, some time after a dim: room_key -> (clock time to look whether it arrived,
        # the last wait, ids of the lights that were not commanded because a person may have changed them).
        self._settling: dict[str, tuple[float, float, frozenset]] = {}
        # Webhook handling and the expiry sweep both change player state.
        self._lock = threading.RLock()

    def load_pending_rooms(self):
        """What survived a restart: pending restores with their automation ownership, and each room's player.

        What cannot be read now is read by a later sweep. The players only serve to recognize a renamed
        room, so they never hold back the restores.
        """
        self._unloaded = {"records", "players"}
        self._load()

    def _load(self):
        """Read what is still unread; True when that was all of it."""
        for part, read in (("records", self._load_records), ("players", self._load_players)):
            if part in self._unloaded:
                try:
                    read()
                    self._unloaded.discard(part)
                except Exception:
                    logger.warning("reason=restore_records_unavailable operation=load_%s", part)
        return not self._unloaded

    def _load_players(self):
        self._players = self.records.players()

    def _load_records(self):
        """Give each room that was dimmed an expiry, as its play had, counted from the dim: a restart does not
        start it again. A room that an automation dimmed is restored with the room that triggered it."""
        dimmed = self.records.recorded_lights(restoring=False).keys()
        restoring = self.records.recorded_lights(restoring=True)
        owners, dim_times = self.records.automation_owners(), self.records.dim_times()
        pauses = self.records.pauses()
        sources = set(owners.values())
        with self._lock:
            now, wall = self.clock(), self.wall()
            idle = max(self.registry.playback_idle_seconds(), restore_life.RESTART_IDLE_SECONDS)
            self.pending_rooms.update(dimmed | sources)
            self._owed |= dimmed - owners.keys() | sources
            for room_key, (since, limit) in pauses.items():
                if not self._occupied(room_key) and room_key not in self._heard:
                    self._paused[room_key] = False
                    self._expiries[room_key] = now + min(max(since + limit - wall, 0), limit), True
            for room_key in dimmed:
                if "pause" in self.registry.settings_for(room_key):
                    self._settling.setdefault(room_key, (now, 0, frozenset()))
            for room_key in dimmed - owners.keys() | sources:
                if self.active_clients.get(room_key):  # it began to play before this could be read
                    continue
                dimmed_by_it = [room_key, *(target for target, source in owners.items() if source == room_key)]
                last_dim = max((dim_times[room] for room in dimmed_by_it if room in dim_times), default=wall)
                # Automations run only for a room known to have been playing: one that is only a source may
                # have triggered on a restore, long ago.
                self._expiries.setdefault(room_key, (now + min(max(last_dim + idle - wall, 0), idle), room_key in dimmed))
            for light in (light for found in restoring.values() for light in found):
                self._retries.setdefault(light["id"], (now, 0))

    def _load_again(self, context_factory):
        if self._load() and self.registry.load_outcome == "activated":
            with self._lock:
                self._settle_missing_rooms(context_factory)

    def init_room_gauges(self, context_factory: Callable | None = None):
        """Follow a (re)loaded rooms file: settle the rooms it no longer has, and export every configured room.

        Dashboards see 0 after a restart, not a stale pre-restart value. A reload also drops the series
        of rooms it removed or renamed, so they never show a phantom session. ``context_factory`` returns
        the AuditContext (or None) for the restores of removed rooms.
        """
        gauge = self.metrics.room_active_sessions
        with self._lock:
            # Else nothing says which rooms still exist, or which ones there were: _load_again does it then.
            if self.registry.load_outcome == "activated" and not self._unloaded:
                self._settle_missing_rooms(context_factory)
            rooms = self.registry.rooms
            exported = {sample.labels["room"] for metric in gauge.collect() for sample in metric.samples}
            for room_key in exported - rooms.keys():
                gauge.remove(room_key)
            for room_key in rooms:
                gauge.labels(room=room_key).set(len(self.active_clients.get(room_key, ())))

    def _settle_missing_rooms(self, context_factory):
        """Give every room that left the rooms file while its lights may be dimmed a path to its restore.

        A renamed room (its player now resolves to another room) hands its playback and records to the new
        room. A removed room that is still playing keeps its normal expiry; one that is not is restored now.
        """
        registry, rooms = self.registry, self.registry.rooms
        players, self._players = self._players, {room: config["plex_clients"][0] for room, config in rooms.items()}
        try:
            recorded = self.records.recorded_lights()
        except Exception:
            logger.warning("reason=restore_records_unavailable operation=reload")
            recorded = {}
        if self._players != players:
            try:
                self.records.set_players(self._players)
            except Exception:
                logger.warning("reason=restore_records_unavailable operation=store_players")
        self._end_moved_plays(players, context_factory)
        missing = (players.keys() | recorded.keys() | self.active_clients.keys() | self.pending_rooms) - rooms.keys()
        context = context_factory() if missing and context_factory else None
        for room_key in sorted(missing):
            active = self.active_clients.get(room_key)
            match = registry.match_player({"Player": players.get(room_key)})
            heir = match.room if match else None
            if heir is None and active:
                continue
            was_pending = room_key in self.pending_rooms
            self.active_clients.pop(room_key, None)
            expiries = [due for due in (self._expiries.get(room_key), self._expiries.get(heir)) if due]
            if heir in self._heard:  # read late, and the renamed room has had its stop or play since
                self._paused.pop(room_key, None)
            for state in (self._paused, self._suns, self._settling) if heir else ():
                if room_key in state:
                    state.setdefault(heir, state.pop(room_key))
            unlisted_uuid = self._end_play(room_key)
            if heir is None:
                work = (self._restore_unplayed, room_key, context, True)
            else:
                work = (self._move_room, room_key, heir)
                if active:
                    self.active_clients.setdefault(heir, {}).update(active)
                if unlisted_uuid:
                    self.activating_uuids[heir] = unlisted_uuid
                if self.active_clients.get(heir):
                    self._paused.pop(heir, None)
                if active or was_pending:
                    self.pending_rooms.add(heir)
                    if not self.active_clients.get(heir):
                        self._expiries[heir] = min(expiries, default=(self.clock() + registry.playback_idle_seconds(), True))
            # On the worker, so it follows every dim that was queued under the old key. No queue key:
            # a second reload must not replace the first one's move.
            self.queue.submit(*work, on_drop=lambda reason, deadline=None, room=room_key: self._restore_dropped(room, reason))
        self._heard.clear()

    def _end_moved_plays(self, players, context_factory):
        """A room that stays, but whose player now belongs to another room, will see no stop: restore it now."""
        for room_key, player in players.items():
            match = self.registry.match_player({"Player": player}) if room_key in self.registry.rooms else None
            if match is None or match.room == room_key:
                continue
            if self.active_clients.get(room_key) or room_key in self.pending_rooms:
                self.active_clients.pop(room_key, None)
                self._end_play(room_key)
                self.queue.submit(self._restore_unplayed, room_key, context_factory() if context_factory else None, True,
                                  on_drop=lambda reason, deadline=None, room=room_key: self._restore_dropped(room, reason))

    def _end_play(self, room_key):
        """The room has no play and nothing pending now; returns the unlisted uuid that played, if any."""
        self.pending_rooms.discard(room_key)
        for state in (self._expiries, self._paused, self._settling):
            state.pop(room_key, None)
        return self.activating_uuids.pop(room_key, None)

    def _occupied(self, room_key):
        """A film plays in the room, or is paused at its pause level: that film's end restores the room.

        An event changes both in more than one step, so this waits for the end of it. It cannot deadlock: the
        worker holds no other lock when it asks, and nobody waits for the worker while holding this one.
        """
        with self._lock:
            return bool(self.active_clients.get(room_key)) or room_key in self._paused

    def _keeps_dim(self, room_key):
        """An occupied room, but for one that did not dim because the sun was up."""
        with self._lock:
            sun = self._suns.get(room_key)
            return self._occupied(room_key) and not (sun and sun.is_up)

    def _move_room(self, room_key, heir):
        try:
            self.records.move_room(room_key, heir)
            if room_key in self._owed:
                self._owed.remove(room_key)
                self._owed.add(heir)
            if ("room", room_key) in self._failures:
                self._failures["room", heir] = self._failures.pop(("room", room_key))
        except Exception:
            logger.error("reason=dispatcher_action_failed operation=move_room")
            self._try_again(room_key)

    def _restore_unplayed(self, room_key, context, entries):
        """Restore a room that no stop will come for, and the rooms its automations dimmed, if anything is
        recorded. ``entries``: run its restore automations as well."""
        try:
            if room_key not in self.records.recorded_lights() and not self.records.automation_targets(room_key):
                self._owed.discard(room_key)
                self._failures.pop(("room", room_key), None)
                return
            owner = self.records.automation_owner(room_key)
            with self._lock:
                if not self._occupied(room_key):  # else it plays again, and that play ends in a restore
                    # A room that a playing room's automation dimmed is restored with that one, if it still can be,
                    # and if that one is dimmed itself: in daylight its stop restores only what has failed.
                    self.dispatch_lifecycle(room_key, "restore", context, entries, own=(
                        room_key not in self.registry.rooms or not self._keeps_dim(owner)))
        except Exception:
            logger.error("reason=dispatcher_action_failed operation=restore")
            self._try_again(room_key)

    def _restore_dropped(self, room_key, reason):
        self._dropped(room_key, reason)
        if reason == "queue_overflow":
            self._try_again(room_key)

    def _try_again(self, room_key, what="room"):
        """A restore was lost before it could read its records, so the sweep runs it again, for a day."""
        with self._lock:
            now = self.clock()
            first, wait = self._failures.get((what, room_key), (now, 0))
            self.pending_rooms.add(room_key)  # a stop or pause runs it too
            if now - first > restore_life.RESTORE_LIMIT_SECONDS:
                logger.warning("room=%s reason=restore_gave_up", room_key)
                self._failures.pop((what, room_key))
            else:
                wait = restore_life.next_wait(wait)
                self._failures[what, room_key] = first, wait
                if room_key not in self._paused:  # else the pause limit restores it
                    self._expiries[room_key] = now + wait, False

    def _set_room_gauge(self, room_key, active):
        """Only configured rooms get a series; a room a reload removed keeps its players but not its gauge."""
        if room_key in self.registry.rooms:
            self.metrics.room_active_sessions.labels(room=room_key).set(len(active))

    def _expires_at(self, payload: dict, now: float) -> float:
        """A few minutes past the remaining media runtime, or the configured idle period without one."""
        metadata = payload.get("Metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        duration = _milliseconds(metadata.get("duration"))
        if not duration:
            return now + self.registry.playback_idle_seconds()
        offset = _milliseconds(metadata.get("viewOffset"))
        remaining = (duration - offset if offset is not None and offset < duration else duration) / 1000
        return now + min(remaining, MAX_DURATION_SECONDS) + DURATION_GRACE_SECONDS

    def expire_idle_clients(self, context_factory: Callable | None = None):
        """Drop players whose play went stale; a room whose last player expires gets the normal restore.

        The same sweep restores rooms nobody has played in since a restart, and looks again at every
        light whose restore has not been seen to arrive.

        ``context_factory`` returns a fresh AuditContext (or None) for each restored room.
        """
        now = self.clock()
        with self._lock:
            for room_key, active in list(self.active_clients.items()):
                stale = [client_id for client_id, expires_at in active.items() if expires_at <= now]
                if not stale:
                    continue
                for client_id in stale:
                    del active[client_id]
                self.metrics.expired_players.labels(room=room_key).inc(len(stale))
                self._set_room_gauge(room_key, active)
                logger.info("room=%s reason=playback_expired players=%d", room_key, len(stale))
                if not active:
                    self._end_play(room_key)
                    self.dispatch_lifecycle(room_key, "restore", context_factory() if context_factory else None)
            for room_key, (due, entries) in list(self._expiries.items()):
                if due <= now and room_key in self._paused:  # the pause limit: a full restore, as at a stop
                    self._end_play(room_key)
                    logger.info("room=%s reason=pause_limit", room_key)
                    self.dispatch_lifecycle(room_key, "restore", context_factory() if context_factory else None)
                elif due <= now:
                    if self.active_clients.get(room_key):  # it plays: its stop must still be recognized
                        del self._expiries[room_key]
                    else:
                        self._end_play(room_key)
                    self.queue.submit(self._restore_unplayed, room_key, context_factory() if context_factory else None,
                                      entries, on_drop=lambda reason, deadline=None, room=room_key:
                                      self._restore_dropped(room, reason))
            for room_key, (due, wait, unsure) in list(self._settling.items()):
                if due <= now:
                    del self._settling[room_key]
                    self.queue.submit(self._look_again, room_key, wait, unsure,
                                      context_factory() if context_factory else None, key=("look", room_key), evict=False,
                                      on_drop=lambda reason, deadline=None, room=room_key, last=wait, ids=unsure:
                                      self._settle(room, ids, last))
            if self._unloaded:
                self.queue.submit(self._load_again, context_factory, key=("load",), evict=False)
            if any(due <= now for due, _ in self._retries.values()):
                self._submit_retry(context_factory() if context_factory else None)

    def _submit_retry(self, context, room_key=None):
        # Optional work: never pushes out a queued action, and a dropped one is due again at the next sweep.
        self.queue.submit(self._retry, context, room_key, key=("retry", room_key), evict=False)

    def _retry(self, context, room_key):
        """Look again at the lights whose restore is not known to have arrived: those that are due, or all
        of ``room_key`` after a stop or pause there. A room that is playing waits for its own restore."""
        try:
            waiting = self.records.recorded_lights(restoring=True)
            with self._lock:
                now = self.clock()
                ids = {light["id"] for room_lights in waiting.values() for light in room_lights}
                self._retries = {light_id: self._retries.get(light_id, (now, 0)) for light_id in ids}
                for light in waiting.get(room_key, ()):  # a stop or pause does not wait
                    self._retries[light["id"]] = now, 0
                due = {light_id for light_id, (when, _) in self._retries.items() if when <= now}
            owners, playing = self.records.automation_owners(), self._lights_playing()
            for room, room_lights in waiting.items():
                room_lights = [light for light in room_lights if light["id"] in due - playing]
                if not room_lights or self._keeps_dim(room) or self._keeps_dim(owners.get(room)):
                    continue
                action_id = audit.correlation_id()
                results = self._restore(room, room_lights, self.registry.settings_for(room), context, action_id, retry=True)
                if results:
                    self._report(context, room, "restore", action_id, results)
        except Exception:
            logger.error("reason=dispatcher_action_failed operation=retry")

    def _lights_playing(self):
        """The lights configured in a room that is dimmed for its own film now."""
        return {light["id"] for room in self.registry.rooms if self._keeps_dim(room)
                for light in self.registry.lights_for(room)}

    def handle_event(self, payload: dict, audit_context: AuditContext | None = None):
        if not payload:
            return

        event = payload.get("event")
        if event not in ACTIVATE_EVENTS and event not in DEACTIVATE_EVENTS:
            return

        match = self.registry.match_player(payload)
        if match is None:
            logger.debug("event=%s from unmapped client, ignoring", event)
            return
        room_key = match.room
        activates = event in ACTIVATE_EVENTS and self.registry.dims_for(room_key, payload)
        settings = self.registry.settings_for(room_key)
        pauses = event == "media.pause" and "pause" in settings

        player_uuid = payload["Player"].get("uuid")
        with self._lock:
            if event in ACTIVATE_EVENTS and not activates and not self._occupied(room_key):
                logger.debug("event=%s media type not in the room's dim_media_types, ignoring", event)
                return

            if self._unloaded:
                self._heard.add(room_key)
            active = self.active_clients.setdefault(room_key, {})
            was_active = len(active) > 0

            # A room has one player, which may arrive by uuid or by title alone: it keeps one entry, under the
            # room's client label, and a stop or pause from it ends the room's playback whatever the label was.
            # An unlisted uuid ends it only if it made the room's latest title-matched play. A filtered play or
            # resume ends playback the same way: the player moved on from the item that dimmed the room, even
            # if Plex sends no stop between queue items.
            ends = match.configured or self.activating_uuids.get(room_key) == player_uuid
            if activates:
                # Every play/resume pushes the expiry out again.
                active.clear()
                active[match.label] = self._expires_at(payload, self.clock())
                if not match.configured:
                    self.activating_uuids[room_key] = player_uuid
                elif player_uuid:  # the listed player took the room over
                    self.activating_uuids.pop(room_key, None)
            elif ends:
                active.clear()
                if not pauses:  # else the same player may still end the pause
                    self.activating_uuids.pop(room_key, None)

            is_active = len(active) > 0
            self._set_room_gauge(room_key, active)

            if not was_active and is_active:
                # It is still dimmed: paused, or from before a restart.
                film = {"resumes": True} if room_key in self._paused or (
                    room_key in self.pending_rooms and "pause" in settings) else {}
                self._paused.pop(room_key, None)
                self._suns.pop(room_key, None)
                self.pending_rooms.add(room_key)
                self._expiries.pop(room_key, None)
                if "after_sunset" in settings:
                    self._suns[room_key] = _Sun()
                self.dispatch_lifecycle(room_key, "dim", audit_context, **film)
            elif room_key in self._paused:
                # A stop, or the player going on to something that does not dim. A second pause changes nothing.
                if event != "media.pause" and (ends or not self._paused[room_key]):
                    self._end_play(room_key)
                    self.dispatch_lifecycle(room_key, "restore", audit_context)
            elif pauses and not is_active and (was_active or room_key in self.pending_rooms or self._unloaded):
                self._paused[room_key] = was_active
                self.pending_rooms.add(room_key)
                self._expiries[room_key] = self.clock() + settings["pause_limit"], True
                # Only the room's own lights: its automations and what they dimmed wait for the full restore.
                self.dispatch(room_key, "pause", audit_context, sun=self._suns.get(room_key))
            elif (was_active and not is_active) or (not was_active and event in DEACTIVATE_EVENTS
                                                     and (room_key in self.pending_rooms or self._unloaded)):
                # The second case: a restart lost the player state but the dim's records survived, or may have.
                self._end_play(room_key)
                self.dispatch_lifecycle(room_key, "restore", audit_context)
            elif not was_active and event in DEACTIVATE_EVENTS and self._retries:
                self._submit_retry(audit_context, room_key)

    def dispatch_lifecycle(self, room_key, action, context, with_entries=True, own=True, resumes=False):
        """Queue the room's action and its automations. ``with_entries=False`` only restores what the room's
        automations dimmed; ``own=False`` leaves the room's own lights alone. For ``resumes`` see ``_dim``."""
        sun = self._suns.get(room_key) if action == "dim" else self._suns.pop(room_key, None)
        if own:
            self.dispatch(room_key, action, context, sun=sun, resumes=resumes)
        registry = self.registry
        entries = copy.deepcopy(registry.automations_for(room_key, action)) if with_entries else []
        # For a play in daylight, in case an earlier film's restore is still owed.
        ending = copy.deepcopy(registry.automations_for(room_key, "restore")) if sun and action == "dim" else entries
        # Cleanup includes persisted targets, even if a reload removed their automation.
        snapshots = {room: (self._lights_snapshot(room), dict(registry.settings_for(room)))
                     for room in registry.rooms}
        blocked = {room for room in snapshots if self._occupied(room)}
        # Nothing is audited for automations until they run, so a dropped batch leaves no queued record.
        self.queue.submit(self._run_automations, room_key, action, entries, snapshots, blocked, context,
                          sun, resumes, ending, key=("automations", room_key),
                          on_drop=lambda reason, deadline=None: self._action_dropped(room_key, action, reason))

    def _run_automations(self, source, event, entries, snapshots, blocked, context, sun=None, resumes=False,
                         ending=()):
        """Run on the same worker as playback actions; automation actions never emit triggers."""
        try:
            now = sun if sun and event == "dim" else _Sun()  # for a target that dims only after sunset
            only = None
            if sun and sun.up():  # the room did not dim, so nothing follows from its play, nor from its stop
                event, entries = "restore", ending  # but for what an earlier film's restore still owes
                if source not in self._owed:  # that ran to its end, but may have failed for a target
                    only, entries = {room for what, room in list(self._failures) if what == "room"}, []
                    if not only:
                        return
            if event == "dim":
                self._owed.add(source)
            if event == "restore":
                targets = set(self.records.automation_targets(source))
                for target in sorted(targets if only is None else targets & only):
                    self._automation_action(source, target, "restore", snapshots, blocked, context, now)
            for entry in entries:
                # A restore trigger's explicit restore yields to a newer source's automation on the target.
                self._automation_action(source, entry["target_room"], entry["action"], snapshots, blocked, context, now, resumes,
                                        yield_to_owner=event == "restore" and entry["action"] == "restore")
            if event == "restore":
                self._owed.discard(source)
            self._failures.pop(("automations", source), None)
        except Exception:
            logger.error("reason=dispatcher_action_failed operation=automation")
            if event == "restore":
                self._try_again(source, "automations")

    def _automation_action(self, source, target, action, snapshots, blocked, context, sun, resumes=False,
                           yield_to_owner=False):
        if target not in snapshots:
            return
        room_lights, settings = snapshots[target]
        settings = dict(settings)
        if type(action) is int:
            settings["dim"] = action
            action = "dim"
        action_id = audit.correlation_id()
        if target in blocked:
            _summary(context, "skipped", "own_playback_active", target, action, action_id)
            return
        if yield_to_owner and self.records.automation_owner(target) not in (None, source):
            _summary(context, "skipped", "owned_by_newer_source", target, action, action_id)
            return
        if action == "dim" and "after_sunset" in settings and sun.up():
            logger.info("room=%s reason=sun_up", target)
            _summary(context, "skipped", "all_skipped", target, action, action_id)
            return
        _record_queued(context, target, action, action_id, room_lights, settings["dim"] if action == "dim" else None)
        self.apply(target, action, room_lights, context, action_id, settings, automation_source=source, resumes=resumes)

    def check_lights(self, room_key: str) -> Future:
        """Queue a read-only check of a room's lights behind any queued light action.

        The reads share the worker because Govee LAN reads and discovery both bind UDP 4002,
        so a concurrent dim could take their replies. The Future resolves to one entry per
        configured light, or raises CheckDropped when the queue drops the check. A cancelled
        Future (a caller that gave up) is skipped if it has not started yet.
        """
        room_lights = self._lights_snapshot(room_key)
        result = Future()

        def run():
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(self._check(room_key, room_lights))
                except BaseException as exc:
                    result.set_exception(exc)

        def on_drop(reason, deadline=None):
            # Not _dropped: no light action was lost, and the caller audits the refusal.
            if result.set_running_or_notify_cancel():
                result.set_exception(CheckDropped(reason))

        self.queue.submit(run, key=("check", room_key), on_drop=on_drop, evict=False)
        return result

    def _check(self, room_key, room_lights):
        """Read each light and whether it holds a restore record. Changes no light, record or player state."""
        lights.prepare(room_lights)
        entries = []
        for light in room_lights:
            reading = lights.read_state(light)
            ok = reading.ok is True
            transport = reading.transport if ok and reading.transport in audit.LIGHT_TRANSPORTS else "none"
            brightness = reading.brightness if ok and type(reading.brightness) is int else None
            entries.append({
                "id": light.get("id"), "brand": light.get("brand"), "name": light.get("name"),
                "read": {"ok": ok, "on": reading.on if ok and type(reading.on) is bool else None,
                         "brightness_percent": brightness, "transport": transport},
                "restore_record": self.records.get_restore_record(room_key, _text(light.get("id"))) is not None,
            })
        return entries

    def dispatch(self, room_key: str, action: str, audit_context: AuditContext | None = None, **film):
        """Snapshot the targets, queue the light action on the worker thread and return its Future.

        Targets are resolved now so a config reload after enqueue cannot change a queued action. ``film`` is
        what ``apply`` needs to know of the room's playback: ``sun`` and ``resumes``, if they matter.
        """
        action_id, request = audit.correlation_id(), _request(action)

        def on_drop(reason, deadline=None):
            # The terminal record for a queued action that never ran; no light was touched.
            self._action_dropped(room_key, action, reason)
            _summary(audit_context, "skipped", reason, room_key, request, action_id, deadline)

        try:
            room_lights = self._lights_snapshot(room_key)
            settings = dict(self.registry.settings_for(room_key))
        except Exception:
            # Reported by the worker through the same failure path as any other action error.
            room_lights = settings = None
        else:
            level = settings.get(action) if request == "dim" else None  # a restore level is read per light at execution
            _record_queued(audit_context, room_key, request, action_id, room_lights, level)
        return self.queue.submit(self.apply, room_key, action, room_lights, audit_context, action_id, settings,
                                 key=("room", room_key), on_drop=on_drop,
                                 **{key: value for key, value in film.items() if value})

    def _lights_snapshot(self, room_key):
        return copy.deepcopy(self.registry.lights_for(room_key))

    def _action_dropped(self, room_key, action, reason):
        (self._restore_dropped if action == "restore" else self._dropped)(room_key, reason)

    def _dropped(self, room_key, reason):
        self.metrics.dispatch_dropped.labels(room=room_key, reason=reason).inc()
        if reason == "queue_overflow":
            logger.warning("reason=dispatch_queue_overflow limit=%d", self.queue.limit)

    def _count_result(self, room_key, result):
        """Fixed label values only: configured unknown brands become ``other``."""
        self.metrics.light_results.labels(
            room=room_key,
            brand=result.brand if result.brand in METRIC_BRANDS else "other",
            transport=result.transport if result.transport in audit.LIGHT_TRANSPORTS else "none",
            outcome=result.outcome if result.outcome in LIGHT_OUTCOMES else "unconfirmed",
        ).inc()

    def _report(self, context, room_key, action, action_id, results):
        for result in results or ():
            self._count_result(room_key, result)
            _record(context, "light.result", result.outcome, result.reason, result.target_id, action, action_id,
                    brand=_text(result.brand), transport=result.transport,
                    credential_source=result.credential_source, progress=result.progress,
                    attempts=[{"transport": a.transport, "credential_source": a.credential_source,
                               "outcome": a.outcome, "reason_code": a.reason, "progress": a.progress}
                              for a in result.attempts])
        outcome, reason = _summarize(results) if results is not None else ("unconfirmed", "no_results")
        counts = dict(OutcomeCounter(result.outcome for result in results or ()))
        _record(context, "light.action_summary", outcome, reason, room_key, action, action_id, counts=counts)

    def _decide(self, context, room_key, light, request, action_id, decision, reason, settings, restore=None,
                observed=None, **kelvins):
        """One per-light decision: counted always, audited when the action is. ``kelvins`` are the
        colour temperatures it involves (dim_kelvin, restore_kelvin, observed_kelvin), if any."""
        self.metrics.light_decisions.labels(room=room_key, decision=decision).inc()
        _record(context, "light.decision", decision, reason, light.get("id"), request, action_id,
                brand=_text(light.get("brand")), dim_percent=settings["dim"], restore_percent=restore,
                observed_percent=observed,
                **{key: value for key, value in kelvins.items() if value is not None})

    @staticmethod
    def _warm_target(reading, settings):
        """The colour temperature a dim sets, or None to leave the colour alone.

        Only a light that shows a colour temperature now can be warmed, since only that can be put
        back exactly; one that is already as warm is not made cooler.
        """
        target = settings.get("dim_kelvin")
        if target is None or reading.kelvin is None:
            return None
        target = max(target, reading.min_kelvin or target)
        return target if target < reading.kelvin else None

    def _dim(self, room_key, room_lights, settings, context, action_id, resumes=False):
        """Record what each light was, then dim the ones that are on. Never turns a light on.

        Every light is read first, also on a re-dim: one that is off stays off. A light whose state
        could not be read may be off, so it gets the brightness command alone. When a paused film
        ``resumes``, one that a person changed stays as it is, and one that may have been changed waits
        for ``_look_again``.
        """
        records, now = self.records, self.wall()
        dim, results, targets, unread, kelvins, earlier = settings["dim"], [], [], [], {}, {}
        unsure = set()
        lights.prepare(room_lights)  # one Govee discovery scan serves the reads and the commands
        for light in room_lights:
            light_id = _text(light.get("id"))
            existing, life = records.get_restore_record(room_key, light_id), records.life(light_id)
            if life.off_since is not None and restore_life.time_is_up(life, now):
                existing, life = None, Life()  # it ended (app.restore_life), so the light is what it is now
            if existing and existing["was_off"]:
                self._decide(context, room_key, light, "dim", action_id, "dim_skipped_off", "was_off", settings)
                results.append(lights.skipped_result(light, "light_off"))
                continue
            reading = lights.read_state(light)
            if reading.reason:  # a group: refused, never commanded
                results.append(lights.skipped_result(light, reading.reason))
                continue
            if reading.ok and not reading.on:
                # Switched off by hand since the last dim: keep what it was, but it may stay off.
                if (existing and not life.seen_back and not restore_life.time_is_up(life, now)
                        and (resumes or not life.left_alone)):
                    self._remember(room_key, light, None, existing,
                                   replace(restore_life.seen(life, OFF, now), restoring_since=None))
                    self._decide(context, room_key, light, "dim", action_id, "dim_skipped_off", "turned_off", settings,
                                 existing["restore_percent"])
                else:
                    records.put_restore_record(room_key, light_id, True, None, dim, light=light,
                                               life=Life(dimmed_at=now, off_since=now))
                    self._decide(context, room_key, light, "dim", action_id, "dim_skipped_off", "was_off", settings)
                results.append(lights.skipped_result(light, "light_off"))
                continue
            standing = restore_life.standing(existing, life, reading, now) if existing else None
            if resumes and (life.left_alone or standing in (CHANGED, UNSURE, UNREAD)):
                self._leave_alone(room_key, light, existing, life, standing, unsure)
                self._decide(context, room_key, light, "dim", action_id, "skipped_manual_change", "brightness_changed",
                             settings, existing["restore_percent"], reading.brightness)
                results.append(lights.skipped_result(light, "manual_change"))
                continue
            # A person's change ends the record, so what the light shows now is what it goes back to.
            # A colour the dim set is no person's: it still goes back to the earlier original.
            kept = existing if standing != CHANGED else None
            before = existing if kept or existing and restore_life.colour_is_ours(existing, life, reading) else {}
            # A light that was back, or changed, is dimmed anew; else the record is as old as its first dim.
            back = standing == BACK and not life.unsettled(now)
            dimmed_at = life.dimmed_at if kept and not back else now
            # None: not known to be on. A failed read does not undo that an earlier dim saw it on.
            was_off = False if reading.ok else existing and existing["was_off"]
            seen = reading
            if standing == LATE and before.get("restore_kelvin"):  # the colour it shows may be the dim's still
                seen = replace(reading, kelvin=before["restore_kelvin"])
            warm = self._warm_target(seen, settings)
            if kept:  # a re-dim before the light was back keeps the original values
                decision, reason, restore = "dim_kept_original", "record_exists", kept["restore_percent"]
                if not reading.ok:
                    reason = "read_failed"
            else:
                decision = "dim_recorded"
                restore, reason = (reading.brightness, "read_ok") if reading.ok else (settings["restore"], "read_failed")
                if restore == dim:
                    reason = "at_dim_level"
            # A newer automation or the room's own playback changes the expected level and colour,
            # while the record keeps what the light was before the first dim that touched each.
            record = {"was_off": was_off, "restore_percent": restore, "dim_percent": dim}
            colour = {key: (before or {}).get(key) for key in ("restore_kelvin", "dim_kelvin")}
            if warm is not None:
                colour = {"restore_kelvin": colour["restore_kelvin"] or seen.kelvin, "dim_kelvin": warm}
                kelvins[light_id] = warm
            earlier[light_id] = light, was_off, existing, life
            # With a pause level, also a light that is at the dim level: a person may change it in a pause.
            if kept or restore != dim or colour["restore_kelvin"] is not None or "pause" in settings:
                self._remember(room_key, light, was_off, {**record, **colour},
                               replace(restore_life.commanded(existing, restore_life.seen(life, standing, now), reading, now),
                                       dimmed_at=dimmed_at, left_alone=False,
                                       guessed=life.guessed if kept else not reading.ok))
            elif existing:
                records.delete_restore_record(room_key, light_id)
            self._decide(context, room_key, light, "dim", action_id, decision, reason, settings, restore,
                         reading.brightness, observed_kelvin=reading.kelvin, **colour)
            (targets if reading.ok else unread).append(light)
        applied = lights.apply_action("dim", targets, dim, **_colours(kelvins)) if targets else []
        unread_applied = lights.apply_action("dim", unread, dim, turn_on=False) if unread else []
        if earlier:
            records.set_commanded(earlier, self.wall())
        if "pause" in settings:
            self._settle(room_key, unsure, dimmed=room_lights)
        if not isinstance(applied, list) or not isinstance(unread_applied, list):
            return None
        for result in applied + unread_applied:
            # Not commanded because its state is unknown (hass): the light is as it was, untouched or as set before.
            if result.reason == "brightness_only_unsupported" and result.target_id in earlier:
                light, was_off, existing, life = earlier[result.target_id]
                if existing:
                    self._remember(room_key, light, was_off, existing, life)
                else:
                    records.delete_restore_record(room_key, result.target_id)
        return results + applied + unread_applied

    def _leave_alone(self, room_key, light, record, life, standing, unsure):
        """A person changed the light, so this film does not touch it again. Or may have: then it is ``unsure``."""
        if standing == CHANGED:
            self._remember(room_key, light, record["was_off"], record, replace(life, left_alone=True))
        elif not life.left_alone:
            unsure.add(_text(light.get("id")))

    def _pause(self, room_key, room_lights, settings, context, action_id):
        """Raise the lights this film dimmed to the pause level, or to what they were if that is lower.

        Only a light that was just read as on, and that is as the dim left it. One whose original level is
        not known stays dimmed until the full restore.
        """
        now, results, targets, levels, unsure = self.wall(), [], [], {}, set()
        lights.prepare(room_lights)
        for light in room_lights:
            light_id = _text(light.get("id"))
            record, life = self.records.get_restore_record(room_key, light_id), self.records.life(light_id)
            if record is None or life.off_since is not None and restore_life.time_is_up(life, now):
                results.append(lights.skipped_result(light, "no_record"))
                continue
            restore, decision, skipped = record["restore_percent"], None, "restore_pending"
            reading = lights.StateReading.failed()
            # Neither: it was dimmed without a read, or not at all, and its restore is still on its way.
            if record["was_off"]:
                decision, skipped = ("dim_skipped_off", "was_off"), "light_off"
            elif record["was_off"] is False and life.restoring_since is None and not life.guessed:
                reading = lights.read_state(light)
                standing = restore_life.standing(record, life, reading, now)
                if standing == OFF:
                    self._remember(room_key, light, record["was_off"], record, restore_life.seen(life, OFF, now))
                    decision, skipped = ("dim_skipped_off", "turned_off"), "light_off"
                elif standing in (CHANGED, UNSURE, UNREAD):
                    self._leave_alone(room_key, light, record, life, standing, unsure)
                    if standing != UNREAD:
                        decision, skipped = ("skipped_manual_change", "brightness_changed"), "manual_change"
                else:
                    levels[light_id] = level = min(settings["pause"], restore)
                    self._remember(room_key, light, record["was_off"], {**record, "dim_percent": level},
                                   restore_life.commanded(record, restore_life.seen(life, standing, now), reading, now))
                    decision, skipped = ("dim_kept_original", "record_exists"), None
                    targets.append(light)
            if decision:
                self._decide(context, room_key, light, "dim", action_id, *decision,
                             {**settings, "dim": levels.get(light_id, record["dim_percent"])}, restore, reading.brightness)
            if skipped:
                results.append(lights.skipped_result(light, skipped))
        applied = lights.apply_action("dim", targets, levels) if targets else []
        if targets:
            self.records.set_commanded(levels, self.wall())
        self._settle(room_key, unsure, dimmed=room_lights)
        return results + applied if isinstance(applied, list) else None

    def _settle(self, room_key, unsure, last_wait=0, dimmed=None):
        """Look at a dimmed room again once its lights have settled; see ``_look_again``.

        ``dimmed``: the lights that a dim or a pause has just decided about, which starts the waits anew. Without
        it, a look asks to be made again, and may be older than a dim that has asked for one since: that one's
        time stands. Either way the lights that somebody else waits for are kept.
        """
        with self._lock:
            if room_key in self.pending_rooms:
                due, wait, waiting = self._settling.get(room_key, (None, 0, frozenset()))
                if due is None or dimmed is not None:
                    wait = restore_life.next_wait(last_wait)
                    due = self.clock() + wait
                decided = {_text(light.get("id")) for light in dimmed or ()}
                self._settling[room_key] = due, wait, waiting - decided | frozenset(unsure)

    def _look_again(self, room_key, last_wait, unsure, context):
        """Some time after a dim in a room with a pause level: what did its lights make of it?

        A light that shows the new level will be believed when it shows an older one later: a person chose
        it. One that a person changed is left alone from now on. An ``unsure`` one that turns out to be as
        an earlier dim left it had only been slow, and gets the level it did not get then.
        """
        try:
            with self._lock:
                if room_key not in self.pending_rooms:  # its film ended
                    return
                paused, settings = room_key in self._paused, dict(self.registry.settings_for(room_key))
            now, late, waiting, room_lights = self.wall(), [], set(), self._lights_snapshot(room_key)
            again = False
            lights.prepare(room_lights)
            for light in room_lights:
                light_id = _text(light.get("id"))
                record, life = self.records.get_restore_record(room_key, light_id), self.records.life(light_id)
                if (not record or record["was_off"] or life.left_alone or life.restoring_since is not None
                        or not life.before and light_id not in unsure):
                    continue
                standing = UNREAD
                if not life.unsettled(now):
                    reading = lights.read_state(light)
                    standing = restore_life.standing(record, life, reading, now)
                if standing == UNREAD:
                    again = True
                    waiting |= {light_id} & unsure
                elif standing == CHANGED:
                    self._leave_alone(room_key, light, record, life, standing, waiting)
                elif standing == DIMMED and light_id in unsure:
                    late.append(light)
                elif standing == DIMMED:
                    settled = restore_life.arrived(record, life, reading)
                    if settled != life:
                        self._remember(room_key, light, record["was_off"], record, settled)
            if again:
                self._settle(room_key, waiting, last_wait)
            if late and "pause" in settings:
                action, action_id = "pause" if paused else "dim", audit.correlation_id()
                _record_queued(context, room_key, "dim", action_id, late, settings[action])
                results = (self._pause(room_key, late, settings, context, action_id) if paused else
                           self._dim(room_key, late, settings, context, action_id, resumes=True))
                self._report(context, room_key, "dim", action_id, results)
        except Exception:
            logger.error("reason=dispatcher_action_failed operation=look_again")
            self._settle(room_key, unsure, last_wait)

    def _remember(self, room_key, light, was_off, record, life):
        self.records.put_restore_record(
            room_key, _text(light.get("id")), was_off, record["restore_percent"], record["dim_percent"], light=light,
            restore_kelvin=record.get("restore_kelvin"), dim_kelvin=record.get("dim_kelvin"), life=life)

    def _restore(self, room_key, room_lights, settings, context, action_id, retry=False):
        """Put each recorded light back unless it was off, or changed by hand while dimmed.

        A record ends here only when a reading shows its light back, or changed by a person, or when it is
        too old (app.restore_life); until then the sweep looks again. With ``retry`` this is that second look: it
        takes the lights it is given, and reports only those it sends a command to.

        Lights recorded under the room that a reload has since taken out of it are restored too. One whose
        new room is playing waits until that room's play ends.
        """
        now, postponed = self.wall(), []
        if not retry:
            listed, playing = {light.get("id") for light in room_lights}, self._lights_playing()
            moved = [light for light in self.records.recorded_lights().get(room_key, ()) if light["id"] not in listed]
            room_lights = [*room_lights, *(light for light in moved if light["id"] not in playing)]
            # Wanted from now on, so the sweep does it if that room never does.
            postponed = [(light, self.records.get_restore_record(room_key, light["id"]),
                          replace(self.records.life(light["id"]), restoring_since=now))
                         for light in moved if light["id"] in playing]
        lights.prepare(room_lights)
        looks = [self._look(room_key, light, retry, now) for light in room_lights]
        known = [look for look in looks if look.record]
        # Only now: a failure while looking changes no record.
        for light, record, life in [*postponed, *((look.light, look.record, look.life) for look in known if look.store)]:
            self._remember(room_key, light, record["was_off"], record, life)
        sends = [look for look in known if look.send]
        if retry and sends:
            _record_queued(context, room_key, "restore", action_id, [look.light for look in sends], None)
        for look in known:
            if look.send or not retry:
                record = look.record
                self._decide(context, room_key, look.light, "restore", action_id, look.decision, look.reason,
                             {**settings, "dim": look.dim}, record["restore_percent"], look.reading.brightness,
                             dim_kelvin=record.get("dim_kelvin"), restore_kelvin=record.get("restore_kelvin"),
                             observed_kelvin=look.reading.kelvin)
        applied = self._send_restores(sends)
        if sends:
            self._confirm(room_key, sends, applied or [])
        for look in known:
            if look.ends:
                self.records.delete_restore_record(room_key, look.light_id)
        self._schedule_retries(known, [light["id"] for light, *_ in postponed], retry)
        if applied is None:
            return None
        skipped = [lights.skipped_result(look.light, look.skipped) for look in looks if not look.send]
        return applied if retry else skipped + applied

    def _look(self, room_key, light, retry, now):
        """Read one light and decide what its restore does. Sends nothing and changes nothing."""
        light_id = _text(light.get("id"))
        record, life = self.records.get_restore_record(room_key, light_id), self.records.life(light_id)
        if record is None:
            return _Look(light, light_id, skipped="no_record")
        look = _Look(light, light_id, record, life, dim=record["dim_percent"])
        if not record["was_off"]:
            look.reading = lights.read_state(light)
            look.standing = restore_life.standing(record, life, look.reading, now)
        standing, first, stored = look.standing, life.restoring_since is None, life
        life = restore_life.seen(life, standing, now)
        look.colour = record.get("restore_kelvin") is not None and (
            standing in (UNREAD, LATE) or restore_life.colour_is_ours(record, life, look.reading))
        look.decision, look.reason, look.send, look.skipped = {
            None: ("skipped_was_off", "was_off", False, "light_off"),
            # Not known to be on: the brightness command alone, and only until one was delivered.
            UNREAD: ("restore_without_read", "state_unknown" if record["was_off"] is None else "read_failed",
                     (first or life.undelivered) and not life.left_alone, "restore_pending"),
            OFF: ("skipped_manual_change", "turned_off", False, "manual_change"),
            BACK: ("restored", "already_back", False, "already_back"),
            DIMMED: ("restored", "within_tolerance", True, None),
            LATE: ("restored", "reported_late", not retry or life.undelivered, "restore_pending"),
            UNSURE: ("skipped_manual_change", "brightness_changed", False, "manual_change"),
            # The brightness picked by hand stays, the warm colour does not.
            CHANGED: ("restored" if look.colour else "skipped_manual_change", "brightness_changed", look.colour,
                      "manual_change"),
        }[standing]
        # Too soon after a command, a hub may show what it was told and not what the light did.
        look.ends = not look.send and (standing in (None, CHANGED) or standing == BACK and not life.unsettled(now)
                                       or standing == OFF and life.seen_back)
        if not look.ends and standing in (OFF, DIMMED, CHANGED, UNREAD) and restore_life.time_is_up(stored, now):
            self._look_at_old(look, room_key, stored, retry)
        if look.send and retry and standing == DIMMED and life.restore_sent:
            look.pause = max(life.commanded_at + self._retries.get(light_id, (0, 0))[1] - now, 0)
            look.send = not look.pause
        look.store = not look.ends and (look.send or first or life != stored)
        since = now if first else life.restoring_since
        look.untouched = look.life = replace(life, restoring_since=since)
        if look.send:
            if standing == CHANGED:
                level = look.reading.brightness
                look.record = record = {**record, "restore_percent": level, "dim_percent": level}
            look.life = replace(restore_life.commanded(record, life, look.reading, now, since), left_alone=False)
        return look

    def _look_at_old(self, look, room_key, life, retry):
        """The record's time is up: one last restore for a light that is as the dim left it, then it ends."""
        if look.standing == UNREAD:  # the hub may have started with us, so it gets some minutes to answer
            wait = self._retries.get(look.light_id, (0, 0))[1] if retry else 0
            if wait < restore_life.RETRY_MAX_SECONDS:
                return
        elif look.standing == DIMMED and life.off_since is None and not (retry and restore_life.last_restore_sent(life)):
            return
        if look.standing == DIMMED and life.off_since is not None:  # somebody switched it on again since
            look.decision, look.reason, look.skipped = "skipped_manual_change", "turned_off", "manual_change"
        elif look.standing == CHANGED:
            look.decision, look.colour = "skipped_manual_change", False
        else:
            logger.warning("room=%s reason=restore_gave_up id=%s state=%s", room_key, look.light_id, look.standing)
        look.ends, look.send = True, False

    @staticmethod
    def _send_restores(sends):
        """The commands for these looks; None when the backend reports nothing. Only a light just read as on
        gets ``turn``: any other may be off."""
        levels = {look.light_id: look.record["restore_percent"] for look in sends}
        kelvins = {look.light_id: look.record["restore_kelvin"] for look in sends if look.colour}
        on = [look.light for look in sends if look.standing != UNREAD]
        blind = [look.light for look in sends if look.standing == UNREAD]
        applied = lights.apply_action("restore", on, levels, **_colours(kelvins)) if on else []
        blind_applied = lights.apply_action("restore", blind, levels, turn_on=False) if blind else []
        return applied + blind_applied if isinstance(applied, list) and isinstance(blind_applied, list) else None

    def _confirm(self, room_key, sends, applied):
        """Store how the commands went, and which lights show it. That ends no record: a later look does."""
        now, results = self.wall(), {result.target_id: result for result in applied}
        failed = {light_id for light_id, result in results.items() if result.outcome == "failed"
                  or result.outcome == "skipped" and result.reason not in NOTHING_TO_DELIVER}
        self.records.set_commanded([look.light_id for look in sends], now, failed)
        for look in sends:
            look.failed = look.light_id in failed
            reason = results[look.light_id].reason if look.light_id in results else None
            if reason == "brightness_only_unsupported":  # not commanded after all (hass)
                self._remember(room_key, look.light, look.record["was_off"], look.record, look.untouched)
            elif reason == "unsupported_brand":  # never dimmed either, so there is nothing to wait for
                look.ends = True
            elif look.standing in (DIMMED, CHANGED):  # it showed the dim, so showing the original is news
                if restore_life.standing(look.record, look.life, lights.read_state(look.light), now) == BACK:
                    self._remember(room_key, look.light, look.record["was_off"], look.record,
                                   replace(look.life, commanded_at=now, undelivered=look.failed, seen_back=True))

    def _schedule_retries(self, known, postponed, retry):
        """Look again at every light whose record did not end: soon after a command that may have arrived, ever
        later while reads or commands fail. The commands themselves come ever later in both cases."""
        with self._lock:
            now = self.clock()
            for look in known:
                _, wait = self._retries.pop(look.light_id, (now, 0))
                if look.pause:
                    self._retries[look.light_id] = now + look.pause, wait
                elif not look.ends:
                    failing = look.send or look.standing == UNREAD
                    wait = restore_life.next_wait(wait if retry else 0) if failing else 0
                    soon = not wait or look.send and not look.failed
                    self._retries[look.light_id] = now + (restore_life.RETRY_SECONDS if soon else wait), wait
            self._retries.update((light_id, (now, 0)) for light_id in postponed)

    def apply(self, room_key: str, action: str, room_lights=None, audit_context=None, action_id=None, settings=None,
              automation_source=None, sun=None, resumes=False):
        """Run one light action on the calling thread (the queue's worker, in service).

        With a ``sun`` that is up, the room does not dim, and a dim that an earlier play left is undone.
        """
        action_id = action_id or audit.correlation_id()
        settings = settings or {"dim": DEFAULT_DIM_PERCENT, "restore": DEFAULT_RESTORE_PERCENT}
        try:
            # Also check at execution: a queued automation must yield to playback that
            # started while an earlier light command was still running.
            if automation_source is not None and self._occupied(room_key):
                _summary(audit_context, "skipped", "own_playback_active", room_key, action, action_id)
                return
            if room_lights is None:
                room_lights = self.registry.lights_for(room_key)
            if sun and action != "restore" and sun.up():
                self._stay_light(room_key, action, room_lights, audit_context, action_id, settings)
                return
            if action in ("dim", "pause", "restore"):
                self.records.set_automation_owner(room_key, automation_source if action == "dim" else None,
                                                  **({"paused": (self.wall(), settings["pause_limit"])}
                                                     if action == "pause" else {}))
            if action == "dim":
                results = self._dim(room_key, room_lights, settings, audit_context, action_id, resumes)
            elif action == "pause":
                results = self._pause(room_key, room_lights, settings, audit_context, action_id)
            elif action == "restore":
                results = self._restore(room_key, room_lights, settings, audit_context, action_id)
            else:
                results = lights.apply_action(action, room_lights)
            if action == "restore":
                self._failures.pop(("room", room_key), None)
            logger.info("room=%s action=%s lights=%d", room_key, action, len(room_lights))
        except Exception:
            if action == "restore":
                self._try_again(room_key)
            logger.error("reason=dispatcher_action_failed operation=apply action=%s", lights.diagnostic_action(action))
            _summary(audit_context, "failed", "dispatcher_error", room_key, _request(action), action_id)
            return
        if not isinstance(results, list):
            results = None  # a backend that reports nothing proves nothing
        self._report(audit_context, room_key, _request(action), action_id, results)
        self.metrics.dispatch_actions.labels(room=room_key, action=action).inc()

    def _stay_light(self, room_key, action, room_lights, context, action_id, settings):
        """The sun is up: no dim and no pause level. What an earlier dim has left is put back."""
        undo = room_key in self.records.recorded_lights()
        logger.info("room=%s reason=sun_up", room_key)
        _summary(context, "skipped", "all_skipped", room_key, "dim", action_id)
        if undo:
            action_id = audit.correlation_id()
            _record_queued(context, room_key, "restore", action_id, room_lights, None)
            self.apply(room_key, "restore", room_lights, context, action_id, settings)
        elif action == "dim":  # the room's own play takes it over from an automation, also without a dim
            self.records.set_automation_owner(room_key, None)
