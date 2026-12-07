"""ChronoShade - Precision time-based cover control with position-time maps."""
from __future__ import annotations

from datetime import timedelta
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_CURRENT_TILT_POSITION,
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_NAME,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    SERVICE_STOP_COVER,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CLOSE_SWITCH_ENTITY_ID,
    CONF_CLOSING_TIME_MAP,
    CONF_CONTROL_METHOD,
    CONF_COVER_ENTITY_ID,
    CONF_DEVICE_CLASS,
    CONF_IS_BUTTON,
    CONF_OPEN_SWITCH_ENTITY_ID,
    CONF_OPENING_TIME_MAP,
    CONF_STOP_SWITCH_ENTITY_ID,
    CONF_TILTING_TIME_DOWN,
    CONF_TILTING_TIME_UP,
    CONTROL_METHOD_SWITCHES,
    DOMAIN,
    MANUFACTURER,
    MODEL,
    SERVICE_SET_KNOWN_POSITION,
    SERVICE_SET_KNOWN_TILT_POSITION,
)

_LOGGER = logging.getLogger(__name__)

# Preserved for backward compatibility with existing entity/device registries
_LEGACY_UNIQUE_ID_PREFIX = "cover_time_based"

POSITION_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_POSITION): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=100)
        ),
    }
)
TILT_POSITION_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_POSITION): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=100)
        ),
    }
)


class PositionCalculator:
    """Calculate cover position based on time maps."""

    def __init__(
        self, opening_time_map: dict[float, int], closing_time_map: dict[float, int]
    ) -> None:
        """Initialize the position calculator."""
        self._opening_time_map = self._validate_and_sort_time_map(
            opening_time_map, "opening"
        )
        self._closing_time_map = self._validate_and_sort_time_map(
            closing_time_map, "closing"
        )

        self._current_position = 0  # 0 = closed, 100 = open
        self._is_moving = False
        self._movement_start_time: float | None = None
        self._movement_direction: str | None = None  # "opening" or "closing"
        self._target_position: int | None = None
        self._start_position: int | None = None
        self._movement_duration: float | None = None
        self._movement_start_map_time: float | None = None

    def _validate_and_sort_time_map(
        self, time_map: dict[float, int], map_type: str
    ) -> dict[float, int]:
        """Validate and sort time map."""
        if not time_map:
            raise vol.Invalid(f"{map_type} time map cannot be empty")

        converted_map: dict[float, int] = {}
        for time_key, position in time_map.items():
            try:
                float_time = float(time_key)
                int_position = int(position)
                converted_map[float_time] = int_position
            except (ValueError, TypeError) as err:
                _LOGGER.error(
                    "Invalid time or position in %s time map: %s=%s, error: %s",
                    map_type,
                    time_key,
                    position,
                    err,
                )
                raise vol.Invalid(
                    f"Invalid time or position in {map_type} time map: {time_key}={position}"
                ) from err

        sorted_map = dict(sorted(converted_map.items()))
        times = list(sorted_map.keys())
        positions = list(sorted_map.values())

        first_time = times[0]
        if abs(first_time) > 0.001:
            _LOGGER.warning(
                "%s time map doesn't start at time 0 (starts at %s). Auto-correcting",
                map_type,
                first_time,
            )
            sorted_map = {
                time_val - first_time: pos_val
                for time_val, pos_val in sorted_map.items()
            }
            positions = list(sorted_map.values())

        for pos in positions:
            if not 0 <= pos <= 100:
                raise vol.Invalid(
                    f"Position {pos} in {map_type} time map must be between 0 and 100"
                )

        if map_type == "opening":
            if positions[0] != 0:
                raise vol.Invalid(
                    "Opening time map must start at position 0 (closed)"
                )
            if positions[-1] != 100:
                raise vol.Invalid(
                    "Opening time map must end at position 100 (open)"
                )
            for i in range(1, len(positions)):
                if positions[i] < positions[i - 1]:
                    raise vol.Invalid(
                        "Opening time map positions must be non-decreasing"
                    )
        else:
            if positions[0] != 100:
                raise vol.Invalid(
                    "Closing time map must start at position 100 (open)"
                )
            if positions[-1] != 0:
                raise vol.Invalid(
                    "Closing time map must end at position 0 (closed)"
                )
            for i in range(1, len(positions)):
                if positions[i] > positions[i - 1]:
                    raise vol.Invalid(
                        "Closing time map positions must be non-increasing"
                    )

        return sorted_map

    def _interpolate_position(
        self, elapsed_time: float, time_map: dict[float, int]
    ) -> int:
        """Interpolate position based on elapsed time and time map."""
        times = list(time_map.keys())
        positions = list(time_map.values())

        if elapsed_time <= times[0]:
            return positions[0]
        if elapsed_time >= times[-1]:
            return positions[-1]

        for i in range(len(times) - 1):
            if times[i] <= elapsed_time <= times[i + 1]:
                time_diff = times[i + 1] - times[i]
                if time_diff <= 0:
                    return positions[i + 1]
                pos_diff = positions[i + 1] - positions[i]
                time_ratio = (elapsed_time - times[i]) / time_diff
                return round(positions[i] + (pos_diff * time_ratio))

        return positions[-1]

    def _find_time_for_position(
        self, target_position: int, time_map: dict[float, int]
    ) -> float:
        """Find the time needed to reach a target position."""
        times = list(time_map.keys())
        positions = list(time_map.values())

        if target_position in positions:
            idx = positions.index(target_position)
            return times[idx]

        for i in range(len(positions) - 1):
            pos1, pos2 = positions[i], positions[i + 1]
            if min(pos1, pos2) <= target_position <= max(pos1, pos2):
                time1, time2 = times[i], times[i + 1]
                pos_diff = pos2 - pos1
                if pos_diff == 0:
                    return time1
                time_diff = time2 - time1
                pos_ratio = (target_position - pos1) / pos_diff
                return time1 + (time_diff * pos_ratio)

        return times[-1]

    def start_opening(self, target_position: int = 100) -> None:
        """Start opening movement to target position."""
        self._current_position = self.get_current_position()
        if target_position <= self._current_position:
            self.stop()
            return

        start_map_time = self._find_time_for_position(
            self._current_position, self._opening_time_map
        )
        target_map_time = self._find_time_for_position(
            target_position, self._opening_time_map
        )

        self._is_moving = True
        self._movement_direction = "opening"
        self._movement_start_time = dt_util.utcnow().timestamp()
        self._start_position = self._current_position
        self._target_position = target_position
        self._movement_start_map_time = start_map_time
        self._movement_duration = abs(target_map_time - start_map_time)

        _LOGGER.debug(
            "Starting opening from %s to %s, duration: %.2fs",
            self._current_position,
            target_position,
            self._movement_duration,
        )

    def start_closing(self, target_position: int = 0) -> None:
        """Start closing movement to target position."""
        self._current_position = self.get_current_position()
        if target_position >= self._current_position:
            self.stop()
            return

        start_map_time = self._find_time_for_position(
            self._current_position, self._closing_time_map
        )
        target_map_time = self._find_time_for_position(
            target_position, self._closing_time_map
        )

        self._is_moving = True
        self._movement_direction = "closing"
        self._movement_start_time = dt_util.utcnow().timestamp()
        self._start_position = self._current_position
        self._target_position = target_position
        self._movement_start_map_time = start_map_time
        self._movement_duration = abs(target_map_time - start_map_time)

        _LOGGER.debug(
            "Starting closing from %s to %s, duration: %.2fs",
            self._current_position,
            target_position,
            self._movement_duration,
        )

    def get_current_position(self) -> int:
        """Get current position, updating if moving."""
        if not self._is_moving:
            return self._current_position

        assert self._movement_start_time is not None
        assert self._movement_duration is not None
        assert self._target_position is not None
        assert self._movement_start_map_time is not None

        elapsed_time = max(
            0.0, dt_util.utcnow().timestamp() - self._movement_start_time
        )

        if self._movement_duration <= 0 or elapsed_time >= self._movement_duration:
            self._current_position = self._target_position
            return self._current_position

        time_map = (
            self._opening_time_map
            if self._movement_direction == "opening"
            else self._closing_time_map
        )
        map_time = self._movement_start_map_time + elapsed_time
        self._current_position = self._interpolate_position(map_time, time_map)
        return self._current_position

    def is_moving(self) -> bool:
        """Check if cover is currently moving."""
        return self._is_moving

    @property
    def movement_direction(self) -> str | None:
        """Return current movement direction."""
        return self._movement_direction

    def has_reached_target(self) -> bool:
        """Check if cover has reached its target position."""
        if not self._is_moving:
            return True

        assert self._movement_start_time is not None
        assert self._movement_duration is not None

        self.get_current_position()
        elapsed_time = dt_util.utcnow().timestamp() - self._movement_start_time
        return elapsed_time >= self._movement_duration

    def stop(self) -> None:
        """Stop movement and update current position."""
        if self._is_moving:
            self._current_position = self.get_current_position()
            self._is_moving = False
            self._movement_start_time = None
            self._movement_direction = None
            self._target_position = None
            self._start_position = None
            self._movement_duration = None
            self._movement_start_map_time = None
            _LOGGER.debug("Stopped at position %s", self._current_position)

    def set_position(self, position: int) -> None:
        """Set known position."""
        self.stop()
        self._current_position = max(0, min(100, position))
        _LOGGER.debug("Set known position to %s", self._current_position)

    def is_closed(self) -> bool:
        """Check if cover is closed."""
        return self.get_current_position() == 0

    def is_open(self) -> bool:
        """Check if cover is open."""
        return self.get_current_position() == 100


class TiltCalculator:
    """Linear tilt calculator."""

    def __init__(self, tilt_time_down: float, tilt_time_up: float) -> None:
        """Initialize tilt calculator."""
        self._tilt_time_down = tilt_time_down
        self._tilt_time_up = tilt_time_up
        self._current_position = 0  # 0 = closed, 100 = open
        self._is_moving = False
        self._movement_start_time: float | None = None
        self._movement_direction: str | None = None
        self._target_position: int | None = None
        self._start_position: int | None = None
        self._movement_duration: float | None = None

    def start_opening(self, target_position: int = 100) -> None:
        """Start opening tilt."""
        self._current_position = self.get_current_position()
        if target_position <= self._current_position:
            self.stop()
            return

        self._is_moving = True
        self._movement_direction = "opening"
        self._movement_start_time = dt_util.utcnow().timestamp()
        self._start_position = self._current_position
        self._target_position = target_position
        distance_ratio = (target_position - self._current_position) / 100.0
        self._movement_duration = max(0.0, self._tilt_time_up * distance_ratio)

    def start_closing(self, target_position: int = 0) -> None:
        """Start closing tilt."""
        self._current_position = self.get_current_position()
        if target_position >= self._current_position:
            self.stop()
            return

        self._is_moving = True
        self._movement_direction = "closing"
        self._movement_start_time = dt_util.utcnow().timestamp()
        self._start_position = self._current_position
        self._target_position = target_position
        distance_ratio = (self._current_position - target_position) / 100.0
        self._movement_duration = max(0.0, self._tilt_time_down * distance_ratio)

    def get_current_position(self) -> int:
        """Get current tilt position."""
        if not self._is_moving:
            return self._current_position

        assert self._movement_start_time is not None
        assert self._movement_duration is not None
        assert self._start_position is not None
        assert self._target_position is not None

        elapsed_time = max(
            0.0, dt_util.utcnow().timestamp() - self._movement_start_time
        )
        if self._movement_duration <= 0 or elapsed_time >= self._movement_duration:
            self._current_position = self._target_position
            return self._current_position

        progress = elapsed_time / self._movement_duration
        new_position = self._start_position + (
            (self._target_position - self._start_position) * progress
        )
        self._current_position = round(new_position)
        return self._current_position

    def is_moving(self) -> bool:
        """Check if tilt is moving."""
        return self._is_moving

    @property
    def movement_direction(self) -> str | None:
        """Return current tilt movement direction."""
        return self._movement_direction

    def has_reached_target(self) -> bool:
        """Check if tilt has reached target."""
        if not self._is_moving:
            return True

        assert self._movement_start_time is not None
        assert self._movement_duration is not None

        self.get_current_position()
        elapsed_time = dt_util.utcnow().timestamp() - self._movement_start_time
        return elapsed_time >= self._movement_duration

    def stop(self) -> None:
        """Stop tilt movement."""
        if self._is_moving:
            self._current_position = self.get_current_position()
            self._is_moving = False
            self._movement_start_time = None
            self._movement_direction = None
            self._target_position = None
            self._start_position = None
            self._movement_duration = None

    def set_position(self, position: int) -> None:
        """Set known tilt position."""
        self.stop()
        self._current_position = max(0, min(100, position))


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ChronoShade from a config entry."""
    cover = CoverTimeBased(config_entry=config_entry, hass=hass)
    async_add_entities([cover])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_SET_KNOWN_POSITION, POSITION_SCHEMA, "set_known_position"
    )
    platform.async_register_entity_service(
        SERVICE_SET_KNOWN_TILT_POSITION,
        TILT_POSITION_SCHEMA,
        "set_known_tilt_position",
    )


class CoverTimeBased(CoverEntity, RestoreEntity):
    """Cover entity with time-based position maps."""

    _attr_should_poll = False
    _attr_assumed_state = True

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant) -> None:
        """Initialize the cover."""
        self.hass = hass
        self.config_entry = config_entry
        config = config_entry.data
        options = config_entry.options

        self._name = config[CONF_NAME]
        self._unique_id = re.sub(r"[^a-z0-9_]", "_", self._name.lower())
        self._device_id = config_entry.entry_id

        self._control_method = config.get(CONF_CONTROL_METHOD, CONTROL_METHOD_SWITCHES)

        self.position_calc = PositionCalculator(
            config[CONF_OPENING_TIME_MAP], config[CONF_CLOSING_TIME_MAP]
        )

        self._tilt_time_down = options.get(
            CONF_TILTING_TIME_DOWN, config.get(CONF_TILTING_TIME_DOWN)
        )
        self._tilt_time_up = options.get(
            CONF_TILTING_TIME_UP, config.get(CONF_TILTING_TIME_UP)
        )
        if self._has_tilt_support():
            self.tilt_calc = TiltCalculator(self._tilt_time_down, self._tilt_time_up)

        self._device_class = config.get(CONF_DEVICE_CLASS, "")

        if self._control_method == CONTROL_METHOD_SWITCHES:
            self._open_switch_entity_id = config.get(CONF_OPEN_SWITCH_ENTITY_ID)
            self._close_switch_entity_id = config.get(CONF_CLOSE_SWITCH_ENTITY_ID)
            self._stop_switch_entity_id = config.get(CONF_STOP_SWITCH_ENTITY_ID)
            self._is_button = config.get(CONF_IS_BUTTON, False)
            self._cover_entity_id = None
        else:
            self._cover_entity_id = config.get(CONF_COVER_ENTITY_ID)
            self._open_switch_entity_id = None
            self._close_switch_entity_id = None
            self._stop_switch_entity_id = None
            self._is_button = False

        self._unsubscribe_auto_updater: CALLBACK_TYPE | None = None
        self._button_timers: dict[str, CALLBACK_TYPE] = {}

    async def async_added_to_hass(self) -> None:
        """Restore previous state."""
        await super().async_added_to_hass()
        old_state = await self.async_get_last_state()
        _LOGGER.debug("async_added_to_hass :: oldState %s", old_state)

        if (
            old_state is not None
            and old_state.attributes.get(ATTR_CURRENT_POSITION) is not None
        ):
            position = int(old_state.attributes[ATTR_CURRENT_POSITION])
            self.position_calc.set_position(position)

            if (
                self._has_tilt_support()
                and old_state.attributes.get(ATTR_CURRENT_TILT_POSITION) is not None
            ):
                tilt_position = int(old_state.attributes[ATTR_CURRENT_TILT_POSITION])
                self.tilt_calc.set_position(tilt_position)

    async def async_will_remove_from_hass(self) -> None:
        """Clean up timers when entity is removed."""
        self.stop_auto_updater()
        for cancel_timer in self._button_timers.values():
            cancel_timer()
        self._button_timers.clear()
        await super().async_will_remove_from_hass()

    @property
    def name(self) -> str:
        """Return the name of the cover."""
        return self._name

    @property
    def unique_id(self) -> str:
        """Return the unique id."""
        return f"{_LEGACY_UNIQUE_ID_PREFIX}_{self._unique_id}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(_LEGACY_UNIQUE_ID_PREFIX, self._device_id)},
            name=self._name,
            manufacturer=MANUFACTURER,
            model=MODEL,
            sw_version=str(self.config_entry.version),
            configuration_url=f"homeassistant://config/integrations/integration/{DOMAIN}",
        )

    @property
    def device_class(self) -> CoverDeviceClass:
        """Return the device class of the cover."""
        try:
            if self._device_class and str(self._device_class).strip():
                if isinstance(self._device_class, str):
                    try:
                        return getattr(CoverDeviceClass, self._device_class.upper())
                    except AttributeError:
                        _LOGGER.warning(
                            "Invalid device class '%s', using auto-detection",
                            self._device_class,
                        )
                else:
                    return self._device_class

            if self._has_tilt_support():
                return CoverDeviceClass.BLIND
            return CoverDeviceClass.SHADE

        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Error determining device class, defaulting to SHADE: %s", err
            )
            return CoverDeviceClass.SHADE

    @property
    def current_cover_position(self) -> int | None:
        """Return the current position of the cover."""
        return self.position_calc.get_current_position()

    @property
    def current_cover_tilt_position(self) -> int | None:
        """Return the current tilt of the cover."""
        if self._has_tilt_support():
            return self.tilt_calc.get_current_position()
        return None

    @property
    def is_opening(self) -> bool:
        """Return if the cover is opening or not."""
        return (
            self.position_calc.is_moving()
            and self.position_calc.movement_direction == "opening"
        ) or (
            self._has_tilt_support()
            and self.tilt_calc.is_moving()
            and self.tilt_calc.movement_direction == "opening"
        )

    @property
    def is_closing(self) -> bool:
        """Return if the cover is closing or not."""
        return (
            self.position_calc.is_moving()
            and self.position_calc.movement_direction == "closing"
        ) or (
            self._has_tilt_support()
            and self.tilt_calc.is_moving()
            and self.tilt_calc.movement_direction == "closing"
        )

    @property
    def is_closed(self) -> bool:
        """Return if the cover is closed."""
        return self.position_calc.is_closed()
    
    @property
    def supported_features(self) -> CoverEntityFeature:
        """Flag supported features."""
        supported_features = (
            CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | 
            CoverEntityFeature.STOP | CoverEntityFeature.SET_POSITION
        )
        
        if self._has_tilt_support():
            supported_features |= (
                CoverEntityFeature.OPEN_TILT | CoverEntityFeature.CLOSE_TILT | 
                CoverEntityFeature.STOP_TILT | CoverEntityFeature.SET_TILT_POSITION
            )
        
        return supported_features
    
    async def async_set_cover_position(self, **kwargs):
        """Move the cover to a specific position."""
        if ATTR_POSITION in kwargs:
            position = kwargs[ATTR_POSITION]
            _LOGGER.debug("async_set_cover_position: %d", position)
            await self.set_position(position)
    
    async def async_set_cover_tilt_position(self, **kwargs):
        """Move the cover tilt to a specific position."""
        if ATTR_TILT_POSITION in kwargs:
            position = kwargs[ATTR_TILT_POSITION]
            _LOGGER.debug("async_set_cover_tilt_position: %d", position)
            await self.set_tilt_position(position)
    
    async def async_close_cover(self, **kwargs):
        """Close the cover."""
        _LOGGER.debug("async_close_cover")
        current_position = self.position_calc.get_current_position()
        if current_position > 0:
            self.position_calc.start_closing()
            self.start_auto_updater()
            self._update_tilt_before_travel(SERVICE_CLOSE_COVER)
            await self._async_handle_command(SERVICE_CLOSE_COVER)
    
    async def async_open_cover(self, **kwargs):
        """Open the cover."""
        _LOGGER.debug("async_open_cover")
        current_position = self.position_calc.get_current_position()
        if current_position < 100:
            self.position_calc.start_opening()
            self.start_auto_updater()
            self._update_tilt_before_travel(SERVICE_OPEN_COVER)
            await self._async_handle_command(SERVICE_OPEN_COVER)
    
    async def async_close_cover_tilt(self, **kwargs):
        """Close the cover tilt."""
        _LOGGER.debug("async_close_cover_tilt")
        if self._has_tilt_support():
            current_position = self.tilt_calc.get_current_position()
            if current_position > 0:
                self.tilt_calc.start_closing()
                self.start_auto_updater()
                await self._async_handle_command(SERVICE_CLOSE_COVER)
    
    async def async_open_cover_tilt(self, **kwargs):
        """Open the cover tilt."""
        _LOGGER.debug("async_open_cover_tilt")
        if self._has_tilt_support():
            current_position = self.tilt_calc.get_current_position()
            if current_position < 100:
                self.tilt_calc.start_opening()
                self.start_auto_updater()
                await self._async_handle_command(SERVICE_OPEN_COVER)
    
    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover."""
        _LOGGER.debug("async_stop_cover")
        self._handle_stop()
        await self._async_handle_command(SERVICE_STOP_COVER)

    async def async_stop_cover_tilt(self, **kwargs: Any) -> None:
        """Stop the cover tilt."""
        await self.async_stop_cover(**kwargs)

    async def set_position(self, position: int) -> None:
        """Move cover to a designated position."""
        _LOGGER.debug("set_position to %d", position)
        current_position = self.position_calc.get_current_position()

        if position > current_position:
            self.position_calc.start_opening(position)
            self.start_auto_updater()
            self._update_tilt_before_travel(SERVICE_OPEN_COVER)
            await self._async_handle_command(SERVICE_OPEN_COVER)
        elif position < current_position:
            self.position_calc.start_closing(position)
            self.start_auto_updater()
            self._update_tilt_before_travel(SERVICE_CLOSE_COVER)
            await self._async_handle_command(SERVICE_CLOSE_COVER)
        elif self.position_calc.is_moving():
            await self.async_stop_cover()

    async def set_tilt_position(self, position: int) -> None:
        """Move cover tilt to a designated position."""
        if not self._has_tilt_support():
            return

        _LOGGER.debug("set_tilt_position to %d", position)
        current_position = self.tilt_calc.get_current_position()

        if position > current_position:
            self.tilt_calc.start_opening(position)
            self.start_auto_updater()
            await self._async_handle_command(SERVICE_OPEN_COVER)
        elif position < current_position:
            self.tilt_calc.start_closing(position)
            self.start_auto_updater()
            await self._async_handle_command(SERVICE_CLOSE_COVER)
        elif self.tilt_calc.is_moving():
            await self.async_stop_cover()

    def _handle_stop(self) -> None:
        """Handle stop command."""
        if self.position_calc.is_moving():
            _LOGGER.debug("_handle_stop :: stopping cover movement")
            self.position_calc.stop()
            self.stop_auto_updater()

        if self._has_tilt_support() and self.tilt_calc.is_moving():
            _LOGGER.debug("_handle_stop :: stopping tilt movement")
            self.tilt_calc.stop()
            self.stop_auto_updater()

    def start_auto_updater(self) -> None:
        """Start the autoupdater to update HASS while cover is moving."""
        _LOGGER.debug("start_auto_updater")
        if self._unsubscribe_auto_updater is None:
            _LOGGER.debug("init _unsubscribe_auto_updater")
            interval = timedelta(seconds=0.1)
            self._unsubscribe_auto_updater = async_track_time_interval(
                self.hass, self.auto_updater_hook, interval
            )

    @callback
    def auto_updater_hook(self, now: Any) -> None:
        """Call for the autoupdater."""
        _LOGGER.debug("auto_updater_hook")
        self.async_write_ha_state()
        if self.position_reached():
            _LOGGER.debug("auto_updater_hook :: position_reached")
            self.stop_auto_updater()
            self.hass.async_create_task(self.auto_stop_if_necessary())

    def stop_auto_updater(self) -> None:
        """Stop the autoupdater."""
        _LOGGER.debug("stop_auto_updater")
        if self._unsubscribe_auto_updater is not None:
            self._unsubscribe_auto_updater()
            self._unsubscribe_auto_updater = None

    def position_reached(self) -> bool:
        """Return if cover has reached its final position."""
        return self.position_calc.has_reached_target() and (
            not self._has_tilt_support() or self.tilt_calc.has_reached_target()
        )

    def _has_tilt_support(self) -> bool:
        """Return if cover has tilt support."""
        return self._tilt_time_down is not None and self._tilt_time_up is not None

    def _update_tilt_before_travel(self, command: str) -> None:
        """Update tilt before travel."""
        if self._has_tilt_support():
            _LOGGER.debug("_update_tilt_before_travel :: command %s", command)
            if command == SERVICE_OPEN_COVER:
                self.tilt_calc.set_position(0)
            elif command == SERVICE_CLOSE_COVER:
                self.tilt_calc.set_position(100)

    async def auto_stop_if_necessary(self) -> None:
        """Do auto stop if necessary."""
        if self.position_reached():
            _LOGGER.debug("auto_stop_if_necessary :: calling stop command")
            self.position_calc.stop()
            if self._has_tilt_support():
                self.tilt_calc.stop()
            await self._async_handle_command(SERVICE_STOP_COVER)

    async def set_known_position(self, **kwargs: Any) -> None:
        """Set a known position for the cover."""
        position = kwargs[ATTR_POSITION]
        self._handle_stop()
        await self._async_handle_command(SERVICE_STOP_COVER)
        self.position_calc.set_position(position)
        self.async_write_ha_state()

    async def set_known_tilt_position(self, **kwargs: Any) -> None:
        """Set a known tilt position for the cover."""
        if not self._has_tilt_support():
            return
        position = kwargs[ATTR_POSITION]
        self._handle_stop()
        await self._async_handle_command(SERVICE_STOP_COVER)
        self.tilt_calc.set_position(position)
        self.async_write_ha_state()

    def _cancel_button_timer(self, entity_id: str | None) -> None:
        """Cancel any pending momentary button release timer for an entity."""
        if entity_id and entity_id in self._button_timers:
            self._button_timers.pop(entity_id)()

    def _schedule_button_release(self, entity_id: str | None) -> None:
        """Schedule turning off a momentary button entity after 1 second."""
        if not entity_id:
            return
        self._cancel_button_timer(entity_id)

        @callback
        def _release_callback(_now: Any) -> None:
            self._button_timers.pop(entity_id, None)
            self.hass.async_create_task(
                self._async_call_entity_service(entity_id, "turn_off")
            )

        self._button_timers[entity_id] = async_call_later(
            self.hass, 1.0, _release_callback
        )

    async def _async_handle_command(self, command: str, *args: Any) -> None:
        """Handle cover commands."""
        cmd = command
        if command == SERVICE_CLOSE_COVER:
            cmd = "DOWN"
            if self._cover_entity_id is not None:
                await self.hass.services.async_call(
                    "cover",
                    "close_cover",
                    {"entity_id": self._cover_entity_id},
                    False,
                )
            else:
                self._cancel_button_timer(self._open_switch_entity_id)
                self._cancel_button_timer(self._stop_switch_entity_id)
                await self._async_call_entity_service(
                    self._open_switch_entity_id, "turn_off"
                )
                await self._async_call_entity_service(
                    self._close_switch_entity_id, "turn_on"
                )
                if self._stop_switch_entity_id is not None:
                    await self._async_call_entity_service(
                        self._stop_switch_entity_id, "turn_off"
                    )
                if self._is_button:
                    self._schedule_button_release(self._close_switch_entity_id)

        elif command == SERVICE_OPEN_COVER:
            cmd = "UP"
            if self._cover_entity_id is not None:
                await self.hass.services.async_call(
                    "cover",
                    "open_cover",
                    {"entity_id": self._cover_entity_id},
                    False,
                )
            else:
                self._cancel_button_timer(self._close_switch_entity_id)
                self._cancel_button_timer(self._stop_switch_entity_id)
                await self._async_call_entity_service(
                    self._close_switch_entity_id, "turn_off"
                )
                await self._async_call_entity_service(
                    self._open_switch_entity_id, "turn_on"
                )
                if self._stop_switch_entity_id is not None:
                    await self._async_call_entity_service(
                        self._stop_switch_entity_id, "turn_off"
                    )
                if self._is_button:
                    self._schedule_button_release(self._open_switch_entity_id)

        elif command == SERVICE_STOP_COVER:
            cmd = "STOP"
            if self._cover_entity_id is not None:
                await self.hass.services.async_call(
                    "cover",
                    "stop_cover",
                    {"entity_id": self._cover_entity_id},
                    False,
                )
            else:
                self._cancel_button_timer(self._close_switch_entity_id)
                self._cancel_button_timer(self._open_switch_entity_id)
                await self._async_call_entity_service(
                    self._close_switch_entity_id, "turn_off"
                )
                await self._async_call_entity_service(
                    self._open_switch_entity_id, "turn_off"
                )
                if self._stop_switch_entity_id is not None:
                    await self._async_call_entity_service(
                        self._stop_switch_entity_id, "turn_on"
                    )
                    if self._is_button:
                        self._schedule_button_release(self._stop_switch_entity_id)

        _LOGGER.debug("_async_handle_command :: %s", cmd)
        self.async_write_ha_state()

    async def _async_call_entity_service(
        self, entity_id: str | None, action: str
    ) -> None:
        """Call appropriate service based on entity type."""
        if not entity_id:
            return

        domain = entity_id.split(".", maxsplit=1)[0]

        if domain == "script":
            if action == "turn_on":
                await self.hass.services.async_call(
                    "script", "turn_on", {"entity_id": entity_id}, False
                )
        elif domain == "automation":
            if action == "turn_on":
                await self.hass.services.async_call(
                    "automation", "trigger", {"entity_id": entity_id}, False
                )
        elif domain == "button":
            if action == "turn_on":
                await self.hass.services.async_call(
                    "button", "press", {"entity_id": entity_id}, False
                )
        else:
            await self.hass.services.async_call(
                "homeassistant", action, {"entity_id": entity_id}, False
            )
