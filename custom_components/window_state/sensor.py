"""Sensor platform for Window State."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.start import async_at_started

DOMAIN = "window_state"

CONF_NAME = "name"
CONF_TOP_SENSOR = "top_sensor"
CONF_BOTTOM_SENSOR = "bottom_sensor"
CONF_DEBOUNCE = "debounce_ms"

DEFAULT_DEBOUNCE_MS = 250

STATE_CLOSED = "closed"
STATE_TILTED = "tilted"
STATE_OPEN = "open"
STATE_WINDOW_UNKNOWN = "unknown"

WINDOW_STATES = [STATE_CLOSED, STATE_TILTED, STATE_OPEN, STATE_WINDOW_UNKNOWN]

_ICONS = {
    STATE_CLOSED: "mdi:border-all-variant",
    STATE_TILTED: "mdi:border-bottom-variant",
    STATE_OPEN: "mdi:border-left-variant",
    STATE_WINDOW_UNKNOWN: "mdi:border-top-variant",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Window State sensor from a config entry."""
    config = {**entry.data, **entry.options}
    async_add_entities([WindowStateSensor(entry, config)])


class WindowStateSensor(SensorEntity, RestoreEntity):
    """A sensor deriving tilt-and-turn window state from two contact sensors."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = WINDOW_STATES
    _attr_translation_key = "window_state"

    def __init__(self, entry: ConfigEntry, config: dict[str, str]) -> None:
        """Initialize the sensor."""
        self._top_entity_id = config[CONF_TOP_SENSOR]
        self._bottom_entity_id = config[CONF_BOTTOM_SENSOR]
        self._debounce = config.get(CONF_DEBOUNCE, DEFAULT_DEBOUNCE_MS) / 1000
        self._cancel_debounce: CALLBACK_TYPE | None = None
        self._startup_complete = False
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=config[CONF_NAME],
            manufacturer="Window State",
            model="Tilt-and-turn window",
        )

    async def async_added_to_hass(self) -> None:
        """Restore previous state and start listening for source changes."""
        await super().async_added_to_hass()

        if (last_state := await self.async_get_last_state()) is not None:
            if last_state.state in WINDOW_STATES:
                self._attr_native_value = last_state.state

        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._top_entity_id, self._bottom_entity_id],
                self._handle_source_change,
            )
        )
        self.async_on_remove(self._cancel_pending_recalculate)
        # Evaluate once now so we reflect current reality on startup.
        self._recalculate()
        self.async_on_remove(async_at_started(self.hass, self._handle_started))

    @callback
    def _handle_started(self, _hass: HomeAssistant) -> None:
        """Stop retaining restored values once source integrations have loaded."""
        self._startup_complete = True
        self._cancel_pending_recalculate()
        self._recalculate()

    @callback
    def _handle_source_change(self, event: Event[EventStateChangedData]) -> None:
        """React to a state change of either source sensor.

        Opening or closing the window moves both contacts within a moment of
        each other, in no fixed order. Waiting until neither source has changed
        for the debounce period means only the final state is written, not a
        brief "tilted" or "unknown" in between.
        """
        self._cancel_pending_recalculate()
        if self._derive_state() is None:
            self._recalculate()
            return
        self._cancel_debounce = async_call_later(
            self.hass, self._debounce, self._debounced_recalculate
        )

    @callback
    def _debounced_recalculate(self, _now: datetime) -> None:
        """Recalculate once the sources have stopped changing."""
        self._cancel_debounce = None
        self._recalculate()

    @callback
    def _cancel_pending_recalculate(self) -> None:
        """Cancel a scheduled recalculation, if there is one."""
        if self._cancel_debounce is not None:
            self._cancel_debounce()
            self._cancel_debounce = None

    @callback
    def _recalculate(self) -> None:
        """Update the window value and whether its sources can be read."""
        new_state = self._derive_state()
        # Preserve restoration while source integrations are still loading.
        self._attr_available = new_state is not None or not self._startup_complete
        if new_state is not None:
            self._attr_native_value = new_state
        self.async_write_ha_state()

    @callback
    def _derive_state(self) -> str | None:
        """Map the two contact sensors to a window state.

        top=off, bottom=off -> closed
        top=on,  bottom=off -> tilted
        top=on,  bottom=on  -> open
        top=off, bottom=on  -> unknown (physically inconsistent)

        Returns None when either source is missing or unavailable.
        """
        top = self.hass.states.get(self._top_entity_id)
        bottom = self.hass.states.get(self._bottom_entity_id)
        if top is None or bottom is None:
            return None
        if top.state not in (STATE_ON, STATE_OFF):
            return None
        if bottom.state not in (STATE_ON, STATE_OFF):
            return None

        top_on = top.state == STATE_ON
        bottom_on = bottom.state == STATE_ON

        if not top_on and not bottom_on:
            return STATE_CLOSED
        if top_on and not bottom_on:
            return STATE_TILTED
        if top_on and bottom_on:
            return STATE_OPEN
        return STATE_WINDOW_UNKNOWN

    @property
    def icon(self) -> str:
        """Return an icon that reflects the current window state."""
        return _ICONS.get(self._attr_native_value, "mdi:border-top-variant")

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Expose the source sensors so they are visible from the entity."""
        return {
            CONF_TOP_SENSOR: self._top_entity_id,
            CONF_BOTTOM_SENSOR: self._bottom_entity_id,
        }
