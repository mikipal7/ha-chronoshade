"""Config flow for ChronoShade integration."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CLOSE_SWITCH_ENTITY_ID,
    CONF_CLOSING_TIME,
    CONF_CLOSING_TIME_MAP,
    CONF_CONTROL_METHOD,
    CONF_COVER_ENTITY_ID,
    CONF_DEVICE_CLASS,
    CONF_IS_BUTTON,
    CONF_OPEN_SWITCH_ENTITY_ID,
    CONF_OPENING_TIME,
    CONF_OPENING_TIME_MAP,
    CONF_STOP_SWITCH_ENTITY_ID,
    CONF_TILTING_TIME_DOWN,
    CONF_TILTING_TIME_UP,
    CONTROL_METHOD_EXISTING_COVER,
    CONTROL_METHOD_SWITCHES,
    CURRENT_CONFIG_VERSION,
    DEFAULT_CLOSING_TIME_MAP,
    DEFAULT_OPENING_TIME_MAP,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_SWITCH_DOMAINS = ["switch", "script", "automation", "input_boolean", "button"]

_DEVICE_CLASS_OPTIONS = [
    {"value": "", "label": "Auto-detect (Blind if tilt, Shade if not)"},
    {"value": "awning", "label": "Awning"},
    {"value": "blind", "label": "Blind"},
    {"value": "curtain", "label": "Curtain"},
    {"value": "damper", "label": "Damper"},
    {"value": "door", "label": "Door"},
    {"value": "garage", "label": "Garage"},
    {"value": "gate", "label": "Gate"},
    {"value": "shade", "label": "Shade"},
    {"value": "shutter", "label": "Shutter"},
    {"value": "window", "label": "Window"},
]

_SWITCH_ENTITY_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=_SWITCH_DOMAINS)
)
_COVER_ENTITY_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["cover"])
)
_DEVICE_CLASS_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(options=_DEVICE_CLASS_OPTIONS)
)
_TIME_NUMBER_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=0.1, max=300, step=0.1, unit_of_measurement="s", mode="box"
    )
)
_TILT_NUMBER_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=0, max=300, step=0.1, unit_of_measurement="s", mode="box"
    )
)


class TimeMapValidator:
    """Validator for time maps with comprehensive error messages."""

    @staticmethod
    def validate_json_format(time_map_str: str) -> dict[str, Any]:
        """Validate JSON format and return parsed data."""
        if not time_map_str or not time_map_str.strip():
            raise vol.Invalid("Time map cannot be empty")

        try:
            data = json.loads(time_map_str)
        except json.JSONDecodeError as err:
            raise vol.Invalid(f"Invalid JSON format: {err}") from err

        if not isinstance(data, dict):
            raise vol.Invalid("Time map must be a JSON object (dictionary)")

        if not data:
            raise vol.Invalid("Time map cannot be empty")

        return data

    @staticmethod
    def validate_time_position_pairs(data: dict[str, Any]) -> dict[float, int]:
        """Validate and convert time-position pairs."""
        time_map: dict[float, int] = {}

        for time_str, position in data.items():
            try:
                time_val = float(time_str)
                if time_val < 0:
                    raise vol.Invalid(f"Time '{time_str}' must be non-negative")
            except (ValueError, TypeError) as err:
                raise vol.Invalid(
                    f"Invalid time value '{time_str}': must be a number"
                ) from err

            try:
                pos_val = int(position)
                if not 0 <= pos_val <= 100:
                    raise vol.Invalid(
                        f"Position {pos_val} at time {time_val} must be between 0 and 100"
                    )
            except (ValueError, TypeError) as err:
                raise vol.Invalid(
                    f"Invalid position value '{position}' at time {time_val}: must be an integer"
                ) from err

            time_map[time_val] = pos_val

        return time_map

    @staticmethod
    def validate_time_sequence(time_map: dict[float, int], map_type: str) -> None:
        """Validate time sequence and position progression."""
        if not time_map:
            raise vol.Invalid(f"{map_type} time map cannot be empty")

        sorted_times = sorted(time_map.keys())
        positions = [time_map[t] for t in sorted_times]

        if sorted_times[0] != 0:
            raise vol.Invalid(
                f"{map_type} time map must start at time 0 (found {sorted_times[0]})"
            )

        if map_type.lower() == "opening":
            if positions[0] != 0:
                raise vol.Invalid(
                    f"Opening time map must start at position 0 (closed), found {positions[0]}"
                )
            if positions[-1] != 100:
                raise vol.Invalid(
                    f"Opening time map must end at position 100 (open), found {positions[-1]}"
                )
            for i in range(1, len(positions)):
                if positions[i] < positions[i - 1]:
                    raise vol.Invalid(
                        f"Opening time map positions must be non-decreasing. "
                        f"Position {positions[i]} at time {sorted_times[i]} is less than "
                        f"position {positions[i - 1]} at time {sorted_times[i - 1]}"
                    )

        elif map_type.lower() == "closing":
            if positions[0] != 100:
                raise vol.Invalid(
                    f"Closing time map must start at position 100 (open), found {positions[0]}"
                )
            if positions[-1] != 0:
                raise vol.Invalid(
                    f"Closing time map must end at position 0 (closed), found {positions[-1]}"
                )
            for i in range(1, len(positions)):
                if positions[i] > positions[i - 1]:
                    raise vol.Invalid(
                        f"Closing time map positions must be non-increasing. "
                        f"Position {positions[i]} at time {sorted_times[i]} is greater than "
                        f"position {positions[i - 1]} at time {sorted_times[i - 1]}"
                    )

    @classmethod
    def validate_time_map(
        cls, time_map_str: str, map_type: str
    ) -> dict[float, int]:
        """Complete validation of time map."""
        data = cls.validate_json_format(time_map_str)
        time_map = cls.validate_time_position_pairs(data)
        cls.validate_time_sequence(time_map, map_type)
        return time_map


def validate_tilt_time(value: Any) -> float | None:
    """Validate tilt time value."""
    if value is None or value == "" or value == 0:
        return None

    try:
        float_val = float(value)
        if float_val == 0:
            return None
        if float_val < 0:
            raise vol.Invalid("Tilt time must be positive")
        if float_val > 300:
            raise vol.Invalid("Tilt time cannot exceed 300 seconds")
        return float_val
    except (ValueError, TypeError) as err:
        raise vol.Invalid(f"Invalid tilt time: {err}") from err


def generate_unique_id(name: str) -> str:
    """Generate a stable unique ID from name."""
    return re.sub(r"[^a-z0-9_]", "_", name.lower().strip())


def format_time_map_for_ui(
    time_map: dict[float, int] | dict[str, int] | dict[Any, Any],
) -> str:
    """Format time map for UI display with proper JSON formatting."""
    if not time_map:
        return "{}"

    string_map = {
        str(key) if not isinstance(key, str) else key: value
        for key, value in time_map.items()
    }
    return json.dumps(string_map, sort_keys=True)


def create_linear_time_map(
    total_time: float, start_position: int, end_position: int
) -> dict[float, int]:
    """Create a linear time map from start to end position over total time."""
    return {0.0: start_position, total_time: end_position}


def _build_switch_entity_fields(
    defaults: dict[str, Any] | None = None,
) -> dict[Any, Any]:
    """Build common switch entity fields for schemas."""
    defaults = defaults or {}
    stop_default = defaults.get(CONF_STOP_SWITCH_ENTITY_ID)
    stop_key = (
        vol.Optional(CONF_STOP_SWITCH_ENTITY_ID, default=stop_default)
        if stop_default
        else vol.Optional(CONF_STOP_SWITCH_ENTITY_ID)
    )
    return {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
        vol.Required(
            CONF_OPEN_SWITCH_ENTITY_ID,
            default=defaults.get(CONF_OPEN_SWITCH_ENTITY_ID, vol.UNDEFINED),
        ): _SWITCH_ENTITY_SELECTOR,
        vol.Required(
            CONF_CLOSE_SWITCH_ENTITY_ID,
            default=defaults.get(CONF_CLOSE_SWITCH_ENTITY_ID, vol.UNDEFINED),
        ): _SWITCH_ENTITY_SELECTOR,
        stop_key: _SWITCH_ENTITY_SELECTOR,
        vol.Optional(
            CONF_IS_BUTTON, default=defaults.get(CONF_IS_BUTTON, False)
        ): bool,
    }


def _build_cover_entity_fields(
    defaults: dict[str, Any] | None = None,
) -> dict[Any, Any]:
    """Build common existing-cover entity fields for schemas."""
    defaults = defaults or {}
    return {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
        vol.Required(
            CONF_COVER_ENTITY_ID,
            default=defaults.get(CONF_COVER_ENTITY_ID, vol.UNDEFINED),
        ): _COVER_ENTITY_SELECTOR,
    }


def _build_tilt_and_class_fields(
    defaults: dict[str, Any] | None = None,
) -> dict[Any, Any]:
    """Build optional tilt and device_class fields for schemas."""
    defaults = defaults or {}
    tilt_down = defaults.get(CONF_TILTING_TIME_DOWN)
    tilt_up = defaults.get(CONF_TILTING_TIME_UP)
    return {
        vol.Optional(
            CONF_TILTING_TIME_DOWN,
            default=tilt_down if tilt_down is not None else vol.UNDEFINED,
        ): _TILT_NUMBER_SELECTOR,
        vol.Optional(
            CONF_TILTING_TIME_UP,
            default=tilt_up if tilt_up is not None else vol.UNDEFINED,
        ): _TILT_NUMBER_SELECTOR,
        vol.Optional(
            CONF_DEVICE_CLASS, default=defaults.get(CONF_DEVICE_CLASS, "")
        ): _DEVICE_CLASS_SELECTOR,
    }


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ChronoShade."""

    VERSION = CURRENT_CONFIG_VERSION

    def _validate_switch_entities(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> bool:
        """Validate switch entities exist in Home Assistant."""
        open_entity = user_input[CONF_OPEN_SWITCH_ENTITY_ID]
        close_entity = user_input[CONF_CLOSE_SWITCH_ENTITY_ID]
        stop_entity = user_input.get(CONF_STOP_SWITCH_ENTITY_ID)

        if self.hass.states.get(open_entity) is None:
            errors[CONF_OPEN_SWITCH_ENTITY_ID] = "entity_not_found"
        if self.hass.states.get(close_entity) is None:
            errors[CONF_CLOSE_SWITCH_ENTITY_ID] = "entity_not_found"
        if stop_entity and self.hass.states.get(stop_entity) is None:
            errors[CONF_STOP_SWITCH_ENTITY_ID] = "entity_not_found"

        return not errors

    def _validate_cover_entity(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> bool:
        """Validate existing cover entity exists in Home Assistant."""
        cover_entity = user_input[CONF_COVER_ENTITY_ID]
        if self.hass.states.get(cover_entity) is None:
            errors[CONF_COVER_ENTITY_ID] = "entity_not_found"
            return False
        return True

    def _parse_time_maps(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> tuple[dict[float, int], dict[float, int]] | None:
        """Validate opening and closing time maps."""
        opening_map = None
        closing_map = None
        try:
            opening_map = TimeMapValidator.validate_time_map(
                user_input[CONF_OPENING_TIME_MAP], "Opening"
            )
        except vol.Invalid:
            errors[CONF_OPENING_TIME_MAP] = "invalid_time_map"

        try:
            closing_map = TimeMapValidator.validate_time_map(
                user_input[CONF_CLOSING_TIME_MAP], "Closing"
            )
        except vol.Invalid:
            errors[CONF_CLOSING_TIME_MAP] = "invalid_time_map"

        if errors or opening_map is None or closing_map is None:
            return None
        return opening_map, closing_map

    def _parse_tilt_times(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> tuple[float | None, float | None] | None:
        """Validate tilt times."""
        tilt_down = None
        tilt_up = None
        try:
            tilt_down = validate_tilt_time(user_input.get(CONF_TILTING_TIME_DOWN))
        except vol.Invalid:
            errors[CONF_TILTING_TIME_DOWN] = "invalid_tilt_time"

        try:
            tilt_up = validate_tilt_time(user_input.get(CONF_TILTING_TIME_UP))
        except vol.Invalid:
            errors[CONF_TILTING_TIME_UP] = "invalid_tilt_time"

        if errors:
            return None
        return tilt_down, tilt_up

    def _detect_button_entity(self, entity_state: Any) -> bool:
        """Detect if entity is a button type."""
        if not entity_state:
            return False

        entity_id = entity_state.entity_id
        if entity_id.split(".", maxsplit=1)[0] == "button":
            return True

        button_patterns = ("button", "press", "push", "momentary")
        entity_name = entity_state.attributes.get("friendly_name", entity_id).lower()
        return any(pattern in entity_name for pattern in button_patterns)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step - choose control method."""
        if user_input is not None:
            if user_input[CONF_CONTROL_METHOD] == CONTROL_METHOD_SWITCHES:
                return await self.async_step_switches()
            return await self.async_step_existing_cover()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CONTROL_METHOD): vol.In(
                        {
                            CONTROL_METHOD_SWITCHES: "Individual switch entities (open/close/stop)",
                            CONTROL_METHOD_EXISTING_COVER: "Existing cover entity",
                        }
                    )
                }
            ),
        )

    async def async_step_switches(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure cover using individual switch entities - choose mode."""
        if user_input is not None:
            config_mode = user_input["config_mode"]
            if config_mode == "standard":
                return await self.async_step_switches_standard()
            if config_mode == "advanced":
                return await self.async_step_switches_advanced()
            return await self.async_step_switches_automatic()

        return self.async_show_form(
            step_id="switches",
            data_schema=vol.Schema(
                {
                    vol.Required("config_mode"): vol.In(
                        {
                            "standard": "Standard - Simple time and position setup",
                            "advanced": "Advanced - Full JSON time maps",
                            "automatic": "Automatic - Quick setup with detection",
                        }
                    )
                }
            ),
        )

    async def async_step_switches_standard(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure cover using standard switch mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_switch_entities(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and tilts is not None:
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                opening_map = create_linear_time_map(
                    float(user_input[CONF_OPENING_TIME]), 0, 100
                )
                closing_map = create_linear_time_map(
                    float(user_input[CONF_CLOSING_TIME]), 100, 0
                )
                tilt_down, tilt_up = tilts

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_SWITCHES,
                        CONF_OPEN_SWITCH_ENTITY_ID: user_input[CONF_OPEN_SWITCH_ENTITY_ID],
                        CONF_CLOSE_SWITCH_ENTITY_ID: user_input[CONF_CLOSE_SWITCH_ENTITY_ID],
                        CONF_STOP_SWITCH_ENTITY_ID: user_input.get(CONF_STOP_SWITCH_ENTITY_ID),
                        CONF_IS_BUTTON: user_input.get(CONF_IS_BUTTON, False),
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="switches_standard",
            data_schema=vol.Schema(
                {
                    **_build_switch_entity_fields(),
                    vol.Required(CONF_OPENING_TIME, default=10.0): _TIME_NUMBER_SELECTOR,
                    vol.Required(CONF_CLOSING_TIME, default=10.0): _TIME_NUMBER_SELECTOR,
                    **_build_tilt_and_class_fields(),
                }
            ),
            errors=errors,
        )

    async def async_step_switches_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure cover using advanced switch mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_switch_entities(user_input, errors)
            maps = self._parse_time_maps(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and maps is not None and tilts is not None:
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                opening_map, closing_map = maps
                tilt_down, tilt_up = tilts

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_SWITCHES,
                        CONF_OPEN_SWITCH_ENTITY_ID: user_input[CONF_OPEN_SWITCH_ENTITY_ID],
                        CONF_CLOSE_SWITCH_ENTITY_ID: user_input[CONF_CLOSE_SWITCH_ENTITY_ID],
                        CONF_STOP_SWITCH_ENTITY_ID: user_input.get(CONF_STOP_SWITCH_ENTITY_ID),
                        CONF_IS_BUTTON: user_input.get(CONF_IS_BUTTON, False),
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="switches_advanced",
            data_schema=vol.Schema(
                {
                    **_build_switch_entity_fields(),
                    vol.Required(
                        CONF_OPENING_TIME_MAP,
                        default=format_time_map_for_ui(DEFAULT_OPENING_TIME_MAP),
                    ): str,
                    vol.Required(
                        CONF_CLOSING_TIME_MAP,
                        default=format_time_map_for_ui(DEFAULT_CLOSING_TIME_MAP),
                    ): str,
                    **_build_tilt_and_class_fields(),
                }
            ),
            description_placeholders={"example": '{"0": 0, "5": 50, "10": 100}'},
            errors=errors,
        )

    async def async_step_switches_automatic(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure cover using automatic switch mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if self._validate_switch_entities(user_input, errors):
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                open_entity = user_input[CONF_OPEN_SWITCH_ENTITY_ID]
                is_button = self._detect_button_entity(self.hass.states.get(open_entity))

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_SWITCHES,
                        CONF_OPEN_SWITCH_ENTITY_ID: open_entity,
                        CONF_CLOSE_SWITCH_ENTITY_ID: user_input[CONF_CLOSE_SWITCH_ENTITY_ID],
                        CONF_STOP_SWITCH_ENTITY_ID: user_input.get(CONF_STOP_SWITCH_ENTITY_ID),
                        CONF_IS_BUTTON: is_button,
                        CONF_OPENING_TIME_MAP: DEFAULT_OPENING_TIME_MAP.copy(),
                        CONF_CLOSING_TIME_MAP: DEFAULT_CLOSING_TIME_MAP.copy(),
                        CONF_TILTING_TIME_DOWN: None,
                        CONF_TILTING_TIME_UP: None,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="switches_automatic",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME): str,
                    vol.Required(CONF_OPEN_SWITCH_ENTITY_ID): _SWITCH_ENTITY_SELECTOR,
                    vol.Required(CONF_CLOSE_SWITCH_ENTITY_ID): _SWITCH_ENTITY_SELECTOR,
                    vol.Optional(CONF_STOP_SWITCH_ENTITY_ID): _SWITCH_ENTITY_SELECTOR,
                    vol.Optional(CONF_DEVICE_CLASS, default=""): _DEVICE_CLASS_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_existing_cover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure cover using existing cover entity - choose mode."""
        if user_input is not None:
            config_mode = user_input["config_mode"]
            if config_mode == "standard":
                return await self.async_step_existing_cover_standard()
            if config_mode == "advanced":
                return await self.async_step_existing_cover_advanced()
            return await self.async_step_existing_cover_automatic()

        return self.async_show_form(
            step_id="existing_cover",
            data_schema=vol.Schema(
                {
                    vol.Required("config_mode"): vol.In(
                        {
                            "standard": "Standard - Simple time and position setup",
                            "advanced": "Advanced - Full JSON time maps",
                            "automatic": "Automatic - Quick setup with defaults",
                        }
                    )
                }
            ),
        )

    async def async_step_existing_cover_standard(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure existing cover using standard mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_cover_entity(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and tilts is not None:
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                opening_map = create_linear_time_map(
                    float(user_input[CONF_OPENING_TIME]), 0, 100
                )
                closing_map = create_linear_time_map(
                    float(user_input[CONF_CLOSING_TIME]), 100, 0
                )
                tilt_down, tilt_up = tilts

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_EXISTING_COVER,
                        CONF_COVER_ENTITY_ID: user_input[CONF_COVER_ENTITY_ID],
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="existing_cover_standard",
            data_schema=vol.Schema(
                {
                    **_build_cover_entity_fields(),
                    vol.Required(CONF_OPENING_TIME, default=10.0): _TIME_NUMBER_SELECTOR,
                    vol.Required(CONF_CLOSING_TIME, default=10.0): _TIME_NUMBER_SELECTOR,
                    **_build_tilt_and_class_fields(),
                }
            ),
            errors=errors,
        )

    async def async_step_existing_cover_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure existing cover using advanced mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_cover_entity(user_input, errors)
            maps = self._parse_time_maps(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and maps is not None and tilts is not None:
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                opening_map, closing_map = maps
                tilt_down, tilt_up = tilts

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_EXISTING_COVER,
                        CONF_COVER_ENTITY_ID: user_input[CONF_COVER_ENTITY_ID],
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="existing_cover_advanced",
            data_schema=vol.Schema(
                {
                    **_build_cover_entity_fields(),
                    vol.Required(
                        CONF_OPENING_TIME_MAP,
                        default=format_time_map_for_ui(DEFAULT_OPENING_TIME_MAP),
                    ): str,
                    vol.Required(
                        CONF_CLOSING_TIME_MAP,
                        default=format_time_map_for_ui(DEFAULT_CLOSING_TIME_MAP),
                    ): str,
                    **_build_tilt_and_class_fields(),
                }
            ),
            description_placeholders={"example": '{"0": 0, "5": 50, "10": 100}'},
            errors=errors,
        )

    async def async_step_existing_cover_automatic(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure existing cover using automatic mode."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if self._validate_cover_entity(user_input, errors):
                name = user_input[CONF_NAME]
                await self.async_set_unique_id(generate_unique_id(name))
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_NAME: name,
                        CONF_CONTROL_METHOD: CONTROL_METHOD_EXISTING_COVER,
                        CONF_COVER_ENTITY_ID: user_input[CONF_COVER_ENTITY_ID],
                        CONF_OPENING_TIME_MAP: DEFAULT_OPENING_TIME_MAP.copy(),
                        CONF_CLOSING_TIME_MAP: DEFAULT_CLOSING_TIME_MAP.copy(),
                        CONF_TILTING_TIME_DOWN: None,
                        CONF_TILTING_TIME_UP: None,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="existing_cover_automatic",
            data_schema=vol.Schema(
                {
                    **_build_cover_entity_fields(),
                    vol.Optional(CONF_DEVICE_CLASS, default=""): _DEVICE_CLASS_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration."""
        config_entry = self._get_reconfigure_entry()
        control_method = config_entry.data.get(
            CONF_CONTROL_METHOD, CONTROL_METHOD_SWITCHES
        )
        if control_method == CONTROL_METHOD_SWITCHES:
            return await self.async_step_reconfigure_switches(user_input)
        return await self.async_step_reconfigure_existing_cover(user_input)

    async def async_step_reconfigure_switches(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration for switch-based covers."""
        config_entry = self._get_reconfigure_entry()
        current_data = config_entry.data
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_switch_entities(user_input, errors)
            maps = self._parse_time_maps(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and maps is not None and tilts is not None:
                opening_map, closing_map = maps
                tilt_down, tilt_up = tilts
                return self.async_update_reload_and_abort(
                    config_entry,
                    title=user_input[CONF_NAME],
                    data_updates={
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_OPEN_SWITCH_ENTITY_ID: user_input[CONF_OPEN_SWITCH_ENTITY_ID],
                        CONF_CLOSE_SWITCH_ENTITY_ID: user_input[CONF_CLOSE_SWITCH_ENTITY_ID],
                        CONF_STOP_SWITCH_ENTITY_ID: user_input.get(CONF_STOP_SWITCH_ENTITY_ID),
                        CONF_IS_BUTTON: user_input.get(CONF_IS_BUTTON, False),
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="reconfigure_switches",
            data_schema=vol.Schema(
                {
                    **_build_switch_entity_fields(current_data),
                    vol.Required(
                        CONF_OPENING_TIME_MAP,
                        default=format_time_map_for_ui(
                            current_data.get(
                                CONF_OPENING_TIME_MAP, DEFAULT_OPENING_TIME_MAP
                            )
                        ),
                    ): str,
                    vol.Required(
                        CONF_CLOSING_TIME_MAP,
                        default=format_time_map_for_ui(
                            current_data.get(
                                CONF_CLOSING_TIME_MAP, DEFAULT_CLOSING_TIME_MAP
                            )
                        ),
                    ): str,
                    **_build_tilt_and_class_fields(current_data),
                }
            ),
            description_placeholders={"example": '{"0": 0, "5": 50, "10": 100}'},
            errors=errors,
        )

    async def async_step_reconfigure_existing_cover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration for existing cover."""
        config_entry = self._get_reconfigure_entry()
        current_data = config_entry.data
        errors: dict[str, str] = {}

        if user_input is not None:
            self._validate_cover_entity(user_input, errors)
            maps = self._parse_time_maps(user_input, errors)
            tilts = self._parse_tilt_times(user_input, errors)

            if not errors and maps is not None and tilts is not None:
                opening_map, closing_map = maps
                tilt_down, tilt_up = tilts
                return self.async_update_reload_and_abort(
                    config_entry,
                    title=user_input[CONF_NAME],
                    data_updates={
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_COVER_ENTITY_ID: user_input[CONF_COVER_ENTITY_ID],
                        CONF_OPENING_TIME_MAP: opening_map,
                        CONF_CLOSING_TIME_MAP: closing_map,
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                        CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS, ""),
                    },
                )

        return self.async_show_form(
            step_id="reconfigure_existing_cover",
            data_schema=vol.Schema(
                {
                    **_build_cover_entity_fields(current_data),
                    vol.Required(
                        CONF_OPENING_TIME_MAP,
                        default=format_time_map_for_ui(
                            current_data.get(
                                CONF_OPENING_TIME_MAP, DEFAULT_OPENING_TIME_MAP
                            )
                        ),
                    ): str,
                    vol.Required(
                        CONF_CLOSING_TIME_MAP,
                        default=format_time_map_for_ui(
                            current_data.get(
                                CONF_CLOSING_TIME_MAP, DEFAULT_CLOSING_TIME_MAP
                            )
                        ),
                    ): str,
                    **_build_tilt_and_class_fields(current_data),
                }
            ),
            description_placeholders={"example": '{"0": 0, "5": 50, "10": 100}'},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for ChronoShade."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            tilt_down = None
            tilt_up = None
            try:
                tilt_down = validate_tilt_time(user_input.get(CONF_TILTING_TIME_DOWN))
            except vol.Invalid:
                errors[CONF_TILTING_TIME_DOWN] = "invalid_tilt_time"

            try:
                tilt_up = validate_tilt_time(user_input.get(CONF_TILTING_TIME_UP))
            except vol.Invalid:
                errors[CONF_TILTING_TIME_UP] = "invalid_tilt_time"

            if not errors:
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_TILTING_TIME_DOWN: tilt_down,
                        CONF_TILTING_TIME_UP: tilt_up,
                    },
                )

        tilt_down_default = self.config_entry.options.get(
            CONF_TILTING_TIME_DOWN, self.config_entry.data.get(CONF_TILTING_TIME_DOWN)
        )
        tilt_up_default = self.config_entry.options.get(
            CONF_TILTING_TIME_UP, self.config_entry.data.get(CONF_TILTING_TIME_UP)
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_TILTING_TIME_DOWN,
                        default=tilt_down_default
                        if tilt_down_default is not None
                        else vol.UNDEFINED,
                    ): _TILT_NUMBER_SELECTOR,
                    vol.Optional(
                        CONF_TILTING_TIME_UP,
                        default=tilt_up_default
                        if tilt_up_default is not None
                        else vol.UNDEFINED,
                    ): _TILT_NUMBER_SELECTOR,
                }
            ),
            errors=errors,
        )
