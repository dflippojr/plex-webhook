"""What a light was before we touched it: one memory for re-dims (#210), failed reads (#211) and reloads (#212).

Fake light backend only (LIGHT_BACKEND=fake): synthetic rooms, no device, no socket.
"""
import dataclasses

import pytest

from app import lights
from conftest import drain, payload

TWO_ROOMS = """
rooms:
  room_a:
    plex_clients: [{title: Player A}]
    lights: [{brand: govee, id: lamp-a}]
  room_b:
    plex_clients: [{title: Player B}]
    lights: [{brand: govee, id: lamp-b}]
automations:
  - {trigger: {room: room_a, event: dim}, target_room: room_b, action: 30}
"""
ONE_ROOM = "rooms:\n  {key}:\n    plex_clients: [{{title: Player A}}]\n    lights: [{lights}]\n"
LAMP_A, LAMP_B = "{brand: govee, id: lamp-a}", "{brand: govee, id: lamp-b}"


def one_room(key="den", *configured):
    return ONE_ROOM.format(key=key, lights=", ".join(configured or (LAMP_A,)))


@pytest.fixture
def start(rooms_file, make_service, settings):
    """Start a service on ``text``; calling it again is a restart on the same database."""
    def start(text=None):
        if text is not None:
            rooms_file.write_text(text, encoding="utf-8")
        states = dict(lights._fake_controller._states) if lights._fake_controller else {}
        service = make_service(dataclasses.replace(settings, light_backend="fake"))
        lights._fake_controller._states.update(states)  # the lamps outlive the service
        return service
    return start


def send(service, event, player="Player A"):
    service.playback.handle_event(payload(event, player))
    drain(service)


def reload(service, rooms_file, text):
    """What POST /rooms/reload does."""
    rooms_file.write_text(text, encoding="utf-8")
    service.registry.reload()
    service.playback.init_room_gauges()
    drain(service)


def lamp(light_id, brand="govee"):
    return lights._fake_controller._states.get((brand, light_id), (True, 100))


def set_lamp(light_id, on, brightness, brand="govee"):
    lights._fake_controller._states[(brand, light_id)] = (on, brightness)


def commands(light_id):
    return [(c["action"], c["brightness"], c["turn_on"]) for c in lights._fake_controller.commands
            if c["id"] == light_id]


@pytest.fixture
def unreadable(monkeypatch):
    """Make every read fail until the returned function is called with False."""
    real = lights.FakeController.read_state

    def switch(failing=True):
        monkeypatch.setattr(lights.FakeController, "read_state",
                            (lambda self, light, timeout: lights.StateReading.failed()) if failing else real)
    return switch


# --- #210: a re-dim never switches on a lamp that was switched off by hand ---------


def test_redim_by_the_rooms_own_playback_keeps_a_hand_switched_off_lamp_off(start):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    assert lamp("lamp-b") == (True, 30)
    set_lamp("lamp-b", False, 30)  # switched off by hand
    send(service, "media.play", "Player B")
    assert lamp("lamp-b")[0] is False, "dim switched an off lamp on"


def test_redim_after_a_restart_keeps_a_hand_switched_off_lamp_off(start):
    service = start(one_room())
    send(service, "media.play")
    service.stop()
    set_lamp("lamp-a", False, 20)
    service = start()
    send(service, "media.play")
    assert lamp("lamp-a")[0] is False, "dim switched an off lamp on"
    assert all(not turn_on for _, _, turn_on in commands("lamp-a"))


def test_redim_of_an_unreadable_lamp_sends_brightness_only(start, unreadable):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    set_lamp("lamp-b", False, 30)
    unreadable()
    send(service, "media.play", "Player B")
    assert commands("lamp-b")[-1] == ("dim", 20, False)
    assert lamp("lamp-b")[0] is False


# --- #211: a lamp whose state was never known is not switched on by a restore ------


def test_unreadable_off_lamp_stays_off_after_restore(start, unreadable):
    service = start(one_room())
    set_lamp("lamp-a", False, 50)
    unreadable()
    send(service, "media.play")
    assert lamp("lamp-a")[0] is False  # the dim was brightness-only (#95)
    send(service, "media.stop")
    assert lamp("lamp-a")[0] is False, "restore switched an off lamp on"


# --- #212: a reload never strands a dimmed lamp ------------------------------------


def test_room_renamed_while_dimmed_is_restored(start, rooms_file):
    service = start(one_room("den"))
    send(service, "media.play")
    reload(service, rooms_file, one_room("theater"))
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100), "lamp left dimmed"
    assert service.records.rooms_with_restore_records() == set()


def test_light_removed_while_dimmed_is_restored(start, rooms_file):
    service = start(one_room("den", LAMP_A, LAMP_B))
    send(service, "media.play")
    reload(service, rooms_file, one_room("den", LAMP_A))
    send(service, "media.stop")
    assert (lamp("lamp-a"), lamp("lamp-b")) == ((True, 100), (True, 100)), "lamp left dimmed"
    assert service.records.rooms_with_restore_records() == set()
