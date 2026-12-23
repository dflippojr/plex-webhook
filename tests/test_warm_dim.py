"""Dimming to a warm colour temperature and back (#216), against a fake hub or the fake light backend."""
import dataclasses
import json

import pytest

from app import lights
from app.rooms import RoomConfigError
from conftest import drain, looked_again, payload, post, rows, settled
from test_hass import LIGHT, hub, read, state  # noqa: F401 (hub is a fixture)

ROOMS = """
rooms:
  den:
    dim_brightness_percent: 20
    dim_color_temp_kelvin: {kelvin}
    plex_clients: [{{title: Player A}}]
    lights: [{{brand: hass, id: light.synthetic_lamp}}, {{brand: govee, id: plain}}]
"""
KEY = ("hass", "light.synthetic_lamp")


@pytest.fixture
def den(rooms_file, make_service, settings):
    """A started service with a warm room; ``den.kelvin`` is what the lamp shows, ``den.level`` its (on, percent)."""
    rooms_file.write_text(ROOMS.format(kelvin=2200), encoding="utf-8")
    service = make_service(dataclasses.replace(settings, light_backend="fake"))
    fake = lights._fake_controller
    fake._kelvins[KEY], fake._states[KEY] = 4000, (True, 70)

    class Den:
        records, playback = service.records, service.playback
        commands = fake.commands

        def send(self, event):
            service.playback.handle_event(payload(event, "Player A"))
            drain(service)

        def forget_playback(self):
            service.playback.active_clients.clear()

        kelvin = property(lambda self: fake._kelvins[KEY], lambda self, value: fake._kelvins.update({KEY: value}))
        level = property(lambda self: fake._states[KEY], lambda self, value: fake._states.update({KEY: value}))
    return Den()


def test_dim_warms_and_restore_puts_both_back(den):
    den.send("media.play")
    assert (den.level, den.kelvin) == ((True, 20), 2200)
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 70), 4000)
    assert [c.get("color_temp_kelvin") for c in den.commands if c["id"] == "plain"] == [None, None]


@pytest.mark.parametrize("shows", [2200, 2000])
def test_a_lamp_that_is_already_as_warm_is_only_dimmed(den, shows):
    den.kelvin = shows
    den.send("media.play")
    assert (den.level, den.kelvin) == ((True, 20), shows)
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 70), shows)


def test_a_redim_keeps_the_original_colour(den):
    den.send("media.play")
    den.forget_playback()
    den.send("media.play")
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 70), 4000)


def test_a_lamp_already_at_the_dim_level_still_gets_its_colour_back(den):
    den.level = (True, 20)
    den.send("media.play")
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 20), 4000)


@pytest.mark.parametrize("shows, expected", [(2350, 4000), (2351, 2351), (None, None)])
def test_a_colour_picked_by_hand_stays_and_the_brightness_goes_back(den, shows, expected):
    den.send("media.play")
    den.kelvin = shows  # None: a colour outside colour-temperature mode
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 70), expected)


@pytest.mark.parametrize("shows, expected", [(2200, 4000), (3000, 3000)])
def test_a_brightness_picked_by_hand_stays_and_the_colour_goes_back(den, shows, expected):
    """Unless the colour was changed by hand too: then the lamp is left alone altogether."""
    den.send("media.play")
    settled(den.playback)
    den.level, den.kelvin = (True, 60), shows
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 60), expected)
    looked_again()
    assert den.records.rooms_with_restore_records() == set()


def test_an_unreadable_restore_puts_both_back(den, monkeypatch):
    den.send("media.play")
    with monkeypatch.context() as patch:
        patch.setattr(lights.FakeController, "read_state", lambda *_: lights.StateReading.failed())
        den.send("media.stop")
    settled(den.playback)
    den.send("media.stop")
    assert (den.level, den.kelvin) == ((True, 70), 4000)


# --- the hub ---------------------------------------------------------------------


def colour(mode="color_temp", kelvin=4000, warmest=2000):
    status, body = state("on", 128)
    body["attributes"].update(color_mode=mode, color_temp_kelvin=kelvin, min_color_temp_kelvin=warmest)
    return status, body


@pytest.mark.parametrize("reply, kelvin, warmest", [
    (colour(), 4000, 2000), (colour(warmest=None), 4000, None), (colour(warmest="2000"), 4000, None),
    (colour("xy"), None, None), (colour("brightness", None), None, None),
    (colour(kelvin="4000"), None, None), (colour(kelvin=0), None, None), (state("on", 128), None, None),
])
def test_only_a_light_in_colour_temperature_mode_reports_one(hub, reply, kelvin, warmest):  # noqa: F811
    assert read(hub, reply) == lights.StateReading(True, True, 50, "hub", kelvin, warmest)


def test_the_hub_gets_brightness_and_colour_in_one_call(hub):  # noqa: F811
    [result] = lights.apply_action("dim", [LIGHT], 20, kelvin={LIGHT["id"]: 2200})
    assert result.outcome == "request_accepted_by_transport"
    assert result.progress == ("turn", "brightness", "color_temp")
    [(_, _, _, body, _, _)] = hub.calls
    assert body == {"entity_id": LIGHT["id"], "brightness_pct": 20, "color_temp_kelvin": 2200}


def test_the_target_is_no_warmer_than_the_lamp_can_go():
    from app.dispatcher import PlaybackState

    reading = lights.StateReading(True, True, 50, "hub", 4000, 2700)
    assert PlaybackState._warm_target(reading, {"dim_kelvin": 2200}) == 2700
    assert PlaybackState._warm_target(reading, {}) is None


@pytest.mark.parametrize("brand", ["govee", "tuya", "acme"])
def test_a_brand_that_reports_no_colour_ignores_one(brand, monkeypatch):
    monkeypatch.setattr(lights.GoveeController, "_discover_ips", lambda *args: {})
    light = {"brand": brand, "id": "x"}
    [result] = lights.apply_action("dim", [light], 20, kelvin={"x": 2200})
    assert result.outcome == "skipped"  # no credentials here


# --- configuration and audit --------------------------------------------------------


@pytest.mark.parametrize("value", ["999", "6501", "'2200'", "true", "null", "2200.5"])
def test_an_invalid_colour_temperature_is_rejected(registry, rooms_file, value):
    rooms_file.write_text(ROOMS.format(kelvin=value), encoding="utf-8")
    with pytest.raises(RoomConfigError) as error:
        registry.reload()
    assert error.value.detail == [{"path": "rooms.den.dim_color_temp_kelvin", "code": "expected_integer"}]


def test_colour_temperatures_are_audited(client, rooms_file, monkeypatch):
    rooms_file.write_text(ROOMS.format(kelvin=2200), encoding="utf-8")
    assert client.post("/rooms/reload").status_code == 200
    monkeypatch.setattr(lights, "read_state", lambda light, timeout=None: lights.StateReading(
        True, True, 70, "hub", 4000 if light["brand"] == "hass" else None))

    def apply_action(action, room_lights, brightness=None, turn_on=True, kelvin=None):
        return [lights.LightResult(light["brand"], light["id"], "hub", "environment", "request_accepted_by_transport",
                                   "hub_accepted", ("turn", "brightness", "color_temp")) for light in room_lights]

    monkeypatch.setattr(lights, "apply_action", apply_action)
    post(client, payload("media.play", "Player A"))
    drain()
    log = rows(client)
    warm, plain = [r["detail"] for r in log if r["action"] == "light.decision"]
    assert (warm["dim_kelvin"], warm["restore_kelvin"], warm["observed_kelvin"]) == (2200, 4000, 4000)
    assert not {"dim_kelvin", "restore_kelvin", "observed_kelvin"} & plain.keys()
    assert [r["detail"]["progress"] for r in log if r["action"] == "light.result"] == [
        ["turn", "brightness", "color_temp"]] * 2
    assert json.dumps(log)
