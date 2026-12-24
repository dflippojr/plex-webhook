import logging
from pathlib import Path
from typing import NamedTuple

import yaml

logger = logging.getLogger("plex-webhook")


DEFAULT_DIM_PERCENT = 20
DEFAULT_RESTORE_PERCENT = 100
# A play with no matching pause/stop and no usable media duration stops counting after this long.
DEFAULT_PLAYBACK_IDLE_MINUTES = 6 * 60
MAX_PLAYBACK_IDLE_MINUTES = 7 * 24 * 60
MIN_DIM_KELVIN, MAX_DIM_KELVIN = 1000, 6500
# A pause at the pause level ends in the full restore after this long.
DEFAULT_PAUSE_LIMIT_MINUTES = 10
MAX_PAUSE_LIMIT_MINUTES = 24 * 60


class PlayerMatch(NamedTuple):
    """A payload's player resolved to its room; see ``RoomRegistry.match_player``."""

    room: str
    label: str
    configured: bool


class RoomState(NamedTuple):
    """One validated configuration, published as a single reference."""

    rooms: dict
    uuid_index: dict
    title_index: dict
    automations: list
    options: dict


class RoomConfigError(ValueError):
    """Only sanitized paths and codes may cross the API/logging boundary."""

    def __init__(self, detail):
        self.detail = detail
        super().__init__("Invalid room configuration")


class RoomConfigUnavailable(OSError):
    pass


def _key_path(path, key):
    # Room names locate errors; arbitrary extension keys are redacted.
    if path == "rooms" and isinstance(key, str):
        return f"rooms.{key}"
    if key in ("rooms", "plex_clients", "lights", "uuid", "title", "brand", "id", "name", "model",
               "dim_brightness_percent", "restore_brightness_percent", "switch_dp", "brightness_dp",
               "automations", "trigger", "room", "event", "target_room", "action",
               "allowed_server_uuids", "playback_idle_minutes", "dim_media_types", "dim_color_temp_kelvin",
               "pause_brightness_percent", "pause_limit_minutes", "dim_only_after_sunset"):
        return str(key) if path == "$" else f"{path}.{key}"
    return f"{path}.[key]"


def _check_yaml_keys(loader, node, path="$", ancestors=()):
    """Check explicit keys before SafeLoader can silently overwrite them."""
    if node in ancestors:
        raise RoomConfigError([{"path": path, "code": "recursive_yaml"}])
    ancestors = (*ancestors, node)
    if isinstance(node, yaml.MappingNode):
        keys = set()
        for key_node, value_node in node.value:
            # SafeLoader handles merges after checking the explicit keys.
            key = key_node.value if key_node.tag == "tag:yaml.org,2002:merge" else loader.construct_object(key_node)
            child = _key_path(path, key)
            if key in keys:
                raise RoomConfigError([{"path": child, "code": "duplicate_key"}])
            keys.add(key)
            _check_yaml_keys(loader, value_node, child, ancestors)
    elif isinstance(node, yaml.SequenceNode):
        for index, child_node in enumerate(node.value):
            _check_yaml_keys(loader, child_node, f"{path}[{index}]", ancestors)


def _load_yaml(source):
    loader = None
    try:
        loader = yaml.SafeLoader(source)
        node = loader.get_single_node()
        if node is None:
            return {}
        _check_yaml_keys(loader, node)
        return loader.construct_document(node)
    except RoomConfigError:
        raise
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        raise RoomConfigError([{"path": "$", "code": "invalid_yaml"}]) from None
    finally:
        if loader is not None:
            loader.dispose()


def _mapping(value, path):
    if not isinstance(value, dict):
        raise RoomConfigError([{"path": path, "code": "expected_mapping"}])


def _entries(room, field, path):
    entries = room.get(field, [])
    if not isinstance(entries, list):
        raise RoomConfigError([{"path": f"{path}.{field}", "code": "expected_list"}])
    for index, entry in enumerate(entries):
        entry_path = f"{path}.{field}[{index}]"
        _mapping(entry, entry_path)
        yield entry, entry_path


def _string(entry, field, path, required=False):
    value = entry.get(field)
    valid = isinstance(value, str) and (not required or bool(value.strip()))
    if not valid and (required or value is not None):
        code = "expected_nonempty_string" if required else "expected_string_or_null"
        raise RoomConfigError([{"path": f"{path}.{field}", "code": code}])
    return value


def _integer(entry, field, path, low, high):
    """Optional whole number in [low, high]; booleans are not numbers here."""
    value = entry.get(field)
    if field in entry and (type(value) is not int or not low <= value <= high):
        raise RoomConfigError([{"path": f"{path}.{field}", "code": "expected_percent" if high == 100 else "expected_integer"}])


def _pause_and_sunset(room, path):
    """Optional: the level on a pause, how long it lasts, and whether the room dims only when the sun is down."""
    _integer(room, "pause_brightness_percent", path, 1, 100)
    _integer(room, "pause_limit_minutes", path, 1, MAX_PAUSE_LIMIT_MINUTES)
    dim = room.get("dim_brightness_percent", DEFAULT_DIM_PERCENT)
    if room.get("pause_brightness_percent", dim) < dim:  # a pause makes a room lighter, never darker
        raise RoomConfigError([{"path": f"{path}.pause_brightness_percent", "code": "below_dim_level"}])
    if type(room.get("dim_only_after_sunset", False)) is not bool:
        raise RoomConfigError([{"path": f"{path}.dim_only_after_sunset", "code": "expected_boolean"}])


def _string_list(value, path, *, non_list_code):
    """A non-empty list of non-blank strings; ``path`` locates the list and ``non_list_code`` reports a non-list."""
    if not isinstance(value, list):
        raise RoomConfigError([{"path": path, "code": non_list_code}])
    if not value:
        raise RoomConfigError([{"path": path, "code": "expected_nonempty_list"}])
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise RoomConfigError([{"path": f"{path}[{index}]", "code": "expected_nonempty_string"}])


def _media_types(room, path):
    """Optional list of Plex ``Metadata.type`` values that dim the room; absent or null means every type."""
    types = room.get("dim_media_types")
    if types is None:
        return
    # An empty list would silently stop the room from ever dimming, so it is rejected rather than honored.
    _string_list(types, f"{path}.dim_media_types", non_list_code="expected_list")


ONE_PLAYER_HINT = "Create one room per Plex player and put each light in the room it belongs to."


def _index_client(index, origins, value, room_key, path):
    if not value:
        return
    if value in index and index[value] != room_key:
        raise RoomConfigError([
            {"path": origins[value], "code": "conflicting_client"},
            {"path": path, "code": "conflicting_client"},
        ])
    index[value] = room_key
    origins.setdefault(value, path)


def _validate_automation(entry, path, rooms):
    _mapping(entry, path)
    trigger = entry.get("trigger")
    _mapping(trigger, f"{path}.trigger")
    source = _string(trigger, "room", f"{path}.trigger", required=True)
    target = _string(entry, "target_room", path, required=True)
    for room, field in ((source, "trigger.room"), (target, "target_room")):
        if room not in rooms:
            raise RoomConfigError([{"path": f"{path}.{field}", "code": "unknown_room"}])
    if source == target:
        raise RoomConfigError([{"path": f"{path}.target_room", "code": "self_target"}])
    if trigger.get("event") not in ("dim", "restore"):
        raise RoomConfigError([{"path": f"{path}.trigger.event", "code": "expected_lifecycle_event"}])
    action = entry.get("action")
    if action != "restore" and (type(action) is not int or not 1 <= action <= 100):
        raise RoomConfigError([{"path": f"{path}.action", "code": "expected_automation_action"}])


def _validate_automations(data, rooms):
    entries = data.get("automations", [])
    if not isinstance(entries, list):
        raise RoomConfigError([{"path": "automations", "code": "expected_list"}])
    edges = {room: set() for room in rooms}
    for index, entry in enumerate(entries):
        _validate_automation(entry, f"automations[{index}]", rooms)
        edges[entry["trigger"]["room"]].add(entry["target_room"])
    # Topological traversal rejects cycles across all trigger types, without recursion.
    indegree = dict.fromkeys(rooms, 0)
    for targets in edges.values():
        for target in targets:
            indegree[target] += 1
    ready = [room for room, degree in indegree.items() if degree == 0]
    visited = 0
    while ready:
        visited += 1
        for target in edges[ready.pop()]:
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if visited != len(rooms):
        raise RoomConfigError([{"path": "automations", "code": "automation_cycle"}])
    return entries


def _validate_options(data):
    """Top-level service options; an absent or null allow-list accepts every server."""
    minutes = data.get("playback_idle_minutes", DEFAULT_PLAYBACK_IDLE_MINUTES)
    if type(minutes) is not int or not 1 <= minutes <= MAX_PLAYBACK_IDLE_MINUTES:
        raise RoomConfigError([{"path": "playback_idle_minutes", "code": "expected_integer"}])
    servers = data.get("allowed_server_uuids")
    if servers is not None:
        # An empty list would silently ignore every event, so it is rejected rather than honored.
        _string_list(servers, "allowed_server_uuids", non_list_code="expected_nonempty_list")
        servers = frozenset(servers)
    return {"playback_idle_minutes": minutes, "allowed_server_uuids": servers}


def _validate(data):
    _mapping(data, "$")
    rooms = data.get("rooms", {})
    _mapping(rooms, "rooms")
    uuid_index, title_index = {}, {}
    uuid_origins, title_origins, light_origins = {}, {}, {}
    for room_key, room in rooms.items():
        if not isinstance(room_key, str):
            raise RoomConfigError([{"path": "rooms.[key]", "code": "expected_string"}])
        path = f"rooms.{room_key}"
        _mapping(room, path)
        clients = list(_entries(room, "plex_clients", path))
        for field in ("dim_brightness_percent", "restore_brightness_percent"):
            _integer(room, field, path, 1, 100)
        _integer(room, "dim_color_temp_kelvin", path, MIN_DIM_KELVIN, MAX_DIM_KELVIN)
        _pause_and_sunset(room, path)
        _media_types(room, path)
        for client, client_path in clients:
            uuid = _string(client, "uuid", client_path)
            title = _string(client, "title", client_path)
            _index_client(uuid_index, uuid_origins, uuid, room_key, f"{client_path}.uuid")
            normalized = title.strip().lower() if title else None
            _index_client(title_index, title_origins, normalized, room_key, f"{client_path}.title")
        for light, light_path in _entries(room, "lights", path):
            for field in ("brand", "id"):
                _string(light, field, light_path, required=True)
            for field in ("name", "model"):
                _string(light, field, light_path)
            for field in ("switch_dp", "brightness_dp"):
                _integer(light, field, light_path, 1, 255)
            light_id = light["id"]
            if light_id in light_origins:
                raise RoomConfigError([
                    {"path": light_origins[light_id], "code": "light_in_multiple_rooms",
                     "hint": "A light belongs to exactly one room; give each room its own lights."},
                    {"path": f"{light_path}.id", "code": "light_in_multiple_rooms"},
                ])
            light_origins[light_id] = f"{light_path}.id"
        if len(clients) != 1:
            raise RoomConfigError([{"path": f"{path}.plex_clients", "code": "expected_one_player", "hint": ONE_PLAYER_HINT}])
    return RoomState(rooms, uuid_index, title_index, _validate_automations(data, rooms), _validate_options(data))


EMPTY_STATE = RoomState({}, {}, {}, [], _validate_options({}))


def _resolve(state: RoomState, uuid, title) -> str | None:
    """The room a player uuid or title selects in one published state: uuid first, then title."""
    if uuid and uuid in state.uuid_index:
        return state.uuid_index[uuid]
    if title:
        return state.title_index.get(title.strip().lower())
    return None


def _client_label(state: RoomState, room: str) -> str:
    """The room's configured client title, or the room key when that client has no title."""
    return (state.rooms[room]["plex_clients"][0].get("title") or "").strip() or room


class RoomRegistry:
    """The validated rooms configuration. Constructing one reads ``config_path``; a missing or
    invalid file leaves empty mappings, and the reason is kept for the startup audit record."""

    def __init__(self, config_path: Path):
        self.config_path = config_path
        self._state = EMPTY_STATE
        self.load_outcome, self.load_reason = "rejected", "config_unavailable"
        try:
            self.reload()
        except RoomConfigError as exc:
            self.load_reason = "invalid_config"
            logger.error("Invalid startup rooms config: %s", [error["code"] for error in exc.detail])
        except RoomConfigUnavailable:
            logger.warning("Rooms config unavailable; dispatcher disabled until a valid reload")

    @property
    def rooms(self):
        return self._state.rooms

    def automations_for(self, room_key, event):
        return [entry for entry in self._state.automations
                if entry["trigger"]["room"] == room_key and entry["trigger"]["event"] == event]

    def validate(self):
        """Read and validate the configured file without publishing any state."""
        try:
            source = self.config_path.read_text(encoding="utf-8")
        except OSError:
            raise RoomConfigUnavailable("Rooms configuration unavailable") from None
        except UnicodeError:
            raise RoomConfigError([{"path": "$", "code": "invalid_yaml"}]) from None
        return _validate(_load_yaml(source))

    def reload(self):
        candidate = self.validate()
        # One reference publishes rooms, indexes, automations and options together.
        self._state = candidate
        self.load_outcome, self.load_reason = "activated", "loaded"
        logger.info("loaded %d room(s)", len(self.rooms))

    def player_label(self, title, uuid=None) -> str | None:
        """The room this player resolves to the way dispatch resolves it (uuid first, then title, case-insensitive).

        Labelled with the room's configured client title, or the room key when that client
        has no title; None when the player matches no room.
        """
        state = self._state  # one snapshot, so a concurrent reload cannot drop the resolved room
        room = _resolve(state, uuid if isinstance(uuid, str) else None, title if isinstance(title, str) else None)
        if room is None:
            return None
        return _client_label(state, room)

    def match_player(self, payload: dict) -> PlayerMatch | None:
        """The room this payload's player resolves to, with that room's one client label, from one snapshot.

        ``configured`` is False for a matching title carrying a uuid the room does not list: a stop or pause
        from it may be another device that shares the title, so it must not end the room's playback.
        """
        player = (payload or {}).get("Player") or {}
        uuid = player.get("uuid")
        state = self._state
        room = _resolve(state, uuid, player.get("title"))
        if room is None:
            return None
        listed = state.rooms[room]["plex_clients"][0].get("uuid")
        return PlayerMatch(room, _client_label(state, room), not (uuid and listed and uuid != listed))

    def playback_idle_seconds(self) -> int:
        return self._state.options["playback_idle_minutes"] * 60

    def server_allowed(self, payload: dict) -> bool:
        """True unless an allow-list is configured and the payload's ``Server.uuid`` is not on it."""
        allowed = self._state.options["allowed_server_uuids"]
        if allowed is None:
            return True
        server = (payload or {}).get("Server")
        uuid = server.get("uuid") if isinstance(server, dict) else None
        return isinstance(uuid, str) and uuid in allowed

    def dims_for(self, room_key: str, payload: dict) -> bool:
        """Whether a play of this payload's ``Metadata.type`` may dim the room (trimmed, case-insensitive)."""
        types = (self.rooms.get(room_key) or {}).get("dim_media_types")
        if types is None:
            return True
        metadata = (payload or {}).get("Metadata")
        media_type = metadata.get("type") if isinstance(metadata, dict) else None
        return isinstance(media_type, str) and media_type.strip().lower() in {value.strip().lower() for value in types}

    def settings_for(self, room_key: str) -> dict:
        """Dim level and restore fallback in percent, with defaults for omitted fields.

        ``dim_kelvin`` is there only when the room also dims to a colour temperature, ``pause`` (percent) and
        ``pause_limit`` (seconds) only when it has a level for a pause, and ``after_sunset`` only when it dims
        only while the sun is down.
        """
        room = self.rooms.get(room_key) or {}
        settings = {"dim": room.get("dim_brightness_percent", DEFAULT_DIM_PERCENT),
                    "restore": room.get("restore_brightness_percent", DEFAULT_RESTORE_PERCENT)}
        if "dim_color_temp_kelvin" in room:
            settings["dim_kelvin"] = room["dim_color_temp_kelvin"]
        if "pause_brightness_percent" in room:
            settings["pause"] = room["pause_brightness_percent"]
            settings["pause_limit"] = room.get("pause_limit_minutes", DEFAULT_PAUSE_LIMIT_MINUTES) * 60
        if room.get("dim_only_after_sunset"):
            settings["after_sunset"] = True
        return settings

    def lights_for(self, room_key: str) -> list:
        return self.rooms.get(room_key, {}).get("lights", [])

