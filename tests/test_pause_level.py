"""A gentler level on pause (#220): dim, pause level, dim, full restore, and nothing left dimmed.

The synthetic house of test_restore_life: fake lamps behind the light controllers and a clock the test
moves. No device, no socket.
"""
import os
import random
import sqlite3
import threading

import pytest

import test_restore_life
from app import lights
from conftest import payload
from conftest import records as audited
from test_restore_life import (HOUR, Evening, Lamp, failing, house, later, records, reload, send, settle,  # noqa: F401
                               start)

MINUTE = 60
DEN = """
rooms:
  den:
    pause_brightness_percent: 50
    plex_clients: [{title: Player A, uuid: listed}]
    lights: [{brand: hass, id: light.a}]
"""
AUTOMATED = """
rooms:
  den:
    pause_brightness_percent: 50
    plex_clients: [{title: Player A}]
    lights: [{brand: hass, id: light.a}]
  hall: {plex_clients: [{title: Player B}], lights: [{brand: hass, id: light.b}]}
  attic: {plex_clients: [{title: Player C}], lights: [{brand: hass, id: light.c}]}
automations:
  - {trigger: {room: den, event: dim}, target_room: hall, action: 40}
  - {trigger: {room: den, event: restore}, target_room: attic, action: 30}
"""


@pytest.fixture
def lamp(house):  # noqa: F811
    house.lamps.update({"light.b": Lamp(), "light.c": Lamp()})
    return house.lamps["light.a"]


def levels(house, light_id="light.a"):  # noqa: F811
    return [level for _, light, level in house.commands if light == light_id]


# --- the sequence -------------------------------------------------------------------------------------


@pytest.mark.parametrize("original, paused", [(80, 50), (50, 50), (35, 35), (23, 23), (20, 20), (10, 10)])
def test_play_pause_resume_stop(house, start, lamp, original, paused):  # noqa: F811
    """The pause level is never above what the light was, also for one that was near or below the dim level."""
    lamp.by_hand(level=original)
    service, seen = start(DEN), []
    for event in ("media.play", "media.pause", "media.resume", "media.pause", "media.resume", "media.stop"):
        send(service, event)
        seen.append(lamp.level)
        later(service, house, 2 * MINUTE)
        assert lamp.level == seen[-1]
    assert seen == [20, paused, 20, paused, 20, original]
    assert not records(service)


def test_a_light_that_was_off_stays_off(house, start, lamp):  # noqa: F811
    lamp.by_hand(on=False)
    service = start(DEN)
    for event in ("media.play", "media.pause", "media.resume", "media.pause", "media.stop"):
        send(service, event)
        later(service, house, MINUTE)
    assert not lamp.on and house.commands == [] and not records(service)


def test_a_room_without_a_pause_level_is_restored_by_a_pause_as_before(house, start, lamp):  # noqa: F811
    service = start(DEN.replace("    pause_brightness_percent: 50\n", ""))
    for event in ("media.play", "media.pause", "media.resume", "media.stop"):
        send(service, event)
    assert levels(house) == [20, 80, 20, 80]


def test_a_dim_colour_stays_warm_in_a_pause_and_goes_back_at_the_stop(house, start, lamp):  # noqa: F811
    lamp.by_hand(kelvin=4000)
    service = start(DEN.replace("    plex", "    dim_color_temp_kelvin: 2200\n    plex", 1))
    seen = []
    for event in ("media.play", "media.pause", "media.resume", "media.pause", "media.stop"):
        send(service, event)
        later(service, house, MINUTE)
        seen.append((lamp.level, lamp.kelvin))
    assert seen == [(20, 2200), (50, 2200), (20, 2200), (50, 2200), (80, 4000)]


# --- the end of a pause ---------------------------------------------------------------------------------


@pytest.mark.parametrize("setting, minutes", [("", 10), ("    pause_limit_minutes: 3\n", 3)])
def test_a_long_pause_ends_in_the_full_restore(house, start, lamp, setting, minutes):  # noqa: F811
    service = start(DEN.replace("    plex", setting + "    plex", 1))
    send(service, "media.play")
    send(service, "media.pause")
    later(service, house, minutes * MINUTE - 30)
    send(service, "media.pause")  # a second one does not start the time again
    assert lamp.level == 50
    later(service, house, MINUTE)
    assert lamp.level == 80
    later(service, house, MINUTE)
    assert not records(service)
    send(service, "media.resume")  # a new film for the lights
    assert lamp.level == 20


@pytest.mark.parametrize("down, more", [(0, 8 * MINUTE + 30), (5 * MINUTE, 3 * MINUTE + 30), (60 * HOUR, MINUTE)])
def test_the_limit_counts_from_the_pause_also_over_restarts(house, start, lamp, down, more):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    later(service, house, MINUTE)
    house.now += down
    service = start()
    if down < HOUR:
        later(service, house, more - MINUTE)
        assert lamp.level == 50
        service = start()
        later(service, house, MINUTE)
        assert lamp.level == 50
    later(service, house, 90)
    assert lamp.level == 80, "lamp left dimmed"
    later(service, house, MINUTE)
    assert not records(service)


def test_a_clock_that_was_set_back_does_not_make_the_pause_longer(house, start, lamp):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    house.now -= 24 * HOUR
    service = start()
    later(service, house, 11 * MINUTE)
    assert lamp.level == 80


@pytest.mark.parametrize("event, level", [("media.pause", 50), ("media.resume", 20), ("media.stop", 80)])
def test_an_event_after_a_restart_in_a_pause(house, start, lamp, event, level):  # noqa: F811
    send(start(DEN), "media.play")
    service = start()
    send(service, "media.pause")  # the restart lost the play, but not that the room is dimmed
    assert lamp.level == 50
    service = start()
    send(service, event)
    assert lamp.level == level
    if event == "media.resume":
        later(service, house, HOUR)  # the pause and its limit are over
        assert lamp.level == 20
        send(service, "media.stop")
    later(service, house, 11 * MINUTE)
    assert lamp.level == 80 and not records(service)


def test_a_restore_at_the_limit_that_does_not_arrive_is_tried_again(house, start, lamp):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    lamp.miss = True
    later(service, house, 11 * MINUTE)
    lamp.miss = False
    later(service, house, 5 * MINUTE)
    assert lamp.level == 80 and not records(service)


@pytest.mark.parametrize("trouble", ["miss", "lost", "unreadable"])
def test_a_pause_that_does_not_reach_the_lamp_still_ends_in_the_restore(house, start, lamp, trouble):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    later(service, house, MINUTE)
    setattr(lamp, trouble, True)
    send(service, "media.pause")
    later(service, house, 2 * MINUTE)
    setattr(lamp, trouble, False)
    assert lamp.level == 20
    send(service, "media.stop")
    assert lamp.level == 80
    later(service, house, MINUTE)
    assert not records(service)


def test_a_database_error_at_the_pause_still_ends_in_the_restore(house, start, lamp, monkeypatch):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    with monkeypatch.context() as patch:
        failing(patch, "life")
        send(service, "media.pause")
        later(service, house, MINUTE)
        later(service, house, 10 * MINUTE)  # and at the limit
    later(service, house, 5 * MINUTE)
    assert lamp.level == 80 and not records(service)


def test_a_pause_before_the_records_could_be_loaded_keeps_its_limit(house, start, lamp, monkeypatch):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    house.now += 5 * MINUTE
    with monkeypatch.context() as patch:
        failing(patch, "automation_owners")
        service = start()
    send(service, "media.pause")
    later(service, house, 9 * MINUTE)
    assert lamp.level == 50
    later(service, house, 2 * MINUTE)
    assert lamp.level == 80


def test_a_restore_that_failed_just_before_a_pause_does_not_shorten_it(house, start, lamp):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    service.playback._try_again("den")  # as a stop does whose restore met a locked database
    later(service, house, 9 * MINUTE)
    assert lamp.level == 50
    later(service, house, 2 * MINUTE)
    assert lamp.level == 80


@pytest.mark.parametrize("renamed", [False, True])
def test_a_late_load_does_not_bring_back_a_pause_that_a_stop_ended(house, start, lamp, monkeypatch, renamed):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    with monkeypatch.context() as patch:
        failing(patch, "automation_owners")
        failing(patch, "players")
        service = start(DEN.replace("den:", "studio:") if renamed else None)
    read = service.records.pauses

    def then_a_stop():
        found = read()
        service.playback.handle_event(payload("media.stop", "Player A"))
        return found
    monkeypatch.setattr(service.records, "pauses", then_a_stop)
    lamp.miss = True  # the stop's restore does not arrive
    later(service, house, 30)
    lamp.miss = False
    assert not service.playback._paused
    later(service, house, 90)
    assert lamp.level == 80, "the retry waits for a film that is over"


# --- a person ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("after", [5, 90])
@pytest.mark.parametrize("change", [{"level": 65}, {"level": 100}, {"level": 5}, {"on": False}])
@pytest.mark.parametrize("then", [["media.stop"], ["media.resume", "media.stop"], [None],
                                  ["media.resume", "media.pause", "media.resume", "media.pause", None]])
def test_a_light_changed_by_hand_in_a_pause_is_left_alone(house, start, lamp, after, change, then):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    later(service, house, after)
    lamp.by_hand(**change)
    house.commands.clear()
    for event in then:
        if event:
            send(service, event)
        later(service, house, 11 * MINUTE if event is None else 5)
    later(service, house, 2 * MINUTE)
    assert house.commands == []
    assert not lamp.on or not records(service)


@pytest.mark.parametrize("restarted", [False, True])
def test_a_light_turned_down_to_the_dim_level_in_a_pause_stays_there(house, start, lamp, restarted):  # noqa: F811
    """Once it was seen at the pause level, the dim level is a person's choice and not a lost command."""
    service = start(DEN)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    if restarted:
        house.now += MINUTE
        service = start()
    later(service, house, MINUTE)
    lamp.by_hand(level=20)
    send(service, "media.resume")
    send(service, "media.stop")
    later(service, house, MINUTE)
    assert lamp.level == 20 and not records(service)


def test_a_light_set_to_the_pause_level_in_the_film_stays_there(house, start, lamp):  # noqa: F811
    service = start(DEN)
    for event in ("media.play", "media.pause", "media.resume"):
        send(service, event)
        later(service, house, MINUTE)
    lamp.by_hand(level=50)
    send(service, "media.stop")
    later(service, house, MINUTE)
    assert lamp.level == 50 and not records(service)


@pytest.mark.parametrize("before", ["the pause", "the resume"])
def test_a_light_changed_before_a_restart_is_still_left_alone_after_it(house, start, lamp, before):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    later(service, house, MINUTE)
    if before == "the resume":
        send(service, "media.pause")
        later(service, house, MINUTE)
    lamp.by_hand(level=65)
    if before == "the pause":
        send(service, "media.pause")
    service = start()
    house.commands.clear()
    send(service, "media.resume")
    lamp.unreadable = True
    send(service, "media.stop")  # nothing is sent blindly either
    later(service, house, MINUTE)
    lamp.unreadable = False
    later(service, house, 5 * MINUTE)
    assert lamp.level == 65 and house.commands == [] and not records(service)


def test_a_govee_light_left_alone_gets_no_blind_command(house, start, lamp):  # noqa: F811
    service = start(DEN.replace("hass", "govee"))
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    later(service, house, MINUTE)
    lamp.by_hand(level=65)
    later(service, house, MINUTE)
    send(service, "media.resume")
    lamp.unreadable = True
    house.commands.clear()
    send(service, "media.pause")
    send(service, "media.resume")
    send(service, "media.stop")
    assert house.commands == []


def test_the_next_film_dims_a_light_that_was_left_alone(house, start, lamp):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    later(service, house, MINUTE)
    lamp.by_hand(level=65)
    send(service, "media.stop")
    send(service, "media.play")
    assert lamp.level == 20
    send(service, "media.stop")
    assert lamp.level == 65


def test_a_brightness_picked_in_a_pause_stays_and_the_warm_colour_goes_back_at_the_stop(house, start, lamp):  # noqa: F811
    lamp.by_hand(kelvin=4000)
    service = start(DEN.replace("    plex", "    dim_color_temp_kelvin: 2200\n    plex", 1))
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    later(service, house, MINUTE)
    lamp.by_hand(level=65)
    send(service, "media.resume")
    assert (lamp.level, lamp.kelvin) == (65, 2200)
    send(service, "media.stop")
    later(service, house, MINUTE)
    assert (lamp.level, lamp.kelvin) == (65, 4000) and not records(service)


def test_a_light_changed_in_the_film_stays_when_the_film_goes_on_after_a_restart(house, start, lamp):  # noqa: F811
    service = start(DEN)
    for event in ("media.play", "media.pause", "media.resume"):
        send(service, event)
        later(service, house, MINUTE)
    lamp.by_hand(level=35)
    service = start()
    send(service, "media.play")
    send(service, "media.stop")
    assert lamp.level == 35


# --- lights that report late, or not at all --------------------------------------------------------------------


def test_a_quick_pause_and_resume_on_a_slow_hub(house, start, lamp):  # noqa: F811
    lamp.lag = 5
    service = start(DEN)
    for event, level in (("media.play", 20), ("media.pause", 50), ("media.resume", 20), ("media.pause", 50)):
        send(service, event)
        assert lamp.level == level
        house.now += 1
    send(service, "media.stop")
    later(service, house, 90)
    assert lamp.level == 80 and not records(service)


@pytest.mark.parametrize("event, before, after", [("media.pause", 20, 50), ("media.resume", 50, 20)])
@pytest.mark.parametrize("why", ["fading", "unreadable"])
def test_a_lamp_that_may_have_been_changed_waits_until_it_is_clear(house, start, lamp, event, before, after, why):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    if event == "media.resume":
        later(service, house, MINUTE)
        send(service, "media.pause")
    if why == "fading":
        lamp.reported, lamp.report_at = (True, 35, None), house.now + 5  # between the two levels
    lamp.unreadable = why == "unreadable"
    send(service, event)
    assert lamp.level == before
    later(service, house, 40)
    lamp.unreadable = False
    later(service, house, 2 * MINUTE)
    assert lamp.level == after
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_look_after_a_pause_that_a_full_queue_dropped_is_made_later(house, start, lamp):  # noqa: F811
    service, started, release = start(DEN), threading.Event(), threading.Event()
    send(service, "media.play")
    lamp.unreadable = True
    send(service, "media.pause")
    lamp.unreadable = False
    house.now += 30
    service.queue.submit(lambda: (started.set(), release.wait(10)))
    assert started.wait(10)
    limit, service.queue.limit = service.queue.limit, 0
    service.expire_idle_players()
    service.queue.limit = limit
    release.set()
    settle(service)
    assert lamp.level == 20
    later(service, house, 2 * MINUTE)
    assert lamp.level == 50


def test_a_light_with_an_unknown_original_level_stays_dimmed_in_a_pause(house, start, lamp):  # noqa: F811
    """Else a pause could make it brighter than it was."""
    lamp.by_hand(level=30)
    lamp.unreadable = True
    service, seen = start(DEN.replace("hass", "govee")), []
    send(service, "media.play")
    lamp.unreadable = False
    for event in ("media.pause", "media.resume", "media.pause", "media.stop"):
        send(service, event)
        later(service, house, MINUTE)
        seen.append(lamp.level)
    assert seen == [20, 20, 20, 100]  # the room's fallback, as ever


def test_a_look_that_comes_after_the_stop_does_nothing(house, start, lamp):  # noqa: F811
    service, release = start(DEN), threading.Event()
    send(service, "media.play")
    lamp.unreadable = True
    send(service, "media.pause")
    lamp.unreadable = False
    house.now += 30
    service.queue.submit(release.wait, 10)
    service.expire_idle_players()  # queues the look
    service.playback.handle_event(payload("media.stop", "Player A"))
    release.set()
    settle(service)
    assert levels(house) == [20, 80]


@pytest.mark.parametrize("event, before, after", [("media.pause", 20, 50), ("media.resume", 50, 20)])
def test_a_look_that_fails_is_made_again(house, start, lamp, monkeypatch, event, before, after):  # noqa: F811
    """One database error must not cost a slow lamp the level it is waiting for."""
    service = start(DEN)
    send(service, "media.play")
    if event == "media.resume":
        later(service, house, MINUTE)
        send(service, "media.pause")
    lamp.reported, lamp.report_at = (True, 35, None), house.now + 5  # between the two levels
    send(service, event)
    with monkeypatch.context() as patch:
        failing(patch, "life")
        later(service, house, 30)
    assert lamp.level == before
    later(service, house, 3 * MINUTE)
    assert lamp.level == after


TWO = DEN.replace("[{brand: hass, id: light.a}]", "[{brand: hass, id: light.a}, {brand: hass, id: light.b}]")


def resume_with_a_look_inside(service, house):  # noqa: F811
    """The look of the pause comes due while the resume dims, so it runs right after that."""
    apply = house.apply

    def once(*args, **kwargs):
        house.apply = apply
        house.now = max(house.now, service.playback._settling["den"][0])
        service.expire_idle_players()
        return apply(*args, **kwargs)
    house.apply = once
    send(service, "media.resume")
    assert house.apply == apply


def test_an_older_look_does_not_forget_the_light_a_resume_waits_for(house, start, lamp):  # noqa: F811
    service = start(TWO)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    lamp.unreadable = True
    resume_with_a_look_inside(service, house)
    lamp.unreadable = False
    assert (lamp.level, house.lamps["light.b"].level) == (50, 20)
    later(service, house, 3 * MINUTE)
    assert lamp.level == 20


def test_an_older_look_does_not_put_off_the_one_a_resume_waits_for(house, start, lamp):  # noqa: F811
    """Looks at a lamp that stays unreadable come ever later, but a resume starts anew."""
    service = start(TWO)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    lamp.unreadable = True
    later(service, house, 7 * MINUTE)
    resume_with_a_look_inside(service, house)
    lamp.unreadable = False
    later(service, house, 2 * MINUTE)
    assert lamp.level == 20


def test_a_look_that_dims_one_light_still_waits_for_the_other(house, start, lamp):  # noqa: F811
    service, other = start(TWO), house.lamps["light.b"]
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    lamp.unreadable = other.unreadable = True
    send(service, "media.resume")
    lamp.unreadable = False
    later(service, house, MINUTE)
    assert (lamp.level, other.level) == (20, 50)
    other.unreadable = False
    later(service, house, 3 * MINUTE)
    assert other.level == 20


def test_a_light_that_a_newer_dim_reached_is_not_waited_for_any_more(house, start, lamp):  # noqa: F811
    service = start(TWO)
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    lamp.unreadable = True
    send(service, "media.resume")
    lamp.unreadable = False
    send(service, "media.pause")
    send(service, "media.resume")
    house.commands.clear()
    later(service, house, 5 * MINUTE)
    assert house.commands == [] and lamp.level == 20


# --- who ends a pause -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("event, uuid, media, level", [
    ("media.stop", "listed", "movie", 80), ("media.stop", None, "movie", 80),
    ("media.stop", "another", "movie", 50),  # another device with the same title
    ("media.play", "listed", "track", 80),  # the player went on to music
    ("media.play", "another", "track", 50), ("media.resume", "listed", "movie", 20),
])
def test_only_the_rooms_player_ends_its_pause(house, start, lamp, event, uuid, media, level):  # noqa: F811
    service = start(DEN.replace("    plex", "    dim_media_types: [movie]\n    plex", 1))
    for each, who, kind in (("media.play", "listed", "movie"), ("media.pause", "listed", "movie"), (event, uuid, media)):
        body = payload(each, "Player A", who)
        body["Metadata"]["type"] = kind
        service.playback.handle_event(body)
        settle(service)
    assert lamp.level == level
    later(service, house, 11 * MINUTE)
    assert lamp.level == (20 if level == 20 else 80)


def test_an_unlisted_player_that_paused_the_film_can_stop_it(house, start, lamp):  # noqa: F811
    service = start(DEN)
    for event in ("media.play", "media.pause", "media.stop"):
        service.playback.handle_event(payload(event, "Player A", "another"))
        settle(service)
    assert levels(house) == [20, 50, 80]


def test_the_worker_never_sees_a_room_between_playing_and_paused(house, start, lamp):  # noqa: F811
    """An event changes both under the lock, so whoever asks waits for the end of it."""
    playback, seen = start(DEN).playback, []
    playback.active_clients["den"] = {"Player A": house.now + HOUR}
    ask = [threading.Thread(target=lambda question=question: seen.append(question("den")))
           for question in (playback._occupied, playback._keeps_dim)]
    with playback._lock:
        playback.active_clients["den"].clear()
        for thread in ask:
            thread.start()
            thread.join(0.1)
        playback._paused["den"] = True
    for thread in ask:
        thread.join(10)
    assert seen == [True, True]


# --- automations -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("end", ["media.stop", None])
@pytest.mark.parametrize("restarted", [False, True])
def test_the_restore_automations_wait_for_the_full_restore(house, start, lamp, end, restarted):  # noqa: F811
    service = start(AUTOMATED)
    send(service, "media.play")
    send(service, "media.pause")
    later(service, house, MINUTE)
    service = start() if restarted else service
    assert [house.lamps[f"light.{name}"].level for name in "abc"] == [50, 40, 80]
    if end:
        send(service, end)
    else:
        later(service, house, 10 * MINUTE)
    assert [house.lamps[f"light.{name}"].level for name in "abc"] == [80, 80, 30]


def test_the_pause_of_a_room_with_no_lights_of_its_own_ends_after_a_restart(house, start, lamp):  # noqa: F811
    text = AUTOMATED.replace("lights: [{brand: hass, id: light.a}]", "lights: []", 1)
    service = start(text)
    send(service, "media.play")
    send(service, "media.pause")
    service = start()
    assert house.lamps["light.b"].level == 40
    later(service, house, 11 * MINUTE)
    assert [house.lamps[f"light.{name}"].level for name in "bc"] == [80, 30]


def test_a_target_changed_by_hand_in_a_pause_is_left_alone(house, start, lamp):  # noqa: F811
    service, hall = start(AUTOMATED), house.lamps["light.b"]
    send(service, "media.play")
    later(service, house, MINUTE)
    send(service, "media.pause")
    hall.by_hand(level=65)
    for event in ("media.resume", "media.stop"):
        send(service, event)
        later(service, house, MINUTE)
        assert hall.level == 65


def test_a_paused_room_is_not_dimmed_by_another_rooms_automation(house, start, lamp):  # noqa: F811
    service = start(AUTOMATED.replace("room: den, event: dim}, target_room: hall", "room: hall, event: dim}, target_room: den"))
    send(service, "media.play")
    send(service, "media.pause")
    send(service, "media.play", "Player B")
    assert lamp.level == 50
    send(service, "media.stop", "Player B")
    later(service, house, 11 * MINUTE)
    assert lamp.level == 80 and "den" not in records(service)


# --- reloads ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, level", [
    (DEN.replace("den:", "studio:"), 50),  # renamed: the pause moves along
    (DEN.replace("    pause_brightness_percent: 50\n", ""), 50),
    ("rooms: {}", 80),
])
@pytest.mark.parametrize("restarted", [False, True])
def test_a_reload_in_a_pause(house, start, rooms_file, lamp, text, level, restarted):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    if restarted:
        service = start(text)
    else:
        reload(service, rooms_file, text)
    later(service, house, 9 * MINUTE)
    assert lamp.level == level
    later(service, house, 2 * MINUTE)
    assert lamp.level == 80, "lamp left dimmed"
    later(service, house, MINUTE)
    assert not records(service)


def test_a_paused_room_that_becomes_a_playing_one_ends_with_that_film(house, start, rooms_file, lamp):  # noqa: F811
    """Its player moves into a room whose own film still plays."""
    two = DEN + "  attic: {plex_clients: [{title: Player C}], lights: []}\n"
    service = start(two)
    for event, player in (("media.play", "Player A"), ("media.pause", "Player A"), ("media.play", "Player C")):
        send(service, event, player)
    reload(service, rooms_file, DEN.replace("den:", "attic:"))
    later(service, house, 11 * MINUTE)
    assert lamp.level == 50
    send(service, "media.stop")
    assert lamp.level == 80


# --- what is stored and reported ------------------------------------------------------------------------------------------


def test_the_pause_is_part_of_the_one_record_and_an_earlier_release_can_read_it(house, start, lamp, settings):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    record = {"was_off": False, "restore_percent": 80, "dim_percent": 50}
    assert service.records.get_restore_record("den", "light.a") == record
    assert service.records.pauses() == {"den": (house.now, 600)}
    assert records(service) == {"den": [{"brand": "hass", "id": "light.a"}]}
    with sqlite3.connect(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM light_restore_records").fetchone() == (1,)
        assert conn.execute("SELECT before FROM light_restore_life").fetchone() == ("[[20, null]]",)
    conn.close()
    send(service, "media.resume")
    assert service.records.pauses() == {}


def test_a_pause_is_audited_as_a_dim_to_its_level(house, start, lamp, settings):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    rows = [row for row in audited(settings.db_path) if row["action"].startswith("light.")][4:]
    assert [(row["action"], row["outcome"], row["reason_code"], row["detail"]["request"]) for row in rows] == [
        ("light.action_queued", "queued", "accepted", "dim"),
        ("light.decision", "dim_kept_original", "record_exists", "dim"),
        ("light.result", "request_accepted_by_transport", "hub_accepted", "dim"),
        ("light.action_summary", "completed_unverified", "all_sent", "dim")]
    assert rows[0]["detail"]["targets"][0]["brightness"] == rows[1]["detail"]["dim_percent"] == 50
    assert service.metrics.audit_failures._value.get() == 0


def test_a_light_the_play_did_not_record_is_not_touched_by_the_pause(house, start, lamp):  # noqa: F811
    lamp.unreadable = True  # a hub light that cannot be read is not dimmed
    service = start(DEN)
    send(service, "media.play")
    lamp.unreadable = False
    send(service, "media.pause")
    assert house.commands == []


def test_a_look_at_a_broken_database_is_logged(house, start, lamp, monkeypatch, caplog):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    send(service, "media.pause")
    with monkeypatch.context() as patch:
        failing(patch, "life")
        later(service, house, MINUTE)
    assert "operation=look_again" in caplog.text
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_backend_that_reports_nothing_at_a_pause(house, start, lamp, monkeypatch):  # noqa: F811
    service = start(DEN)
    send(service, "media.play")
    with monkeypatch.context() as patch:
        patch.setattr(lights, "apply_action", lambda *_, **__: None)
        send(service, "media.pause")
    send(service, "media.stop")
    assert lamp.level == 80


# --- all of it at random -----------------------------------------------------------------------------------------------------


class Film:
    """Random play, pause, resume, stop, hand changes, restarts and waits in one room, with what must hold after each.

    ``mine`` are the lamps a person changed since the film began, and ``by_hand`` how they left them.
    """

    LIMIT = 10 * MINUTE

    def __init__(self, seed, house, start):  # noqa: F811
        self.rng, self.house, self.start, self.log = random.Random(seed), house, start, []
        house.lamps.clear()
        lamps = {f"light.{name}": Lamp(self.rng.choice([100, 80, 63, 50, 40, 23, 20, 10]), self.rng.random() < 0.75)
                 for name in "abc"}
        house.lamps.update(lamps)
        self.original = {light_id: lamp.level if lamp.on else None for light_id, lamp in lamps.items()}
        self.mine, self.by_hand = set(), {}
        self.state, self.paused_at = "stopped", 0.0
        self.service = start(DEN.replace("[{brand: hass, id: light.a}]",
                                         "[" + ", ".join(f"{{brand: hass, id: {light_id}}}" for light_id in lamps) + "]"))

    def run(self, steps=40):
        choices = [(self.play, 3), (self.pause, 5), (self.stop, 2), (self.wait, 7), (self.person, 4), (self.restart, 2)]
        for step in self.rng.choices(*zip(*choices), k=steps):
            step()
            self.check()

    def play(self):
        self.say(self.rng.choice(["media.play", "media.resume"]))
        if self.state == "stopped":
            self.mine.clear()
            self.original = {light_id: lamp.level if lamp.on else None for light_id, lamp in self.house.lamps.items()}
        send(self.service, self.log[-1])
        self.state = "playing"

    def pause(self):
        self.say("media.pause")
        send(self.service, "media.pause")
        if self.state == "playing":
            self.state, self.paused_at = "paused", self.house.now

    def stop(self):
        self.say("media.stop")
        send(self.service, "media.stop")
        self.end_film()

    def end_film(self):
        self.state = "stopped"

    def wait(self):
        self.say("wait", self.rng.choice([1, 10, 40, 120, 400, 700]))
        for _ in range(0, self.log[-1][1], 30):
            later(self.service, self.house, min(self.log[-1][1], 30))
            if self.state == "paused" and self.house.now - self.paused_at >= self.LIMIT:
                self.end_film()

    def restart(self):
        """Mid-pause, mid-film or neither; sometimes the service is down for a while."""
        self.say("restart", self.rng.choice([0, 0, 60, 900]))
        self.service.stop()
        self.house.now += self.log[-1][1]
        self.service = self.start()
        later(self.service, self.house, 30)
        if self.state == "paused" and self.house.now - self.paused_at >= self.LIMIT:
            self.end_film()

    def person(self):
        light_id = self.rng.choice(sorted(self.house.lamps))
        lamp = self.house.lamps[light_id]
        if self.house.now - lamp.commanded_at < 60:  # until it was seen, a lamp at an older level may have missed the command
            later(self.service, self.house, 60)
            if self.state == "paused" and self.house.now - self.paused_at >= self.LIMIT:
                self.end_film()
        if self.rng.random() < 0.25 and lamp.on:
            self.say("switch off", light_id)
            lamp.by_hand(on=False)
        elif lamp.on:
            # Not to the level the service set it to: that is no change.
            same = (lamp.level, self.wanted(light_id))
            self.say("set", light_id, self.rng.choice([
                level for level in (5, 20, 35, 50, 65, 80, 100) if all(abs(level - other) > 5 for other in same)]))
            lamp.by_hand(level=self.log[-1][2])
        else:
            return
        self.mine.add(light_id)
        self.by_hand[light_id] = lamp.on, lamp.level

    def wanted(self, light_id):
        original = self.original[light_id] or 0
        return {"playing": 20, "paused": min(50, original), "stopped": original}[self.state]

    def check(self):
        story = "\n".join(map(str, self.log))
        assert self.house.switched_on == [], story  # 2: an originally off light stays off
        stored = [light["id"] for room in records(self.service).values() for light in room]
        assert len(stored) == len(set(stored)), story  # 4: one record per light
        for light_id, lamp in self.house.lamps.items():
            if light_id in self.mine:  # 3: a person's change stays, whatever follows in this film
                assert (lamp.on, lamp.level) == self.by_hand[light_id], f"{light_id}\n{story}"
            elif self.original[light_id] is None:
                assert not lamp.on, story
            else:
                wanted = self.wanted(light_id)
                assert lamp.level == wanted, f"{self.state}: {light_id} is at {lamp.level}, not {wanted}\n{story}"

    def finish(self):
        """4: no path ends with a light left dimmed, also without a stop."""
        story = "\n".join(map(str, self.log))
        later(self.service, self.house, 7 * HOUR)
        self.end_film()
        self.check()
        for lamp in self.house.lamps.values():
            if not lamp.on:
                lamp.by_hand(on=True, level=66)
        later(self.service, self.house, 2 * MINUTE)
        assert not records(self.service), story

    def say(self, *what):
        self.log.append(what if len(what) > 1 else what[0])


SEEDS = range(int(os.environ.get("PAUSE_LEVEL_SEED", 0)),
              int(os.environ.get("PAUSE_LEVEL_SEED", 0)) + int(os.environ.get("PAUSE_LEVEL_RUNS", 15)))


@pytest.mark.parametrize("seed", SEEDS)
def test_random_films_with_pauses(house, start, seed):  # noqa: F811
    film = Film(seed, house, start)
    film.run()
    film.finish()
    assert film.service.metrics.audit_failures._value.get() == 0


class PausedEvening(Evening):
    """The random evening of test_restore_life, with its reloads, late states, lost commands and database trouble,
    in rooms with a pause level, and with a sun that rises and sets."""

    def __init__(self, seed, house, start, rooms_file):  # noqa: F811
        self.sun = False
        house.sun_is_up = lambda timeout: self.sun
        super().__init__(seed, house, start, rooms_file)

    def stop(self):
        if self.rng.random() < 0.3:
            return super().stop()
        self.say("pause", self.rng.choice(["Player A", "Player B"]))
        send(self.service, "media.pause", self.log[-1][1])

    def wait(self):
        self.sun = self.rng.choice([False, False, None, True])
        self.say("sun", self.sun)
        super().wait()


@pytest.mark.parametrize("seed", SEEDS)
def test_random_evenings_with_pauses_and_trouble(house, start, rooms_file, monkeypatch, seed):  # noqa: F811
    plain = test_restore_life.layout
    monkeypatch.setattr(test_restore_life, "layout", lambda rng: plain(rng).replace(
        "plex_clients:", "pause_brightness_percent: 30\n    pause_limit_minutes: 5\n    dim_only_after_sunset: true\n"
                         "    plex_clients:"))
    evening = PausedEvening(seed, house, start, rooms_file)
    evening.run()
    evening.end()
    assert house.switched_on == [], evening.story()
    for light_id, lamp in house.lamps.items():
        wanted = evening.wanted[light_id] | ({20, 30, 40} if light_id in evening.given_up else set())
        assert min(abs(lamp.level - level) for level in wanted) <= 5, (
            f"{light_id} is at {lamp.level}, not {wanted}\n{evening.story()}")
    assert not records(evening.service), evening.story()
    assert evening.service.metrics.audit_failures._value.get() == 0
