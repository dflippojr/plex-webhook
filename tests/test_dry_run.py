"""LIGHT_DRY_RUN (#216): a rehearsal reads the lights, logs what it would change and writes nothing."""
import dataclasses
import json
import logging
import re
import sys
import types

import pytest
import requests

from app import lights
from app.settings import LightBackendError, Settings
from conftest import drain, payload, records

ROOMS = """
rooms:
  room_a:
    dim_color_temp_kelvin: 2200
    plex_clients: [{title: Player A}]
    lights:
      - {brand: hass, id: light.synthetic_lamp}
      - {brand: govee, id: g1, model: H0000}
      - {brand: tuya, id: t1}
      - {brand: acme, id: odd1}
  room_b:
    plex_clients: [{title: Player B}]
    lights: [{brand: hass, id: light.synthetic_strip}]
automations:
  - {trigger: {room: room_a, event: dim}, target_room: room_b, action: 40}
"""
HUB = "http://hub.invalid:8123"


@pytest.fixture
def writes(monkeypatch):
    """Real controllers with working reads; every way to change a light fails the test and is listed."""
    sent = []

    def write(name):
        def call(*args, **kwargs):
            sent.append(name)
            pytest.fail(f"a dry run called {name}")
        return call

    def get(url, **kwargs):
        if url.startswith(HUB):
            body = {"state": "on", "attributes": {"brightness": 179, "color_mode": "color_temp",
                                                  "color_temp_kelvin": 4000}}
        else:
            body = {"data": {"properties": [{"powerState": "on"}, {"brightness": 60}]}}
        return types.SimpleNamespace(status_code=200, json=lambda: body, raise_for_status=lambda: None)

    class Cloud:
        def __init__(self, **kwargs):
            pass

        def getstatus(self, device_id):
            return {"result": [{"code": "switch_1", "value": True}, {"code": "bright_value_v2", "value": 500}]}

        sendcommand = write("tinytuya.Cloud.sendcommand")

    for name, value in (("HASS_URL", HUB), ("HASS_TOKEN", "synthetic"), ("GOVEE_API_KEY", "synthetic"),
                        ("TUYA_ACCESS_ID", "synthetic"), ("TUYA_ACCESS_KEY", "synthetic")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(requests, "get", get)
    for verb in ("post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(requests, verb, write(f"requests.{verb}"))
    monkeypatch.setitem(sys.modules, "tinytuya", types.SimpleNamespace(
        Cloud=Cloud, OutletDevice=write("tinytuya.OutletDevice")))
    monkeypatch.setattr(lights.GoveeController, "_discover_ips", lambda *args: {})  # nothing answers on the LAN
    monkeypatch.setattr(lights.GoveeController, "_send_lan_command", write("govee LAN command"))
    for controller in (lights.GoveeController, lights.TuyaController, lights.HassController, lights.FakeController):
        monkeypatch.setattr(controller, "apply", write(f"{controller.__name__}.apply"))
    return sent


@pytest.fixture
def dry(rooms_file, make_service, settings):
    rooms_file.write_text(ROOMS, encoding="utf-8")
    return lambda **changes: make_service(dataclasses.replace(settings, light_dry_run=True, **changes))


def send(service, event, player="Player A"):
    service.playback.handle_event(payload(event, player), service.light_audit_context(
        "00000000-0000-4000-8000-000000000000", None))
    drain(service)


def rehearsed(caplog):
    return [re.sub(r"reason=dry_run | \(nothing sent\)|brand=\S+ ", "", r.getMessage()) for r in caplog.records
            if r.getMessage().startswith("reason=dry_run ")]


def test_a_whole_evening_makes_no_write_call_and_logs_every_change(writes, dry, caplog, settings):
    caplog.set_level(logging.INFO)
    service = dry()
    send(service, "media.play")
    send(service, "media.play", "Player B")  # a re-dim of the automation's target
    send(service, "media.stop", "Player B")
    send(service, "media.stop")
    assert writes == []
    assert rehearsed(caplog) == [
        "action=dim id=light.synthetic_lamp turn_on=True brightness=70->20 color_temp_kelvin=4000->2200",
        "action=dim id=g1 turn_on=True brightness=60->20 color_temp_kelvin=None->None",
        "action=dim id=t1 turn_on=True brightness=50->20 color_temp_kelvin=None->None",
        "action=dim id=light.synthetic_strip turn_on=True brightness=70->40 color_temp_kelvin=4000->4000",
        "action=dim id=light.synthetic_strip turn_on=True brightness=40->20 color_temp_kelvin=4000->4000",
        "action=restore id=light.synthetic_strip turn_on=True brightness=20->70 color_temp_kelvin=4000->4000",
        "action=restore id=light.synthetic_lamp turn_on=True brightness=20->70 color_temp_kelvin=2200->4000",
        "action=restore id=g1 turn_on=True brightness=20->60 color_temp_kelvin=None->None",
        "action=restore id=t1 turn_on=True brightness=20->50 color_temp_kelvin=None->None",
    ]
    results = [r for r in records(settings.db_path) if r["action"] == "light.result"]
    assert {(r["outcome"], r["reason_code"], r["detail"]["transport"]) for r in results
            if r["target_id"] != "odd1" and r["reason_code"] != "no_record"} == {("skipped", "dry_run", "none")}
    assert service.metrics.audit_failures._value.get() == 0


def test_the_write_guard_catches_a_run_that_is_not_dry(writes, dry):
    """The guard itself: without the dry run the same evening reaches a write call."""
    service = dry()
    lights._rehearsal = None
    send(service, "media.play")
    assert writes


def test_a_dry_run_in_front_of_the_fake_backend_records_no_command(writes, dry, monkeypatch):
    for name in lights.DEVICE_KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    service = dry(light_backend="fake")
    send(service, "media.play")
    send(service, "media.stop")
    assert writes == [] and lights._fake_controller.commands == []


def test_a_lamp_changed_by_hand_during_the_rehearsal_is_left_alone(dry, caplog):
    caplog.set_level(logging.INFO)
    service = dry(light_backend="fake")
    send(service, "media.play", "Player B")
    lights._fake_controller._states[("hass", "light.synthetic_strip")] = (True, 55)
    send(service, "media.stop", "Player B")
    assert len(rehearsed(caplog)) == 1


def test_a_lamp_that_answers_over_another_path_is_not_taken_for_changed(dry, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    service = dry(light_backend="fake")
    for event, transport in (("media.play", "lan"), ("media.stop", "cloud")):
        monkeypatch.setattr(lights.FakeController, "read_state",
                            lambda *_, transport=transport: lights.StateReading(True, True, 70, transport))
        send(service, event, "Player B")
    assert [line.split("brightness=")[1].split()[0] for line in rehearsed(caplog)] == ["70->20", "20->70"]


def test_an_unreadable_lamp_is_rehearsed_as_brightness_only(dry, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    service = dry(light_backend="fake")
    monkeypatch.setattr(lights.FakeController, "read_state", lambda *_: lights.StateReading.failed())
    send(service, "media.play", "Player B")
    assert rehearsed(caplog) == [
        "action=dim id=light.synthetic_strip turn_on=False brightness=None->20 color_temp_kelvin=None->None"]


def test_a_rehearsal_leaves_real_restore_records_alone_and_none_behind(dry, make_service, settings, caplog):
    """A lamp that really is dimmed when the dry run starts is still restored after it."""
    real = dataclasses.replace(settings, light_backend="fake")
    service = make_service(real)
    send(service, "media.play", "Player B")
    service.stop()
    states = dict(lights._fake_controller._states)

    for _ in range(2):  # the second rehearsal starts without the first one's records
        service = dry(light_backend="fake")
        lights._fake_controller._states.update(states)
        assert "reason=light_dry_run" in caplog.text
        assert service.records.rooms_with_restore_records() == set()
        send(service, "media.stop", "Player B")
        send(service, "media.play", "Player A")
        assert service.records.rooms_with_restore_records() == {"room_a", "room_b"}
        service.stop()

    service = make_service(real)
    lights._fake_controller._states.update(states)
    assert set(service.records.recorded_lights()) == {"room_b"}
    send(service, "media.stop", "Player B")
    assert lights._fake_controller._states[("hass", "light.synthetic_strip")] == (True, 100)


@pytest.mark.parametrize("value, expected", [(None, False), ("", False), ("false", False), ("0", False),
                                             ("true", True), ("1", True)])
def test_the_setting_is_read_from_the_environment(value, expected):
    assert Settings.from_env({} if value is None else {"LIGHT_DRY_RUN": value}).light_dry_run is expected


@pytest.mark.parametrize("value", ["yes", "True", "on", " true", "dry"])
def test_an_unclear_value_is_refused(value):
    with pytest.raises(LightBackendError) as raised:
        Settings.from_env({"LIGHT_DRY_RUN": value})
    assert raised.value.reason == "code=unrecognised_value variable=LIGHT_DRY_RUN"


def test_the_live_default_wraps_nothing(make_service):
    make_service()
    assert isinstance(lights.get_controller("hass"), lights.HassController)
    assert json.dumps(Settings().light_dry_run) == "false"
