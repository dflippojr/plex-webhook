"""What a light was before we touched it: one memory for re-dims (#210), failed reads (#211) and reloads (#212).

Fake light backend only (LIGHT_BACKEND=fake): synthetic rooms, no device, no socket.
"""
import dataclasses
import sqlite3
import threading

import pytest

from app import lights
from conftest import drain, looked_again, payload, settled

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
def start(rooms_file, make_service, settings, monkeypatch):
    """Start a service on ``text``; calling it again is a restart on the same database."""
    lamps, build = {}, lights.FakeController.__init__

    def with_the_same_lamps(self, *args):
        build(self, *args)
        self._states = lamps  # they outlive the service, and are there before it starts

    monkeypatch.setattr(lights.FakeController, "__init__", with_the_same_lamps)

    def start(text=None):
        if text is not None:
            rooms_file.write_text(text, encoding="utf-8")
        return make_service(dataclasses.replace(settings, light_backend="fake"))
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


def test_a_lamp_switched_off_and_on_again_by_hand_still_gets_its_own_level_back(start):
    """The off lamp keeps its record, so a re-dim in between changes nothing about how it ends."""
    service = start(TWO_ROOMS)
    set_lamp("lamp-b", True, 70)
    send(service, "media.play", "Player A")
    set_lamp("lamp-b", False, 30)
    send(service, "media.play", "Player B")
    set_lamp("lamp-b", True, 30)
    send(service, "media.stop", "Player B")
    assert lamp("lamp-b") == (True, 70)


def test_a_lamp_a_redim_found_off_is_not_switched_on_by_an_unreadable_restore(start, unreadable):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    set_lamp("lamp-b", False, 30)
    send(service, "media.play", "Player B")
    unreadable()
    send(service, "media.stop", "Player B")
    assert lamp("lamp-b")[0] is False


def test_a_redim_that_could_not_be_sent_keeps_the_level_the_lamp_was_left_at(start, unreadable, monkeypatch):
    """A hub light whose read fails gets no command, so its restore must still expect the earlier level."""
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    real = lights.FakeController.apply
    monkeypatch.setattr(lights.FakeController, "apply", lambda self, action, light, brightness=None, turn_on=True: (
        real(self, action, light, brightness) if turn_on
        else lights.skipped_result(light, "brightness_only_unsupported")))
    unreadable()
    send(service, "media.play", "Player B")
    unreadable(False)
    assert lamp("lamp-b") == (True, 30)
    send(service, "media.stop", "Player B")
    assert lamp("lamp-b") == (True, 100)


def test_a_lamp_the_dim_could_not_be_sent_to_is_not_restored(start, unreadable, monkeypatch):
    """It happens to be at the dim level by hand: with nothing sent, there is nothing to put back."""
    service = start(one_room())
    set_lamp("lamp-a", True, 20)
    unreadable()
    with monkeypatch.context() as patch:
        patch.setattr(lights.FakeController, "apply", lambda self, action, light, *_, **__: (
            lights.skipped_result(light, "brightness_only_unsupported")))
        send(service, "media.play")
    unreadable(False)
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 20) and commands("lamp-a") == []


# --- #211: a lamp whose state was never known is not switched on by a restore ------


def test_unreadable_off_lamp_stays_off_after_restore(start, unreadable):
    service = start(one_room())
    set_lamp("lamp-a", False, 50)
    unreadable()
    send(service, "media.play")
    assert lamp("lamp-a")[0] is False  # the dim was brightness-only (#95)
    send(service, "media.stop")
    assert lamp("lamp-a")[0] is False, "restore switched an off lamp on"


def test_unreadable_lamp_that_was_on_gets_its_level_back_by_brightness_alone(start, unreadable):
    service = start(one_room())
    unreadable()
    send(service, "media.play")
    send(service, "media.stop")
    assert commands("lamp-a") == [("dim", 20, False), ("restore", 100, False)]
    assert lamp("lamp-a") == (True, 100)


def test_a_lamp_that_was_seen_on_gets_the_brightness_alone_when_the_restore_read_fails(start, unreadable):
    """It may have been switched off by hand since (#218)."""
    service = start(one_room())
    set_lamp("lamp-a", True, 60)
    send(service, "media.play")
    unreadable()
    send(service, "media.stop")
    assert commands("lamp-a")[-1] == ("restore", 60, False)


def test_a_failed_read_at_a_redim_does_not_forget_that_the_lamp_was_on(start, unreadable, monkeypatch):
    """A hub lamp gets no brightness-only command, so forgetting it was on would strand it dimmed."""
    hub_lamp = "{brand: hass, id: light.synthetic_lamp}"
    service = start(one_room("den", hub_lamp))
    set_lamp("light.synthetic_lamp", True, 70, "hass")
    send(service, "media.play")
    service.stop()
    service = start()
    real = lights.FakeController.apply
    monkeypatch.setattr(lights.FakeController, "apply", lambda self, action, light, brightness=None, turn_on=True: (
        real(self, action, light, brightness) if turn_on
        else lights.skipped_result(light, "brightness_only_unsupported")))
    unreadable()
    send(service, "media.play")
    send(service, "media.stop")
    unreadable(False)
    settled(service.playback)
    send(service, "media.stop")  # nothing is sent to it before it can be read again (#218)
    assert lamp("light.synthetic_lamp", "hass") == (True, 70), "lamp left dimmed"


# --- #212: a reload never strands a dimmed lamp ------------------------------------


def test_room_renamed_while_dimmed_is_restored(start, rooms_file):
    service = start(one_room("den"))
    send(service, "media.play")
    reload(service, rooms_file, one_room("theater"))
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100), "lamp left dimmed"
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_light_removed_while_dimmed_is_restored(start, rooms_file):
    service = start(one_room("den", LAMP_A, LAMP_B))
    send(service, "media.play")
    reload(service, rooms_file, one_room("den", LAMP_A))
    send(service, "media.stop")
    assert (lamp("lamp-a"), lamp("lamp-b")) == ((True, 100), (True, 100)), "lamp left dimmed"
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_a_dim_still_queued_when_the_room_is_renamed_is_restored_too(start, rooms_file):
    service = start(one_room("den"))
    release = threading.Event()
    service.queue.submit(lambda: release.wait(timeout=10))
    try:
        service.playback.handle_event(payload("media.play", "Player A"))
        rooms_file.write_text(one_room("theater"), encoding="utf-8")
        service.registry.reload()
        service.playback.init_room_gauges()
        service.playback.handle_event(payload("media.stop", "Player A"))
    finally:
        release.set()
    drain(service)
    assert commands("lamp-a") == [("dim", 20, True), ("restore", 100, True)]
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_a_renamed_room_that_also_lost_a_light_restores_both(start, rooms_file):
    service = start(one_room("den", LAMP_A, LAMP_B))
    send(service, "media.play")
    reload(service, rooms_file, one_room("theater", LAMP_A))
    send(service, "media.stop")
    assert (lamp("lamp-a"), lamp("lamp-b")) == ((True, 100), (True, 100))


def test_a_renamed_room_keeps_its_playback_and_its_unlisted_player(start, rooms_file):
    """A player matched by title alone, with a uuid the room does not list, still ends its own playback."""
    listed = one_room("den").replace("{title: Player A}", "{title: Player A, uuid: listed}")
    service = start(listed)
    service.playback.handle_event(payload("media.play", "Player A", uuid="replaced-device"))
    reload(service, rooms_file, listed.replace("den:", "theater:"))
    assert list(service.playback.active_clients) == ["theater"]
    service.playback.handle_event(payload("media.stop", "Player A", uuid="replaced-device"))
    drain(service)
    assert lamp("lamp-a") == (True, 100)


def test_a_room_renamed_while_the_service_was_down_is_restored(start):
    service = start(one_room("den"))
    send(service, "media.play")
    service.stop()
    service = start(one_room("theater"))
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100)
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_a_room_removed_while_the_service_was_down_is_restored_at_startup(start):
    service = start(one_room("den"))
    send(service, "media.play")
    service.stop()
    service = start(one_room("den", LAMP_B).replace("Player A", "Player B").replace("den:", "attic:"))
    drain(service)  # the settling, which queues the restore
    drain(service)
    assert lamp("lamp-a") == (True, 100)
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set() and service.playback.pending_rooms == set()


MOVED = """
rooms:
  attic:
    plex_clients: [{title: Player B}]
    lights: [{brand: govee, id: lamp-a}]
"""


def test_a_room_removed_while_the_service_was_down_is_restored_even_if_its_lamp_has_a_new_room(start):
    """The new room has another player, which may not play for days."""
    service = start(one_room("den"))
    send(service, "media.play")
    service.stop()
    service = start(MOVED)
    drain(service)  # the settling, which queues the restore
    drain(service)
    assert lamp("lamp-a") == (True, 100), "lamp left dimmed"
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_a_removed_rooms_lamp_waits_for_the_film_in_its_new_room(start, rooms_file):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")  # its automation dims lamp-b
    only_a = "rooms:\n  room_a:\n    plex_clients: [{title: Player A}]\n    lights: [{brand: govee, id: lamp-b}]\n"
    reload(service, rooms_file, only_a)
    drain(service)
    assert lamp("lamp-b") == (True, 30)  # Player A still plays, and lamp-b is in its room now
    send(service, "media.stop", "Player A")
    assert lamp("lamp-b") == (True, 100)
    looked_again(service)
    assert service.records.rooms_with_restore_records() == set()


def test_a_removed_room_that_is_still_playing_is_restored_when_its_play_expires(start, rooms_file, monkeypatch):
    service = start(one_room("den"))
    send(service, "media.play")
    reload(service, rooms_file, "rooms: {}")
    assert lamp("lamp-a") == (True, 20)  # the film is still on
    now = service.playback.clock()
    monkeypatch.setattr(service.playback, "clock", lambda: now + 24 * 60 * 60)
    service.expire_idle_players()
    drain(service)
    assert lamp("lamp-a") == (True, 100)


def test_an_unusable_rooms_file_at_startup_settles_nothing_until_a_valid_reload(start, rooms_file):
    service = start(one_room("den"))
    send(service, "media.play")
    service.stop()
    service = start("rooms: [broken")
    drain(service)
    assert lamp("lamp-a") == (True, 20) and set(service.records.recorded_lights()) == {"den"}
    reload(service, rooms_file, one_room("den"))
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100)


def test_a_light_moved_to_another_room_while_dimmed_keeps_its_own_level(start, rooms_file):
    service = start(TWO_ROOMS.split("automations")[0])
    set_lamp("lamp-a", True, 70)
    send(service, "media.play", "Player A")
    reload(service, rooms_file, """
rooms:
  room_a: {plex_clients: [{title: Player A}], lights: []}
  room_b: {plex_clients: [{title: Player B}], lights: [{brand: govee, id: lamp-a}]}
""")
    send(service, "media.play", "Player B")
    send(service, "media.stop", "Player A")
    assert lamp("lamp-a") == (True, 20)  # room_b plays, and has the light now
    send(service, "media.stop", "Player B")
    assert lamp("lamp-a") == (True, 70)


def test_an_automation_target_that_is_renamed_is_restored_by_its_source(start, rooms_file):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    reload(service, rooms_file, TWO_ROOMS.replace("room_b", "room_c"))
    assert service.records.automation_targets("room_a") == {"room_c"}
    send(service, "media.stop", "Player A")
    assert lamp("lamp-b") == (True, 100)


def test_a_removed_automation_target_is_restored_by_the_reload(start, rooms_file):
    service = start(TWO_ROOMS)
    send(service, "media.play", "Player A")
    reload(service, rooms_file, TWO_ROOMS.split("  room_b:")[0])
    drain(service)
    assert lamp("lamp-b") == (True, 100) and lamp("lamp-a") == (True, 20)
    assert service.records.automation_targets("room_a") == set()


def test_a_removed_room_that_is_back_and_playing_before_it_is_settled_stays_dimmed(start, rooms_file):
    service = start(one_room("den"))
    send(service, "media.play")
    service.playback.active_clients.clear()  # as after a restart: dimmed, but no player known
    release = threading.Event()
    service.queue.submit(lambda: release.wait(timeout=10))
    try:
        for text in ("rooms: {}", one_room("den")):
            rooms_file.write_text(text, encoding="utf-8")
            service.registry.reload()
            service.playback.init_room_gauges()
        service.playback.handle_event(payload("media.play", "Player A"))
    finally:
        release.set()
    drain(service)
    drain(service)
    assert lamp("lamp-a") == (True, 20)
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100)


def test_reload_survives_unreadable_restore_records(start, rooms_file, monkeypatch, caplog):
    service = start(one_room("den"))
    send(service, "media.play")
    with monkeypatch.context() as patch:
        def locked():
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(service.records, "recorded_lights", locked)
        rooms_file.write_text(one_room("theater"), encoding="utf-8")
        service.registry.reload()
        service.playback.init_room_gauges()
        drain(service)
    assert "reason=restore_records_unavailable operation=reload" in caplog.text
    send(service, "media.stop")
    assert lamp("lamp-a") == (True, 100)


def test_the_restore_of_a_removed_room_is_audited_for_whoever_reloaded(client, rooms_file):
    """Through POST /rooms/reload: the removed automation target's restore names the admin as its cause."""
    from conftest import post, rows

    rooms_file.write_text(TWO_ROOMS, encoding="utf-8")
    assert client.post("/rooms/reload").status_code == 200
    post(client, payload("media.play", "Player A"))
    drain()
    rooms_file.write_text(TWO_ROOMS.split("  room_b:")[0], encoding="utf-8")
    assert client.post("/rooms/reload").status_code == 200
    drain()
    drain()
    [restore] = [r for r in rows(client) if r["action"] == "light.action_queued" and r["detail"]["request"] == "restore"]
    assert restore["target_id"] == "room_b"
    assert restore["detail"]["on_behalf_of"]["kind"] == "admin_token"
