"""One rule for the life of a restore record (#218).

A record ends when its light is known to be back, or when a person has changed the light, and not
before. Only a reading ends one: no command, whatever it returned, and no failed read does. A light is
switched on by no command: ``turn`` is sent only to a light that was just read as on.

``standing`` is the one place that says what a reading means. A play, a stop and the sweep all ask it.
"""
from dataclasses import dataclass

# A light further than this many percentage points from the dim level was changed by hand.
MANUAL_CHANGE_TOLERANCE_PERCENT = 5
# The same for colour temperature; bulbs round it to their own steps.
MANUAL_CHANGE_TOLERANCE_KELVIN = 150

# For this long after a command a light, or its hub, may still report what it was before it.
SETTLE_SECONDS = 30
# A light that is not back is looked at again after RETRY_SECONDS. While its commands or reads fail, each
# wait is twice the last one, up to RETRY_MAX_SECONDS.
RETRY_SECONDS = 30
RETRY_MAX_SECONDS = 15 * 60
# After this long the service gives up, with a log line.
RESTORE_LIMIT_SECONDS = 24 * 60 * 60

UNREAD = "unread"
OFF = "off"
BACK = "back"        # it shows what it was before the dim
DIMMED = "dimmed"    # it shows what the dim set
LATE = "late"        # it may still show what it was before the last command
UNSURE = "unsure"    # neither, but too soon to tell a person's change from a light still fading
CHANGED = "changed"  # a person changed it


@dataclass(frozen=True)
class Life:
    """Where a record is in its life. Times are wall-clock seconds, so they hold across a restart."""

    restoring_since: float | None = None  # None: dimmed. Else a restore is wanted and not yet seen
    restore_sent: bool = False  # the last command was that restore, and not a dim
    commanded_at: float | None = None
    undelivered: bool = False  # the last restore command is known to have failed
    # (percent, kelvin) states from before the last command: the light may report them until it has settled,
    # and stays in one of them if the command never arrived. (None, None): it could not be read then.
    before: tuple = ()

    def unsettled(self, now):
        return self.commanded_at is not None and 0 <= now - self.commanded_at < SETTLE_SECONDS


def _target(record, life):
    """What the last command set."""
    kind = "restore" if life.restore_sent else "dim"
    return record[f"{kind}_percent"], record.get(f"{kind}_kelvin")


def commanded(record, life, reading, now, restoring_since=None):
    """The record's life after a command sent now to a light that showed ``reading``.

    ``record`` and ``life`` are what they were before the command, or None and Life() for a first dim.
    """
    before = []
    if record and not (reading.ok and (not life.unsettled(now) or _arrived(record, life, reading))):
        before = [*life.before, _target(record, life)]
    if not reading.ok:
        before.append((None, None))
    elif not record or standing(record, life, reading, now) != UNSURE:  # else perhaps a person's, so not ours
        before.append((reading.brightness, reading.kelvin))
    return Life(restoring_since, restoring_since is not None, now, False, tuple(dict.fromkeys(before)))


def _arrived(record, life, reading):
    """The light shows what the last command set, so it reports nothing older any more."""
    level, _ = _target(record, life)
    return (abs(level - reading.brightness) <= MANUAL_CHANGE_TOLERANCE_PERCENT
            and not _may_be_late(record, life, reading))


def _near(value, other, tolerance):
    return value is not None and other is not None and abs(value - other) <= tolerance


def colour_is_ours(record, life, reading):
    """The light shows the colour temperature a dim set, and not one picked by hand."""
    original = record.get("restore_kelvin")
    if original is None:
        return False
    set_by_us = [record["dim_kelvin"], *(kelvin for _, kelvin in life.before
                                         if not _near(kelvin, original, MANUAL_CHANGE_TOLERANCE_KELVIN))]
    return any(_near(reading.kelvin, kelvin, MANUAL_CHANGE_TOLERANCE_KELVIN) for kelvin in set_by_us)


def _shows_a_dim(record, life, reading):
    """At the dim level, or still at that of an earlier dim, because the last command did not arrive."""
    original = record["restore_percent"]
    levels = [record["dim_percent"], *(level for level, _ in life.before
                                       if not _near(level, original, MANUAL_CHANGE_TOLERANCE_PERCENT))]
    return any(_near(reading.brightness, level, MANUAL_CHANGE_TOLERANCE_PERCENT) for level in levels)


def _may_be_late(record, life, reading):
    """It shows a state from before the last command, and shows that at least as well as what was commanded."""
    target, _ = _target(record, life)
    tolerance = min(MANUAL_CHANGE_TOLERANCE_PERCENT, abs(target - reading.brightness))
    return any(level is None or _near(reading.brightness, level, tolerance) and (
        None in (kelvin, reading.kelvin) or _near(reading.kelvin, kelvin, MANUAL_CHANGE_TOLERANCE_KELVIN))
        for level, kelvin in life.before)


def _shows_original(record, life, reading):
    level, dim, restore = reading.brightness, record["dim_percent"], record["restore_percent"]
    if colour_is_ours(record, life, reading) and (
            abs(reading.kelvin - record["dim_kelvin"]) < abs(reading.kelvin - record["restore_kelvin"])):
        return False
    if abs(level - restore) > MANUAL_CHANGE_TOLERANCE_PERCENT:
        return False
    if abs(level - restore) < abs(level - dim):
        return True
    # Two levels too close to tell apart: the colour says it, or else that the restore was delivered.
    return abs(restore - dim) <= MANUAL_CHANGE_TOLERANCE_PERCENT and (
        life.restore_sent and not life.undelivered
        or _near(reading.kelvin, record.get("restore_kelvin"), MANUAL_CHANGE_TOLERANCE_KELVIN))


def standing(record, life, reading, now):
    """What ``reading`` says about a recorded light that was not off before the dim."""
    if not reading.ok:
        return UNREAD
    if not reading.on:
        return OFF
    unsettled = life.unsettled(now)
    late = unsettled and _may_be_late(record, life, reading)
    if life.restoring_since is not None and _shows_original(record, life, reading):
        return LATE if late else BACK
    if _shows_a_dim(record, life, reading):
        return LATE if late and life.restoring_since is not None else DIMMED
    if late:
        return LATE
    return UNSURE if unsettled else CHANGED


def next_wait(last):
    """How long to wait for the next try, after one that failed. ``last`` is the wait before it, or 0."""
    return min(max(2 * last, RETRY_SECONDS), RETRY_MAX_SECONDS)
