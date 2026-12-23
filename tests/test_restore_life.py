"""The life of a restore record (#218): it ends when the light is known to be back, or a person changed it.

A synthetic house behind the fake light backend: lamps that report late, miss commands or cannot be
read, and a clock the test moves. No device, no socket.
"""
import dataclasses
import functools
import logging
import os
import random
import sqlite3
import threading
from contextlib import closing

import pytest

from app import audit, lights
from app import service as service_module
from app.db import RestoreRecords
from app.restore_life import Life
from app.dispatcher import PlaybackState
from conftest import drain, payload
from conftest import records as audited
from test_hass import hub  # noqa: F401 (hub is a fixture)

HOUR = 3600
DEN = "rooms:\n  den:\n    plex_clients: [{title: Player A}]\n    lights: [{brand: hass, id: light.a}]\n"
AUTOMATED = """
rooms:
  den: {plex_clients: [{title: Player A}], lights: []}
  hall: {plex_clients: [{title: Player B}], lights: [{brand: hass, id: light.a}]}
automations:
  - {trigger: {room: den, event: dim}, target_room: hall, action: 40}
"""


class Lamp:
    """What a lamp is, what it reports, and what goes wrong with it."""

    def __init__(self, level=80, on=True, kelvin=None):
        self.level, self.on, self.kelvin = level, on, kelvin
        self.reported, self.report_at, self.commanded_at = (on, level, kelvin), 0.0, 0.0
        self.lag, self.unreadable = 0.0, False
        self.miss = False  # a command fails and does nothing
        self.lost = False  # a command is accepted and does nothing
        self.refuses = False  # a command works and is reported as failed
        self.echo = 0.0  # for this long the hub shows a lost command as done

    def by_hand(self, **changes):
        """A person's change is reported at once; only our commands' effects report late."""
        for name, value in changes.items():
            setattr(self, name, value)
        self.reported, self.report_at = (self.on, self.level, self.kelvin), 0.0


class House:
    """The controller for every brand, and the clock. ``switched_on`` lists each off lamp a command lit."""

    def __init__(self):
        self.lamps, self.now, self.commands, self.switched_on = {}, 1_000_000.0, [], []

    def read_state(self, light, timeout):
        lamp = self.lamps[light["id"]]
        if lamp.unreadable:
            return lights.StateReading.failed()
        if self.now >= lamp.report_at:
            lamp.reported = (lamp.on, lamp.level, lamp.kelvin)
        on, level, kelvin = lamp.reported
        return lights.StateReading(True, on, level if on else None, "hub", kelvin if on else None)

    def apply(self, action, light, brightness=None, turn_on=True, kelvin=None):
        lamp = self.lamps[light["id"]]
        if not turn_on and light["brand"] == "hass":
            return lights.skipped_result(light, "brightness_only_unsupported")
        self.commands.append((action, light["id"], brightness))
        lamp.commanded_at = self.now
        if not lamp.miss and not lamp.lost:
            if turn_on and not lamp.on:
                self.switched_on.append(light["id"])
                lamp.on = True
            lamp.level, lamp.kelvin = brightness, kelvin or lamp.kelvin
            lamp.report_at = self.now + lamp.lag
        elif lamp.lost and lamp.echo:
            lamp.reported, lamp.report_at = (True, brightness, kelvin or lamp.kelvin), self.now + lamp.echo
        if lamp.miss or lamp.refuses:
            return lights._fallback_result(light["brand"], light, "failed", "request_failed")
        return lights.LightResult(light["brand"], light["id"], "hub", "environment",
                                  "request_accepted_by_transport", "hub_accepted")


@pytest.fixture
def house(monkeypatch):
    house = House()
    for brand in ("hass", "govee"):
        monkeypatch.setitem(lights._controllers, brand, house)
    monkeypatch.setattr(lights, "prepare", lambda room_lights: None)
    house.lamps["light.a"] = Lamp()
    return house


@pytest.fixture
def start(house, rooms_file, make_service, settings, monkeypatch):
    """Start the service on ``text``; calling it again is a restart. Its clocks are the house's."""
    monkeypatch.setattr(service_module, "PlaybackState", functools.partial(
        PlaybackState, clock=lambda: house.now, wall=lambda: house.now))

    def start(text=None, **changes):
        if text is not None:
            rooms_file.write_text(text, encoding="utf-8")
        service = make_service(dataclasses.replace(settings, **changes))
        settle(service)
        return service
    return start


def settle(service):
    for _ in range(3):  # an action may queue another
        drain(service)


def send(service, event, player="Player A", media="movie", **metadata):
    body = payload(event, player)
    body["Metadata"].update(type=media, **metadata)
    service.playback.handle_event(body, service.light_audit_context(audit.correlation_id(), None))
    settle(service)


def later(service, house, seconds):
    """Time passes, with the 30 s sweep the service runs."""
    end = house.now + seconds
    while house.now < end:
        house.now = min(end, house.now + 30)
        service.expire_idle_players()
        settle(service)


def reload(service, rooms_file, text):
    rooms_file.write_text(text, encoding="utf-8")
    service.registry.reload()
    service.playback.init_room_gauges()
    settle(service)


def records(service):
    return service.records.recorded_lights()


# --- 1. a failed command ---------------------------------------------------------


def test_a_restore_that_did_not_arrive_is_tried_again(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    assert lamp.level == 20 and records(service)
    lamp.miss = False
    later(service, house, 10 * 60)
    assert lamp.level == 80, "lamp left dimmed"
    assert not records(service)


def test_a_play_before_the_retry_keeps_the_original(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    lamp.miss = False
    send(service, "media.play")
    send(service, "media.stop")
    assert lamp.level == 80, "came back at the wrong level"


# --- 2. the hub's state lags behind the command -------------------------------------


def test_a_quick_stop_after_a_play_still_restores(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    lamp.lag = 5
    send(service, "media.play")
    house.now += 1
    send(service, "media.stop")  # still reads 80
    later(service, house, 60)
    assert lamp.level == 80, "lamp left dimmed"
    assert not records(service)


def test_a_play_right_after_a_stop_keeps_the_original(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    lamp.lag = 5
    send(service, "media.play")
    house.now += 60
    send(service, "media.stop")
    house.now += 1
    send(service, "media.play")  # still reads 20
    house.now += 60
    send(service, "media.stop")
    assert lamp.level == 80, "came back at the wrong level"


# --- 3. a restart in the middle of a play --------------------------------------------


@pytest.mark.parametrize("then", [None, "track"])
def test_a_room_dimmed_before_a_restart_expires_without_a_stop(house, start, then):
    text = DEN.replace("    lights:", "    dim_media_types: [movie]\n    lights:")
    send(start(text), "media.play")
    service = start()
    if then:
        send(service, "media.play", media=then)  # filtered: it dims nothing and is no stop
    later(service, house, 7 * HOUR)
    assert house.lamps["light.a"].level == 80, "lamp left dimmed"


# --- 4. groups -------------------------------------------------------------------------


@pytest.mark.parametrize("attributes", [{"entity_id": ["light.a", "light.b"]}, {"is_hue_group": True}])
@pytest.mark.parametrize("state", ["on", "off"])
def test_a_group_is_refused_with_a_clear_message(attributes, state, caplog):
    body = {"state": state, "attributes": {"brightness": 128, **attributes}}
    reading = lights.HassController._reading(body, "light.group")
    assert (reading.ok, reading.reason) == (False, "group_unsupported")
    assert "reason=group_unsupported" in caplog.text and "single lamps" in caplog.text


# --- 5. a failed read at the restore -------------------------------------------------------


@pytest.mark.parametrize("brand", ["hass", "govee"])
def test_a_lamp_switched_off_by_hand_stays_off_when_the_read_at_the_stop_fails(house, start, brand):
    service, lamp = start(DEN.replace("hass", brand)), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(on=False)
    lamp.unreadable = True
    send(service, "media.stop")
    later(service, house, 10 * 60)
    lamp.unreadable = False
    later(service, house, HOUR)
    assert not lamp.on and house.switched_on == [], "restore switched an off lamp on"


def test_two_failed_reads_after_a_restart_do_not_switch_on_a_lamp_that_was_switched_off(house, start):
    """The record still says on, since that is the last anyone saw of the lamp."""
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    lamp.by_hand(on=False)
    service = start()  # a restart
    lamp.unreadable = True
    send(service, "media.play")
    assert service.records.get_restore_record("den", "light.a")["was_off"] is False
    send(service, "media.stop")
    later(service, house, 10 * 60)
    assert not lamp.on and house.switched_on == [], "restore switched an off lamp on"
    assert records(service), "the record is kept for a retry"
    lamp.unreadable = False
    later(service, house, HOUR)
    assert not lamp.on and house.switched_on == []
    lamp.by_hand(on=True)
    later(service, house, 60)
    assert lamp.level == 80 and not records(service)


def test_a_lamp_that_could_not_be_read_at_the_stop_is_restored_later(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.unreadable = True
    send(service, "media.stop")
    lamp.unreadable = False
    later(service, house, 10 * 60)
    assert lamp.level == 80 and not records(service)


# --- 6. the smaller ones -----------------------------------------------------------------------


def test_a_lamp_already_at_the_dim_level_stays_there(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    lamp.by_hand(level=20)
    send(service, "media.play")
    send(service, "media.stop")
    assert lamp.level == 20, "came back at 100%"


def test_a_lamp_switched_off_during_the_play_is_not_dim_when_it_comes_on_again(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(on=False)
    send(service, "media.stop")
    later(service, house, 2 * HOUR)
    assert not lamp.on
    lamp.by_hand(on=True)  # a lamp remembers its last level
    later(service, house, 60)
    assert lamp.level == 80, "lamp left dimmed"


def test_a_database_error_during_a_restore_is_tried_again(house, start, monkeypatch):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    with monkeypatch.context() as patch:
        def locked(*_):
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(service.records, "get_restore_record", locked)
        send(service, "media.stop")
    later(service, house, 10 * 60)
    assert lamp.level == 80, "lamp left dimmed"


def test_a_player_that_moves_to_another_room_does_not_leave_the_old_one_dimmed(house, start, rooms_file):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    reload(service, rooms_file, DEN.replace("Player A", "Player B") + (
        "  attic:\n    plex_clients: [{title: Player A}]\n    lights: []\n"))
    later(service, house, 60)
    assert lamp.level == 80, "lamp left dimmed"


# --- a person's change wins, and retries end ------------------------------------------------------


def test_a_persons_change_wins_over_a_retry(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    lamp.miss = False
    house.now += 20
    lamp.by_hand(level=50)
    later(service, house, HOUR)
    assert lamp.level == 50 and not records(service)


@pytest.mark.parametrize("trouble", ["miss", "unreadable"])
def test_retries_end_with_a_log_line(house, start, caplog, trouble):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    setattr(lamp, trouble, True)
    send(service, "media.stop")
    caplog.set_level(logging.WARNING)
    tried = len(house.commands)
    later(service, house, 25 * HOUR)
    assert "reason=restore_gave_up" in caplog.text and not records(service)
    assert len(house.commands) - tried < 150
    house.commands.clear()
    later(service, house, HOUR)
    assert house.commands == []



def test_a_brightness_picked_right_after_the_dim_stays(house, start):
    """Too soon to tell it from a light still fading, so it is looked at once more before it is believed."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(level=50)
    send(service, "media.stop")
    assert lamp.level == 50 and records(service)
    later(service, house, 60)
    assert lamp.level == 50 and not records(service)


def test_a_light_that_was_still_fading_at_the_stop_is_restored(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    lamp.lag = 5
    send(service, "media.play")
    lamp.reported, lamp.report_at = (True, 55, None), house.now + 5  # on its way from 80 to 20
    send(service, "media.stop")
    later(service, house, 90)
    assert lamp.level == 80 and not records(service)


def test_a_second_dim_that_fails_does_not_make_the_first_one_a_persons_change(house, start):
    service, lamp = start(AUTOMATED), house.lamps["light.a"]
    send(service, "media.play")  # its automation dims the hall to 40
    house.now += 60
    lamp.miss = True
    send(service, "media.play", "Player B")  # the hall's own play wants 20
    house.now += 60
    lamp.miss = False
    send(service, "media.stop", "Player B")
    assert lamp.level == 80
    later(service, house, 60)
    assert lamp.level == 80 and not records(service)


# --- rooms that nobody stops ---------------------------------------------------------------------


def test_a_room_dimmed_by_an_automation_waits_for_the_room_that_triggered_it(house, start):
    lamp = house.lamps["light.a"]
    send(start(AUTOMATED), "media.play")
    service = start()  # a restart
    later(service, house, HOUR)
    send(service, "media.play")
    later(service, house, 5.5 * HOUR)  # the hall's own expiry would be due, but the film still runs
    assert lamp.level == 40
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_target_whose_source_never_plays_again_expires_too(house, start):
    send(start(AUTOMATED), "media.play")
    service = start()
    later(service, house, 7 * HOUR)
    assert house.lamps["light.a"].level == 80 and not records(service)
    assert service.records.automation_owners() == {}


def test_a_play_that_overtakes_the_expiry_keeps_the_room_dimmed(house, start):
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    service, release = start(), threading.Event()
    service.queue.submit(release.wait, 10)
    house.now += 7 * HOUR
    service.expire_idle_players()
    service.playback.handle_event(payload("media.play", "Player A"))
    release.set()
    settle(service)
    assert lamp.level == 20
    send(service, "media.stop")
    assert lamp.level == 80


def test_an_expiry_leaves_a_room_to_the_playing_room_that_dimmed_it_last(house, start):
    lamp = house.lamps["light.a"]
    send(start(AUTOMATED), "media.play", "Player B")  # the hall's own play
    service = start()  # a restart: the hall gets an expiry
    later(service, house, 4 * HOUR)
    send(service, "media.play", "Player A")  # the den's film dims the hall too
    later(service, house, 3 * HOUR)
    assert lamp.level == 40
    send(service, "media.stop", "Player A")
    assert lamp.level == 80
    later(service, house, 60)
    assert lamp.level == 80 and not records(service)


def test_a_person_who_picks_the_next_dim_level_keeps_it(house, start):
    service, lamp = start(AUTOMATED), house.lamps["light.a"]
    send(service, "media.play")  # its automation dims the hall to 40
    house.now += 60
    lamp.by_hand(level=20)  # which is what the hall's own play dims to
    send(service, "media.play", "Player B")
    send(service, "media.stop", "Player B")
    assert lamp.level == 20 and not records(service)


# --- an old record: the clock starts once, and its end is the same for every record --------------------


def test_a_lamp_switched_off_in_a_film_is_not_raised_days_later(house, start):
    """Every play and stop looks at the record again; none of them starts its clock again."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(on=False)
    send(service, "media.stop")
    for _ in range(3):
        house.now += 8 * HOUR
        send(service, "media.play")
        house.now += 2 * HOUR
        send(service, "media.stop")
    lamp.by_hand(on=True)  # a scene, at what happens to be the dim level
    later(service, house, 5 * 60)
    assert lamp.level == 20 and not records(service)


@pytest.mark.parametrize("hours, level", [(11, 80), (13, 20)])
def test_a_lamp_that_is_off_gets_its_level_back_for_twelve_hours(house, start, hours, level):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(on=False)
    send(service, "media.stop")
    later(service, house, hours * HOUR)
    lamp.by_hand(on=True)
    later(service, house, 5 * 60)
    assert lamp.level == level and not records(service)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_lamp_that_was_seen_off_is_left_alone_after_a_long_downtime(house, start, stopped):
    """Somebody switched it on since, so it is not as the dim left it, even at the dim level."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.by_hand(on=False)
    send(service, "media.stop")
    if not stopped:
        send(service, "media.play")  # its record is that of a dimmed lamp again
    lamp.by_hand(on=True)
    house.now += 60 * HOUR
    service = start()
    later(service, house, 7 * HOUR)
    assert lamp.level == 20 and not records(service)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_lamp_that_is_still_dimmed_after_a_long_downtime_is_restored(house, start, stopped):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    if stopped:
        lamp.miss = True
        send(service, "media.stop")
        lamp.miss = False
    house.now += 60 * HOUR
    service = start()
    later(service, house, 5 * 60)
    assert lamp.level == 80, "lamp left dimmed"
    assert not records(service)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_level_a_person_set_during_a_long_downtime_stays(house, start, stopped):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    if stopped:
        lamp.miss = True
        send(service, "media.stop")
        lamp.miss = False
    lamp.by_hand(level=50)
    house.now += 60 * HOUR
    service = start()
    later(service, house, 7 * HOUR)
    assert lamp.level == 50 and not records(service)


def test_a_hub_that_starts_after_the_service_does_not_end_an_old_record_unread(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    house.now += 60 * HOUR
    lamp.unreadable = True
    service = start()
    later(service, house, 5 * 60)
    lamp.unreadable = False
    later(service, house, 15 * 60)
    assert lamp.level == 80 and not records(service)


@pytest.mark.parametrize("trouble, sent", [("miss", 1), ("lost", 1), ("unreadable", 0)])
def test_an_old_record_ends_after_one_last_restore(house, start, caplog, trouble, sent):
    send(start(DEN), "media.play")
    house.now += 60 * HOUR
    setattr(house.lamps["light.a"], trouble, True)
    house.commands.clear()
    service = start()
    later(service, house, HOUR)
    assert len(house.commands) == sent and not records(service)
    assert "reason=restore_gave_up" in caplog.text


@pytest.mark.parametrize("was_off, level", [(0, 80), (1, 20)])
def test_a_record_from_an_earlier_release_is_as_old_as_its_row(house, start, settings, was_off, level):
    lamp = house.lamps["light.a"]
    start(DEN)
    with closing(sqlite3.connect(settings.db_path)) as conn, conn:
        conn.execute("INSERT INTO light_restore_records VALUES ('den', 'light.a', ?, 80, 20, '1970-01-02T00:00:00+00:00')",
                     (was_off,))
    lamp.by_hand(level=20)
    service = start()
    assert service.records.dim_times() == {"den": 86400}
    assert service.records.life("light.a") == Life(dimmed_at=86400, off_since=86400 if was_off else None)
    later(service, house, 90)
    assert lamp.level == level and not records(service)


def test_a_play_on_an_old_record_keeps_the_original_of_a_lamp_that_is_still_dimmed(house, start):
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    house.now += 60 * HOUR
    service = start()
    send(service, "media.play")
    house.now += 2 * HOUR
    send(service, "media.stop")
    later(service, house, 60)
    assert lamp.level == 80 and not records(service)


@pytest.mark.parametrize("off_at", ["dim", "restart"])
def test_a_play_on_an_old_record_takes_the_lamp_as_it_is_now(house, start, off_at):
    lamp = house.lamps["light.a"]
    lamp.by_hand(on=off_at != "dim")
    service = start(DEN)
    send(service, "media.play")
    lamp.by_hand(on=False)
    house.now += 60 * HOUR
    service = start()
    if off_at == "restart":  # seen off by a play, days after the dim: nothing to go back to
        send(service, "media.play")
        assert service.records.get_restore_record("den", "light.a")["was_off"] is True
        send(service, "media.stop")
    lamp.by_hand(on=True, level=60)
    send(service, "media.play")
    assert lamp.level == 20
    send(service, "media.stop")
    later(service, house, 60)
    assert lamp.level == 60 and not records(service)


def test_plays_do_not_start_the_clock_of_a_lamp_that_never_came_back(house, start, caplog):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    for _ in range(3):
        later(service, house, 7 * HOUR)
        send(service, "media.play")
        assert service.records.get_restore_record("den", "light.a")["restore_percent"] == 80
        send(service, "media.stop")
    assert records(service)
    later(service, house, 4 * HOUR)
    assert "reason=restore_gave_up" in caplog.text and not records(service)


def test_a_lamp_that_was_back_starts_a_new_record(house, start):
    """Its old record never saw it back: the service went down right after the restore."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    send(service, "media.stop")
    house.now += 23 * HOUR
    service = start()
    send(service, "media.play")
    house.now += 2 * HOUR
    lamp.miss = True
    send(service, "media.stop")
    later(service, house, 10 * 60)
    lamp.miss = False
    later(service, house, 15 * 60)
    assert lamp.level == 80 and not records(service)


@pytest.mark.parametrize("next_play", [False, True])
def test_a_lamp_switched_off_right_after_it_was_back_is_not_raised_later(house, start, next_play):
    """It was seen back, so switching it off is a person's change and not the end of a film."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    later(service, house, HOUR)
    send(service, "media.stop")
    house.now += 20
    lamp.by_hand(on=False)
    if next_play:  # before the sweep looks again
        send(service, "media.play")
        assert service.records.get_restore_record("den", "light.a")["was_off"] is True
        send(service, "media.stop")
    later(service, house, 8 * HOUR)
    lamp.by_hand(on=True, level=20)  # a scene
    later(service, house, 5 * 60)
    assert lamp.level == 20, "raised out of a scene"
    assert not records(service)


def test_a_lamp_that_turned_out_to_be_dimmed_still_goes_back_after_it_was_off(house, start):
    """The hub said back at once, but the bulb had missed the command: that sight counts no more."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    later(service, house, 60)
    lamp.lost, lamp.echo = True, 20
    send(service, "media.stop")
    lamp.echo = 0
    later(service, house, 60)
    lamp.by_hand(on=False)
    later(service, house, HOUR)
    lamp.lost = False
    lamp.by_hand(on=True)
    later(service, house, 90)
    assert lamp.level == 80 and not records(service)


def test_a_lamp_dimmed_by_hand_after_a_late_restore_stays_dim(house, start):
    """However long the restore had failed, the lamp is looked at soon after it worked."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    later(service, house, HOUR)
    lamp.miss = False
    while lamp.level == 20:
        later(service, house, 30)
    later(service, house, 60)
    lamp.by_hand(level=20)
    later(service, house, HOUR)
    assert lamp.level == 20 and not records(service)


def test_a_command_that_is_lost_again_and_again_is_sent_ever_later(house, start):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.lost = True
    send(service, "media.stop")
    house.commands.clear()
    later(service, house, 16 * 60)
    assert len(house.commands) == 5  # after 30 s, then 1, 2, 4 and 8 minutes later
    send(service, "media.stop")
    assert len(house.commands) == 6  # a stop does not wait
    lamp.lost = False
    later(service, house, 90)
    assert lamp.level == 80 and not records(service)


# --- a hub that reports a command as done ---------------------------------------------------------------


def test_a_reading_right_after_the_restore_does_not_end_the_record(house, start):
    """The hub shows the new level at once, although the bulb missed the command."""
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    later(service, house, 60)
    lamp.lost, lamp.echo = True, 20
    send(service, "media.stop")
    house.now += 5
    send(service, "media.stop")  # looks again: too early to believe
    assert lamp.level == 20 and records(service)
    lamp.lost = False
    later(service, house, 90)
    assert lamp.level == 80, "lamp left dimmed"
    assert not records(service)


# --- the database at startup ----------------------------------------------------------------------------


def failing(monkeypatch, name):
    def locked(*_, **__):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(RestoreRecords, name, locked)


@pytest.mark.parametrize("broken", ["recorded_lights", "automation_owners", "players"])
def test_a_database_error_at_startup_does_not_lose_the_pending_restores(house, start, monkeypatch, broken):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    lamp.miss = False
    with monkeypatch.context() as patch:
        failing(patch, broken)
        service = start()
    later(service, house, 5 * 60)
    assert lamp.level == 80, "lamp left dimmed"
    assert not records(service)


def test_players_that_cannot_be_loaded_do_not_hold_back_the_restores(house, start, monkeypatch):
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    failing(monkeypatch, "players")
    service = start()
    send(service, "media.stop")
    assert lamp.level == 80
    later(service, house, 60)
    assert not records(service)


@pytest.mark.parametrize("event", ["media.stop", "media.play"])
def test_an_event_before_the_records_could_be_loaded_is_not_lost(house, start, monkeypatch, event):
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    with monkeypatch.context() as patch:
        failing(patch, "automation_owners")
        service = start()
    send(service, event)
    assert lamp.level == (80 if event == "media.stop" else 20)
    later(service, house, HOUR)
    assert lamp.level == (80 if event == "media.stop" else 20)
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_room_renamed_before_a_start_with_a_database_error_is_still_recognized(house, start, monkeypatch):
    lamp = house.lamps["light.a"]
    send(start(DEN), "media.play")
    with monkeypatch.context() as patch:
        failing(patch, "players")
        service = start(DEN.replace("den:", "studio:"))
    later(service, house, 5 * 60)
    assert lamp.level == 20 and service.records.rooms_with_restore_records() == {"studio"}
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_stop_in_a_renamed_room_before_the_players_could_be_loaded_is_not_lost(house, start, monkeypatch):
    send(start(DEN), "media.play")
    with monkeypatch.context() as patch:
        failing(patch, "players")
        service = start(DEN.replace("den:", "studio:"))
    send(service, "media.stop")
    assert house.lamps["light.a"].level == 80


def test_a_file_from_an_earlier_build_without_the_players_table_is_completed(house, start, settings):
    send(start(DEN), "media.play")
    with closing(sqlite3.connect(settings.db_path)) as conn, conn:
        conn.execute("DROP TABLE room_players")
        conn.execute("PRAGMA user_version = 6")
    service = start()
    assert list(service.records.players()) == ["den"]
    send(service, "media.stop")
    assert house.lamps["light.a"].level == 80


# --- restarts and the expiry -----------------------------------------------------------------------------


@pytest.mark.parametrize("renamed", [False, True])
def test_restarts_do_not_start_the_expiry_again(house, start, renamed):
    lamp = house.lamps["light.a"]
    service = start(DEN)
    send(service, "media.play")
    for room in ("studio", "den"):
        later(service, house, 2.5 * HOUR)
        service = start(DEN.replace("den:", f"{room}:") if renamed else None)
    assert lamp.level == 20
    later(service, house, 1.25 * HOUR)
    assert lamp.level == 80, "lamp left dimmed"


def test_a_restart_in_an_ordinary_film_leaves_the_lights_dimmed(house, start):
    """A play knows the film's length, a restart does not: a short idle period would end the film's dim."""
    lamp = house.lamps["light.a"]
    service = start("playback_idle_minutes: 60\n" + DEN)
    send(service, "media.play", duration=2 * HOUR * 1000)
    later(service, house, 61 * 60)
    assert lamp.level == 20  # the film's length holds until the restart
    service = start()
    later(service, house, 2 * HOUR)
    assert lamp.level == 20, "lights up in the film"
    later(service, house, HOUR)
    assert lamp.level == 80 and not records(service)


# --- the service's own trouble ---------------------------------------------------------------------


def test_a_restore_that_a_full_queue_dropped_is_run_later(house, start):
    service, started, release = start(DEN), threading.Event(), threading.Event()
    send(service, "media.play")
    service.queue.submit(lambda: (started.set(), release.wait(10)))
    assert started.wait(10)  # else the full queue drops this one, and the stop runs
    limit, service.queue.limit = service.queue.limit, 1
    service.playback.handle_event(payload("media.stop", "Player A"))
    for _ in range(2):
        service.queue.submit(lambda: None)
    service.queue.limit = limit
    release.set()
    settle(service)
    assert house.lamps["light.a"].level == 20
    later(service, house, 120)
    assert house.lamps["light.a"].level == 80 and not records(service)


@pytest.mark.parametrize("broken", ["set_automation_owner", "automation_targets", "recorded_lights"])
def test_a_database_that_stays_broken_is_given_up_on_with_a_log_line(house, start, monkeypatch, caplog, broken):
    service = start(AUTOMATED)
    send(service, "media.play")
    caplog.set_level(logging.WARNING)
    with monkeypatch.context() as patch:
        def locked(*_, **__):
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(service.records, broken, locked)
        send(service, "media.stop")
        later(service, house, 25 * HOUR)
    assert "reason=restore_gave_up" in caplog.text
    for player in ("Player A", "Player B"):  # but a stop still tries
        send(service, "media.stop", player)
    assert house.lamps["light.a"].level == 80
    later(service, house, 60)
    assert house.lamps["light.a"].level == 80 and not records(service)


def test_a_rename_that_the_database_refuses_still_ends_in_a_restore(house, start, rooms_file, monkeypatch):
    service = start(DEN)
    send(service, "media.play")
    with monkeypatch.context() as patch:
        def locked(*_):
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(service.records, "move_room", locked)
        reload(service, rooms_file, DEN.replace("den:", "studio:"))
    later(service, house, 60)
    assert house.lamps["light.a"].level == 20  # the film still runs
    send(service, "media.stop")
    assert house.lamps["light.a"].level == 80
    later(service, house, 60)
    assert house.lamps["light.a"].level == 80 and not records(service)


def test_a_backend_that_reports_nothing_ends_no_record_unseen(house, start, monkeypatch):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    with monkeypatch.context() as patch:
        patch.setattr(lights, "apply_action", lambda *_, **__: None)
        send(service, "media.stop")
    assert lamp.level == 20 and records(service)
    later(service, house, 90)
    assert lamp.level == 80 and not records(service)


def test_a_failed_batch_of_dim_automations_dims_nothing_and_stops_nothing(house, start, monkeypatch, caplog):
    service = start(AUTOMATED)
    with monkeypatch.context() as patch:
        def broken(*_, **__):
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(service.playback, "_automation_action", broken)
        send(service, "media.play")
    assert "operation=automation" in caplog.text
    send(service, "media.stop")
    assert house.lamps["light.a"].level == 80 and house.commands == []


def test_a_retry_is_audited_for_the_sweep_that_ran_it(house, start, settings):
    service, lamp = start(DEN), house.lamps["light.a"]
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    lamp.miss = False
    later(service, house, 90)
    retried = [r for r in audited(settings.db_path) if r.get("detail", {}).get("on_behalf_of", {}).get("kind") == "playback_expiry"]
    assert [(r["action"], r["outcome"]) for r in retried] == [
        ("light.action_queued", "queued"), ("light.decision", "restored"),
        ("light.result", "request_accepted_by_transport"), ("light.action_summary", "completed_unverified")]


def test_a_group_is_neither_dimmed_nor_recorded(house, start, settings, hub):  # noqa: F811
    group = {"state": "on", "attributes": {"brightness": 128, "entity_id": ["light.x", "light.y"]}}
    hub.states["light.group"] = 200, group
    refused = lights.HassController().read_state({"brand": "hass", "id": "light.group"}, 1.5)
    assert (refused.ok, refused.reason) == (False, "group_unsupported")
    house.read_state = lambda light, timeout: refused
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.stop")
    assert house.commands == [] and not records(service)
    assert ("skipped", "group_unsupported") in [
        (r["outcome"], r["reason_code"]) for r in audited(settings.db_path) if r["action"] == "light.result"]


# --- all of it at random ------------------------------------------------------------------------------

HOUSE = """
rooms:
  {den}:
    dim_color_temp_kelvin: 2200
    plex_clients: [{{title: {den_player}}}]
    lights: [{{brand: hass, id: light.a}}{b_in_den}]
{hall}{automations}
"""
HALL = "  hall:\n    plex_clients: [{title: PLAYER}]\n    lights: [{brand: hass, id: light.c}B_IN_HALL]\n"
LIGHT_B = ", {brand: govee, id: light.b}"


def layout(rng):
    """A rooms file: den or renamed, light.b in either room, hall there or not, the players swapped or not."""
    den, b_home, swapped = rng.choice(["den", "den", "studio"]), rng.choice(["den", "hall"]), rng.random() < 0.2
    with_hall = b_home == "hall" or rng.random() < 0.8
    hall = HALL.replace("PLAYER", "Player A" if swapped else "Player B").replace(
        "B_IN_HALL", LIGHT_B if b_home == "hall" else "")
    rule = f"automations:\n  - {{trigger: {{room: {den}, event: dim}}, target_room: hall, action: 40}}"
    return HOUSE.format(den=den, den_player="Player B" if swapped else "Player A",
                        b_in_den=LIGHT_B if b_home == "den" else "", hall=hall if with_hall else "",
                        automations=rule if with_hall and rng.random() < 0.7 else "")


class Evening:
    """Random plays, stops, reloads, restarts, late states, lost commands and people, on one house."""

    def __init__(self, seed, house, start, rooms_file, **settings):
        self.rng, self.house, self.start, self.rooms_file = random.Random(seed), house, start, rooms_file
        self.settings, self.log, self.with_database_trouble = settings, [], seed % 2
        self.outlived, self.switched, self.given_up = False, set(), set()
        house.lamps.clear()
        for name in "abc":
            level = self.rng.choice([80, 90, 63, 20, 23, 10])
            house.lamps[f"light.{name}"] = Lamp(level, self.rng.random() < 0.75, 4000 if name == "a" else None)
        # The levels a lamp may end at: more than one only where nobody can know what a person wanted.
        self.wanted = {light_id: {lamp.level} for light_id, lamp in house.lamps.items()}
        self.service = start(layout(self.rng), **settings)

    def run(self, steps=40):
        steps_by_weight = [(self.play, 6), (self.stop, 5), (self.wait, 8), (self.person, 5), (self.trouble, 6),
                           (self.database_trouble, 2 * self.with_database_trouble), (self.reload, 1), (self.restart, 1),
                           (self.outage, 0.7)]
        for step in self.rng.choices(*zip(*steps_by_weight), k=steps):
            step()

    def play(self):
        self.say("play", self.rng.choice(["Player A", "Player B"]))
        send(self.service, "media.play", self.log[-1][1])

    def stop(self):
        self.say("stop", self.rng.choice(["Player A", "Player B"]))
        send(self.service, "media.stop", self.log[-1][1])

    def wait(self):
        self.say("wait", self.rng.choice([1, 5, 10, 25, 40, 120, 600]))
        later(self.service, self.house, self.log[-1][1])

    def person(self):
        light_id = self.rng.choice(sorted(self.house.lamps))
        lamp, level = self.house.lamps[light_id], self.rng.choice([50, 57, 70])
        if not lamp.on or self.rng.random() < 0.4:
            self.say("switch", light_id, not lamp.on)
            self.switched.add(light_id)
            self.may_be_given_up(light_id)
            lamp.by_hand(on=not lamp.on)
            return
        self.say("set", light_id, level)
        # Right after a command nobody can tell a person's change from a late or fading light. A light that
        # takes the brightness alone is also restored without a read.
        known = self.house.now - lamp.commanded_at >= 30 and light_id != "light.b"
        lamp.by_hand(level=level)
        self.wanted[light_id] = {level} if known else self.wanted[light_id] | {level}

    def trouble(self):
        light_id = self.rng.choice(sorted(self.house.lamps))
        lamp, kind = self.house.lamps[light_id], self.rng.choice(["lag", "miss", "lost", "refuses", "unreadable"])
        setattr(lamp, kind, self.rng.choice([5, 20]) if kind == "lag" and not lamp.lag else not getattr(lamp, kind))
        self.say(kind, light_id, getattr(lamp, kind))
        self.may_be_given_up(light_id)
        if kind == "unreadable" and light_id == "light.b":
            self.wanted[light_id] = self.wanted[light_id] | {100}  # dimmed unread: the room's fallback

    def database_trouble(self):
        """Half of the restore-record calls fail during the next play, stop, wait or reload."""
        connect, step = self.service.records._connect, self.rng.choice([self.play, self.stop, self.wait, self.reload])
        self.say("database trouble")
        for light_id in self.house.lamps:
            self.may_be_given_up(light_id)

        def unreliable():
            if self.rng.random() < 0.5:
                raise sqlite3.OperationalError("database is locked")
            return connect()

        self.service.records._connect = unreliable
        try:
            step()
        finally:
            self.service.records._connect = connect
        for light_id, lamp in self.house.lamps.items():
            lamp.commanded_at = self.house.now  # the service may have noted a command that it then never sent
            if lamp.unreadable:  # dimmed or not, its record may say the room's fallback
                self.wanted[light_id] = self.wanted[light_id] | {100}

    def reload(self):
        self.say("reload", layout(self.rng))
        reload(self.service, self.rooms_file, self.log[-1][1])

    def restart(self):
        self.say("restart")
        self.service.stop()
        self.service = self.start(**self.settings)

    def outage(self):
        """The service is down for hours or days. A lamp that is well and still dimmed is restored after it."""
        hours = self.rng.choice([1, 13, 30, 60])
        self.say("outage", hours)
        self.service.stop()
        self.house.now += hours * HOUR
        self.outlived = self.outlived or hours > 1
        for light_id, lamp in self.house.lamps.items():
            if light_id in self.switched or any((lamp.lag, lamp.miss, lamp.lost, lamp.refuses, lamp.unreadable)):
                self.may_be_given_up(light_id)
        self.service = self.start(**self.settings)

    def may_be_given_up(self, light_id):
        """Its record may be too old by now to wait for it, so it may end as a dim left it."""
        if self.outlived:
            self.given_up.add(light_id)

    def say(self, *what):
        self.log.append(what)

    def end(self):
        """No more trouble, the last stops, and time for every expiry and retry; then all lamps go on."""
        for lamp in self.house.lamps.values():
            lamp.lag, lamp.miss, lamp.lost, lamp.refuses, lamp.unreadable = 0, False, False, False, False
        for player in ("Player A", "Player B"):
            send(self.service, "media.stop", player)
        later(self.service, self.house, 7 * HOUR)
        for lamp in self.house.lamps.values():
            if not lamp.on:
                lamp.by_hand(on=True)
        later(self.service, self.house, 90)

    def story(self):
        return "\n".join(map(str, self.log))


SEEDS = range(int(os.environ.get("RESTORE_LIFE_SEED", 0)),
              int(os.environ.get("RESTORE_LIFE_SEED", 0)) + int(os.environ.get("RESTORE_LIFE_RUNS", 40)))


@pytest.mark.parametrize("seed", SEEDS)
def test_no_off_light_comes_on_and_every_light_is_back(house, start, rooms_file, seed):
    evening = Evening(seed, house, start, rooms_file)
    evening.run()
    evening.end()
    assert house.switched_on == [], evening.story()
    for light_id, lamp in house.lamps.items():
        if light_id in evening.given_up:
            evening.wanted[light_id] = evening.wanted[light_id] | {20, 40}
        assert min(abs(lamp.level - level) for level in evening.wanted[light_id]) <= 5, (
            f"{light_id} is at {lamp.level}, not {evening.wanted[light_id]}\n{evening.story()}")
    assert house.lamps["light.a"].kelvin == 4000 or "light.a" in evening.given_up, evening.story()
    assert not records(evening.service), evening.story()
    assert evening.service.metrics.audit_failures._value.get() == 0


@pytest.mark.parametrize("seed", range(5))
def test_a_dry_run_of_a_random_evening_sends_nothing(house, start, rooms_file, seed):
    evening = Evening(seed, house, start, rooms_file, light_dry_run=True)
    evening.run()
    evening.end()
    assert house.commands == [] and not records(evening.service), evening.story()
