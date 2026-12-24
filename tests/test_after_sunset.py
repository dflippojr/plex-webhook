"""Dimming only when the sun is down (#220). The sun comes from the hub's ``sun.sun``; an unclear answer dims."""
import http.server
import itertools
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from app import lights
from conftest import payload
from conftest import records as audited
from test_hass import TOKEN, URL, hub  # noqa: F401 (hub is a fixture)
from test_pause_level import AUTOMATED, DEN, MINUTE, lamp, levels  # noqa: F401
from test_restore_life import failing, house, later, records, reload, send, settle, start  # noqa: F401

SUNSET = "    dim_only_after_sunset: true\n    plex"
ROOM = DEN.replace("    plex", SUNSET, 1)
PLAIN = ROOM.replace("    pause_brightness_percent: 50\n", "")


@pytest.fixture
def sky(house):  # noqa: F811
    """``sky.up`` is the hub's answer, an exception when it fails; ``sky.reads`` counts the questions."""
    sky = SimpleNamespace(up=False, reads=0)

    def sun_is_up(timeout):
        sky.reads += 1
        if isinstance(sky.up, Exception):
            raise sky.up
        return sky.up
    house.sun_is_up = sun_is_up
    return sky


# --- one room --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [PLAIN, ROOM])
def test_sun_up_no_dim_and_the_stop_changes_nothing(house, start, lamp, sky, settings, text):  # noqa: F811
    sky.up = True
    service = start(text)
    for event in ("media.play", "media.pause", "media.resume", "media.pause"):
        send(service, event)
    later(service, house, 11 * MINUTE)  # past the pause limit too
    send(service, "media.resume")
    send(service, "media.stop")
    assert house.commands == [] and lamp.level == 80 and not records(service)
    summaries = {(row["outcome"], row["reason_code"]) for row in audited(settings.db_path)
                 if row["action"] == "light.action_summary"}
    assert summaries == {("skipped", "all_skipped")}


@pytest.mark.parametrize("answer", [False, None, "nonsense", TimeoutError("slow"), ValueError("no json")])
def test_sun_down_or_unknown_dims(house, start, lamp, sky, answer):  # noqa: F811
    sky.up = answer
    service = start(PLAIN)
    send(service, "media.play")
    send(service, "media.stop")
    assert levels(house) == [20, 80] and sky.reads == 1


def test_a_room_without_the_setting_never_asks_for_the_sun(house, start, lamp, sky):  # noqa: F811
    sky.up = True
    service = start(DEN)
    for event in ("media.play", "media.pause", "media.resume", "media.stop"):
        send(service, event)
    assert levels(house) == [20, 50, 20, 80] and sky.reads == 0


def test_each_play_and_resume_asks_again(house, start, lamp, sky):  # noqa: F811
    sky.up = True
    service = start(PLAIN)
    send(service, "media.play")
    sky.up = False  # it sets during the film: nothing happens until the next play or resume
    later(service, house, MINUTE)
    assert house.commands == []
    send(service, "media.pause")
    send(service, "media.resume")
    assert lamp.level == 20
    send(service, "media.stop")
    assert lamp.level == 80


def test_a_film_that_is_resumed_in_daylight_restores_the_room(house, start, lamp, sky):  # noqa: F811
    service = start(ROOM)
    send(service, "media.play")
    send(service, "media.pause")
    assert lamp.level == 50
    sky.up = True
    send(service, "media.resume")
    assert lamp.level == 80
    house.commands.clear()
    later(service, house, MINUTE)
    assert not records(service)
    send(service, "media.stop")
    assert house.commands == []


def test_a_lamp_left_dimmed_is_put_back_while_a_film_plays_in_daylight(house, start, lamp, sky):  # noqa: F811
    service = start(PLAIN)
    send(service, "media.play")
    lamp.miss = True
    send(service, "media.stop")
    sky.up = True
    send(service, "media.play")
    lamp.miss = False
    later(service, house, 5 * MINUTE)
    assert lamp.level == 80 and not records(service)


def test_a_restart_in_a_daylight_film_leaves_the_lights_alone(house, start, lamp, sky):  # noqa: F811
    sky.up = True
    send(start(ROOM), "media.play")
    service = start()
    send(service, "media.pause")
    send(service, "media.stop")
    assert house.commands == []


# --- automations ----------------------------------------------------------------------------------------------


def house_levels(house):  # noqa: F811
    return [house.lamps[f"light.{name}"].level for name in "abc"]


def test_no_automation_follows_from_a_play_that_did_not_dim(house, start, lamp, sky):  # noqa: F811
    sky.up = True
    service = start(AUTOMATED.replace("    plex", SUNSET, 1))
    for event in ("media.play", "media.pause", "media.stop"):
        send(service, event)
        assert house_levels(house) == [80, 80, 80]
    sky.up = False
    send(service, "media.play")
    assert house_levels(house) == [20, 40, 80]
    send(service, "media.stop")
    assert house_levels(house) == [80, 80, 30]


@pytest.mark.parametrize("at_first, attic", [(False, 30), (True, 80)])
def test_a_resume_in_daylight_runs_the_restore_automations_of_a_film_that_dimmed(house, start, lamp, sky, at_first, attic):  # noqa: F811
    sky.up = at_first
    service = start(AUTOMATED.replace("    plex", SUNSET, 1))
    send(service, "media.play")
    send(service, "media.pause")
    sky.up = True
    send(service, "media.resume")
    assert house_levels(house) == [80, 80, attic]
    house.commands.clear()
    send(service, "media.stop")
    assert house.commands == []


@pytest.mark.parametrize("up, hall", [(True, 80), (False, 40), (None, 40)])
def test_a_target_that_dims_only_after_sunset_is_not_dimmed_by_an_automation_in_daylight(house, start, lamp, sky, up, hall):  # noqa: F811
    sky.up = up
    service = start(AUTOMATED.replace("hall: {", "hall: {dim_only_after_sunset: true, "))
    send(service, "media.play")
    assert house_levels(house) == [20, hall, 80]
    send(service, "media.stop")
    assert house_levels(house) == [80, 80, 30]


def test_a_rooms_own_play_in_daylight_takes_it_over_from_an_automation(house, start, lamp, sky):  # noqa: F811
    service = start(AUTOMATED.replace("hall: {", "hall: {dim_only_after_sunset: true, "))
    send(service, "media.play")
    assert house_levels(house) == [20, 40, 80]
    sky.up = True
    send(service, "media.play", "Player B")
    assert house_levels(house) == [20, 80, 80]
    assert service.records.automation_owner("hall") is None


# --- a restore that a newer play replaced in the queue (review of #221) --------------------------------------


def while_busy(service, *events):
    """The events arrive while the worker is held up by a slow light, so a newer action replaces a queued one."""
    release = threading.Event()
    service.queue.submit(release.wait, 10)
    for event in events:
        service.playback.handle_event(payload(event, "Player A"))
    release.set()
    settle(service)


@pytest.mark.parametrize("pause_level, events", [
    (False, ["media.pause", "media.resume"]), (False, ["media.stop", "media.play"]),
    (True, ["media.stop", "media.play"]), (True, ["media.pause", "media.resume", "media.pause", "media.resume"]),
])
@pytest.mark.parametrize("renamed", [None, "reload", "restart"])
def test_a_daylight_play_that_replaces_a_queued_restore_does_it(house, start, lamp, sky, rooms_file, pause_level,  # noqa: F811
                                                                events, renamed):
    text = AUTOMATED.replace("    plex", SUNSET, 1)
    if not pause_level:
        text = text.replace("    pause_brightness_percent: 50\n", "")
    service = start(text)
    send(service, "media.play")
    assert house_levels(house) == [20, 40, 80]
    text = text.replace("den", "studio")
    if renamed == "reload":
        reload(service, rooms_file, text)
    elif renamed == "restart":
        service = start(text)
        send(service, "media.play")  # a restart forgets that it plays
    sky.up = True
    while_busy(service, *events)
    assert house_levels(house) == [80, 80, 30], "lamp left dimmed"
    house.commands.clear()
    send(service, "media.stop")
    assert house.commands == []


def test_a_restore_that_failed_in_a_daylight_film_is_done_at_its_stop(house, start, lamp, sky, monkeypatch):  # noqa: F811
    service = start(AUTOMATED.replace("    plex", SUNSET, 1))
    send(service, "media.play")
    send(service, "media.pause")
    sky.up = True
    with monkeypatch.context() as patch:
        failing(patch, "automation_targets")
        send(service, "media.resume")
    later(service, house, 5 * MINUTE)
    send(service, "media.stop")
    assert house_levels(house) == [80, 80, 30], "lamp left dimmed"


def test_a_pause_that_replaces_a_daylight_play_still_puts_the_room_back(house, start, lamp, sky):  # noqa: F811
    service = start(ROOM)
    send(service, "media.play")
    sky.up = True
    while_busy(service, "media.stop", "media.play", "media.pause")
    assert lamp.level == 80


def test_nothing_is_owed_for_a_room_that_a_reload_took_out(house, start, lamp, sky, rooms_file):  # noqa: F811
    """It dimmed no light, so its pause ends with the reload, and a later film in daylight has nothing to finish."""
    text = AUTOMATED.replace("    plex", SUNSET, 1).replace("lights: [{brand: hass, id: light.a}]", "lights: []", 1)
    text = "".join(line for line in text.splitlines(True) if "action: 40" not in line)
    service = start(text)
    send(service, "media.play")
    send(service, "media.pause")
    reload(service, rooms_file, "rooms: {}")
    reload(service, rooms_file, text)
    sky.up = True
    send(service, "media.play")
    send(service, "media.stop")
    assert house.commands == []


@pytest.mark.parametrize("pause_level", [False, True])
def test_no_events_on_a_busy_worker_leave_a_light_dimmed(house, start, lamp, sky, pause_level):  # noqa: F811
    """All of them: a film that dimmed, then up to three events in daylight that replace each other's actions."""
    text = AUTOMATED.replace("    plex", SUNSET, 1)
    service = start(text if pause_level else text.replace("    pause_brightness_percent: 50\n", ""))
    kinds = ["media.play", "media.pause", "media.stop"]
    for events in (events for length in (1, 2, 3) for events in itertools.product(kinds, repeat=length)):
        sky.up = False
        send(service, "media.play")
        assert house_levels(house)[:2] == [20, 40]
        sky.up = True
        while_busy(service, *events)
        send(service, "media.stop")
        assert house_levels(house) == [80, 80, 30], events
        later(service, house, MINUTE)


# --- the read itself ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reply, up", [
    ((200, {"state": "above_horizon"}), True), ((200, {"state": "below_horizon"}), False),
    ((200, {"state": "unavailable"}), None), ((200, {"state": "unknown"}), None), ((200, {"state": ["above_horizon"]}), None),
    ((200, {}), None), ((200, []), None), ((200, "not json"), None), ((401, {"state": "above_horizon"}), None),
    ((404, {"message": "Entity not found."}), None),
])
def test_what_the_hub_says_about_the_sun(hub, reply, up):  # noqa: F811
    hub.states["sun.sun"] = reply
    assert lights.sun_is_up() is up
    assert hub.calls == [("GET", f"{URL}/api/states/sun.sun", {"Authorization": f"Bearer {TOKEN}"}, None,
                          lights.STATE_READ_TIMEOUT_S, False)]


def test_a_failing_hub_says_nothing_and_leaks_nothing(hub, caplog):  # noqa: F811
    caplog.set_level("DEBUG")
    hub.raise_with = requests.ConnectionError(f"GET {URL} with {TOKEN}")
    assert lights.sun_is_up() is None
    assert "operation=sun_is_up" in caplog.text and TOKEN not in caplog.text and URL not in caplog.text


def test_without_a_hub_nothing_is_asked(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *_, **__: pytest.fail("asked"))
    assert lights.sun_is_up() is None


def test_a_slow_hub_is_given_up_on_within_the_read_timeout(monkeypatch):
    release = threading.Event()

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            release.wait(10)

        def log_message(self, *_):
            """Quiet."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.undo()  # the loopback address needs the real resolver
    monkeypatch.setenv("HASS_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HASS_TOKEN", TOKEN)
    monkeypatch.setattr(lights, "STATE_READ_TIMEOUT_S", 0.2)
    try:
        began = time.monotonic()
        assert lights.sun_is_up() is None
        assert 0.2 <= time.monotonic() - began < 2
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_fake_backend_answers_for_itself_and_a_dry_run_asks_the_real_one(hub, monkeypatch, tmp_path, dry_run):  # noqa: F811
    hub.states["sun.sun"] = 200, {"state": "above_horizon"}
    lights.configure(tmp_path / "none.yaml", 2.0, "fake", dry_run=dry_run)
    assert lights.sun_is_up() is None and hub.calls == []
    lights.configure(tmp_path / "none.yaml", 2.0, dry_run=dry_run)
    assert lights.sun_is_up() is True


def test_a_film_that_goes_on_in_daylight_after_a_restart_restores_what_it_dimmed(house, start, lamp, sky):  # noqa: F811
    text = AUTOMATED.replace("    pause_brightness_percent: 50\n    plex", SUNSET, 1)
    send(start(text), "media.play")
    service = start()
    sky.up = True
    send(service, "media.resume")
    assert house_levels(house) == [80, 80, 30]


def test_a_resume_in_a_pause_that_began_in_daylight_changes_nothing(house, start, lamp, sky):  # noqa: F811
    sky.up = True
    service = start(AUTOMATED.replace("    plex", SUNSET, 1))
    for event in ("media.play", "media.pause", "media.resume", "media.stop"):
        send(service, event)
    assert house.commands == []
