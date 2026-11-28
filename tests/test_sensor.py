"""Regression checks for sensor behavior using a minimal Home Assistant harness.

Run with: python3 -m unittest discover -s tests
"""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


class Entity:
    """Capture entity lifecycle hooks and writes without installing HA."""

    _attr_native_value = None

    async def async_added_to_hass(self):
        self.removers = []
        self.writes = 0

    async def async_get_last_state(self):
        return SimpleNamespace(state="closed")

    def async_on_remove(self, remove):
        self.removers.append(remove)

    def async_write_ha_state(self):
        self.writes += 1


def load_sensor():
    """Load production code with only its imported HA interfaces replaced."""
    modules = {}

    def module(name, **attributes):
        modules[name] = ModuleType(name)
        modules[name].__dict__.update(attributes)

    module("homeassistant.components.sensor", SensorDeviceClass=SimpleNamespace(ENUM="enum"), SensorEntity=Entity)
    module("homeassistant.config_entries", ConfigEntry=object)
    module("homeassistant.const", STATE_OFF="off", STATE_ON="on")
    module("homeassistant.core", CALLBACK_TYPE=object, Event=object, HomeAssistant=object, callback=lambda fn: fn)
    module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)

    def later(hass, delay, action):
        handle = SimpleNamespace(action=action, cancelled=False, delay=delay)
        hass.timers.append(handle)
        return lambda: setattr(handle, "cancelled", True)

    def track(hass, entity_ids, action):
        hass.source_changed = action
        return lambda: setattr(hass, "source_changed", None)

    def started(hass, action):
        if hass.started:
            action(hass)
        else:
            hass.on_started = action
        return lambda: setattr(hass, "on_started", None)

    module("homeassistant.helpers.event", EventStateChangedData=object, async_call_later=later, async_track_state_change_event=track)
    module("homeassistant.helpers.restore_state", RestoreEntity=type("RestoreEntity", (), {}))
    module("homeassistant.helpers.start", async_at_started=started)
    path = Path(__file__).parents[1] / "custom_components/window_state/sensor.py"
    spec = importlib.util.spec_from_file_location("window_state_sensor_test", path)
    sensor = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(sensor)
    return sensor


sensor = load_sensor()


class SensorTests(unittest.TestCase):
    def setUp(self):
        self.states = {}
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            timers=[], started=True, on_started=None,
        )
        self.entity = sensor.WindowStateSensor(
            SimpleNamespace(entry_id="window"),
            {"name": "Window", "top_sensor": "top", "bottom_sensor": "bottom"},
        )
        self.entity.hass = self.hass

    def sources(self, top, bottom):
        self.states.clear()
        for key, value in (("top", top), ("bottom", bottom)):
            if value is not None:
                self.states[key] = SimpleNamespace(state=value)

    def add(self):
        asyncio.run(self.entity.async_added_to_hass())

    def test_contact_mapping(self):
        for top, bottom, expected in (
            ("off", "off", "closed"), ("on", "off", "tilted"),
            ("on", "on", "open"), ("off", "on", "unknown"),
        ):
            with self.subTest(top=top, bottom=bottom):
                self.sources(top, bottom)
                self.add()
                self.assertTrue(self.entity._attr_available)
                self.assertEqual(self.entity._attr_native_value, expected)

    def test_custom_icons_follow_each_window_state(self):
        config = {"name": "Window", "top_sensor": "top", "bottom_sensor": "bottom"}
        icons = {
            "closed": "mdi:window-closed", "tilted": "mdi:angle-acute",
            "open": "mdi:window-open", "unknown": "mdi:help",
        }
        config.update({f"icon_{state}": icon for state, icon in icons.items()})
        self.entity = sensor.WindowStateSensor(SimpleNamespace(entry_id="window"), config)
        self.entity.hass = self.hass
        for top, bottom, state in (
            ("off", "off", "closed"), ("on", "off", "tilted"),
            ("on", "on", "open"), ("off", "on", "unknown"),
        ):
            with self.subTest(state=state):
                self.sources(top, bottom)
                self.add()
                self.assertEqual(self.entity.icon, icons[state])

    def test_partial_and_cleared_icons_fall_back_to_translations(self):
        config = {
            "name": "Window", "top_sensor": "top", "bottom_sensor": "bottom",
            "icon_tilted": "mdi:angle-acute", "icon_closed": "",
        }
        entity = sensor.WindowStateSensor(SimpleNamespace(entry_id="window"), config)
        for state, expected in (
            ("tilted", "mdi:angle-acute"), ("closed", None),
            ("open", None), ("unknown", None), (None, None),
        ):
            with self.subTest(state=state):
                entity._attr_native_value = state
                self.assertEqual(entity.icon, expected)

    def test_default_icons_remain_unchanged(self):
        import json

        path = Path(__file__).parents[1] / "custom_components/window_state/icons.json"
        icons = json.loads(path.read_text())["entity"]["sensor"]["window_state"]
        self.assertEqual(icons["default"], "mdi:border-top-variant")
        self.assertEqual(icons["state"], {
            "closed": "mdi:border-all-variant", "tilted": "mdi:border-bottom-variant",
            "open": "mdi:border-left-variant", "unknown": "mdi:border-top-variant",
        })

    def test_invalid_sources_and_recovery(self):
        for invalid in (None, "unknown", "unavailable", "unexpected"):
            for side in (0, 1):
                with self.subTest(invalid=invalid, side=side):
                    self.sources("off", "off")
                    self.add()
                    self.entity._handle_source_change(None)
                    pending = self.hass.timers[-1]
                    values = ["off", "off"]
                    values[side] = invalid
                    self.sources(*values)
                    self.hass.source_changed(None)
                    self.assertTrue(pending.cancelled)
                    self.assertFalse(self.entity._attr_available)
                    self.sources("on", "on")
                    self.hass.source_changed(None)
                    self.assertFalse(self.entity._attr_available)
                    self.hass.timers[-1].action(None)
                    self.assertTrue(self.entity._attr_available)
                    self.assertEqual(self.entity._attr_native_value, "open")

    def test_restore_expires_at_startup_and_sources_can_recover(self):
        self.hass.started = False
        self.add()
        self.assertEqual(self.entity._attr_native_value, "closed")
        self.assertTrue(self.entity._attr_available)
        self.hass.on_started(self.hass)
        self.assertFalse(self.entity._attr_available)
        self.sources("on", "off")
        self.hass.source_changed(None)
        self.hass.timers[-1].action(None)
        self.assertTrue(self.entity._attr_available)
        self.assertEqual(self.entity._attr_native_value, "tilted")

    def test_sources_load_before_startup_finishes(self):
        self.hass.started = False
        self.add()
        self.sources("on", "on")
        self.hass.source_changed(None)
        pending = self.hass.timers[-1]
        self.hass.on_started(self.hass)
        self.assertTrue(pending.cancelled)
        self.assertTrue(self.entity._attr_available)
        self.assertEqual(self.entity._attr_native_value, "open")

    def test_debounce_resets_and_is_cancelled_on_removal(self):
        self.sources("off", "off")
        self.add()
        self.sources("on", "off")
        self.hass.source_changed(None)
        first = self.hass.timers[-1]
        self.assertEqual(first.delay, 0.25)
        self.assertEqual(self.entity._attr_native_value, "closed")
        self.sources("on", "on")
        self.hass.source_changed(None)
        self.assertTrue(first.cancelled)
        self.hass.timers[-1].action(None)
        self.assertEqual(self.entity._attr_native_value, "open")
        self.hass.source_changed(None)
        pending = self.hass.timers[-1]
        for remove in self.entity.removers:
            remove()
        self.assertTrue(pending.cancelled)
        self.assertIsNone(self.hass.source_changed)
