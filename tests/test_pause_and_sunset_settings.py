"""The per-room settings for a level on pause and for dimming only after sunset (#220): what is accepted and refused."""
import pytest

from app.rooms import RoomConfigError, RoomRegistry

DEN = "rooms: {den: {plex_clients: [{title: Player A}], %s}}"


def loaded(rooms_file, fields):
    rooms_file.write_text(DEN % fields, encoding="utf-8")
    registry = RoomRegistry(rooms_file)
    assert registry.load_outcome == "activated"
    return registry.settings_for("den")


@pytest.mark.parametrize("fields, settings", [
    ("name: Den", {}),
    ("dim_only_after_sunset: false", {}),
    ("pause_limit_minutes: 5", {}),  # nothing to limit without a pause level
    ("dim_only_after_sunset: true", {"after_sunset": True}),
    ("pause_brightness_percent: 50", {"pause": 50, "pause_limit": 600}),
    ("pause_brightness_percent: 20", {"pause": 20, "pause_limit": 600}),  # the default dim level: a pause changes nothing
    ("pause_brightness_percent: 100, pause_limit_minutes: 1440", {"pause": 100, "pause_limit": 86400}),
])
def test_settings_that_are_absent_change_nothing(rooms_file, fields, settings):
    assert loaded(rooms_file, fields) == {"dim": 20, "restore": 100, **settings}


@pytest.mark.parametrize("fields, field, code", [
    *((f"pause_brightness_percent: {value}", "pause_brightness_percent", "expected_percent")
      for value in ("0", "101", "null", "true", "'50'", "50.5")),
    *((f"pause_brightness_percent: 50, pause_limit_minutes: {value}", "pause_limit_minutes", "expected_integer")
      for value in ("0", "1441", "null", "true", "'10'", "2.5")),
    *((f"dim_only_after_sunset: {value}", "dim_only_after_sunset", "expected_boolean")
      for value in ("null", "1", "'true'", "[]")),
    ("pause_brightness_percent: 19", "pause_brightness_percent", "below_dim_level"),
    ("dim_brightness_percent: 40, pause_brightness_percent: 39", "pause_brightness_percent", "below_dim_level"),
    ("pause_brightness_percent: 50, pause_brightness_percent: 60", "pause_brightness_percent", "duplicate_key"),
])
def test_invalid_values_are_refused_by_path_and_code(registry, rooms_file, fields, field, code):
    before = registry._state
    rooms_file.write_text(DEN % fields, encoding="utf-8")
    for operation in (registry.validate, registry.reload):
        with pytest.raises(RoomConfigError) as error:
            operation()
        assert error.value.detail == [{"path": f"rooms.den.{field}", "code": code}]
        assert registry._state is before
