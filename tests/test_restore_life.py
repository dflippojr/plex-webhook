"""The life of a restore record (#218): it ends when the light is known to be back, or a person changed it.

A synthetic house behind the fake light backend: lamps that report late, miss commands or cannot be
read, and a clock the test moves. No device, no socket.
"""
import dataclasses
import logging
import sqlite3

import pytest

from app import lights
from conftest import drain, payload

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
        self.reported, self.report_at = (on, level, kelvin), 0.0
        self.lag, self.miss, self.unreadable, self.refuses = 0.0, False, False, False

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
        if not lamp.miss:
            if turn_on and not lamp.on:
                self.switched_on.append(light["id"])
                lamp.on = True
            lamp.level, lamp.kelvin = brightness, kelvin or lamp.kelvin
            lamp.report_at = self.now + lamp.lag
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
def start(house, rooms_file, make_service, settings):
    """Start the service on ``text``; calling it again is a restart. Its clocks are the house's."""
    def start(text=None, **changes):
        if text is not None:
            rooms_file.write_text(text, encoding="utf-8")
        service = make_service(dataclasses.replace(settings, **changes))
        playback = service.playback
        shift = playback.clock() - house.now
        playback.clock = playback.wall = lambda: house.now
        playback._due = {room: (when - shift, full) for room, (when, full) in getattr(playback, "_due", {}).items()}
        settle(service)
        return service
    return start


def settle(service):
    for _ in range(3):  # an action may queue another
        drain(service)


def send(service, event, player="Player A", media="movie"):
    body = payload(event, player)
    body["Metadata"]["type"] = media
    service.playback.handle_event(body)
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
