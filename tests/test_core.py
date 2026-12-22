"""HA Core smoke and state propagation tests. The radio is simulated."""

import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from tempfile import TemporaryDirectory
from homeassistant.core import HomeAssistant
from custom_components.plejd.plejd_site import PlejdSite, PlejdManager
from custom_components.plejd.light import PlejdLight
from custom_components.plejd.pyplejd.interface.plejd_device import PlejdDevice


class CoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_modules(self):
        for f in Path("custom_components/plejd").glob("*.py"):
            importlib.import_module("custom_components.plejd." + f.stem)
        self.assertIn(".plejd.pyplejd", PlejdManager.__module__)

    async def test_lamp_state(self):
        with TemporaryDirectory() as path:
            hass = HomeAssistant(path)
            manager = PlejdManager("", "", "")
            dev = SimpleNamespace(
                dimmable=True,
                colortemp=None,
                outputType="LIGHT",
                _state={"state": True, "dim": 103},
                _listeners=set(),
                identifier=("demo", "1"),
                hidden=False,
                turn_on=AsyncMock(),
            )
            dev.set_available = lambda state: PlejdDevice.set_available(dev, state)
            dev.subscribe = lambda listener: dev._listeners.add(listener)
            manager.devices = [dev]
            lamp = PlejdLight(dev)
            lamp.hass = hass
            lamp.platform = Mock(platform_name="plejd", domain="light")
            lamp.entity_id = "light.test"
            await lamp.add_to_platform_finish()
            for active, expected in [
                (True, "on"),
                (False, "unavailable"),
                (True, "on"),
            ]:
                manager.connect_callback(active)
                self.assertEqual(hass.states.get(lamp.entity_id).state, expected)
            await lamp.async_turn_on(brightness=135)
            dev.turn_on.assert_awaited_once_with(135, None)

    async def test_site_deduplicates(self):
        site = object.__new__(PlejdSite)
        site.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        site.stopping = False
        site.started = True
        site._probe_task = None
        site.manager = SimpleNamespace(ping=AsyncMock(return_value=True))
        site.connection_monitor(False)
        site.connection_monitor(False)
        await site._ping()
        await site._probe_task
        site.manager.ping.assert_awaited_once()
        site.stopping = True
        site.connection_monitor(False)
        self.assertTrue(site._probe_task.done())

    async def test_errors_visible_to_ha(self):
        from homeassistant.exceptions import HomeAssistantError
        from bleak import BleakError

        dev = SimpleNamespace(
            colortemp=None,
            dimmable=True,
            turn_on=AsyncMock(side_effect=BleakError("offline")),
            turn_off=AsyncMock(side_effect=TimeoutError()),
        )
        light = PlejdLight(dev)
        with self.assertRaises(HomeAssistantError):
            await light.async_turn_on(brightness=35)
        with self.assertRaises(HomeAssistantError):
            await light.async_turn_off()

    async def test_health_export(self):
        from custom_components.plejd.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        site = SimpleNamespace(manager=PlejdManager("", "", ""))
        raw = {"site": {"cryptoKey": "test"}}
        site.manager.get_raw_sitedata = AsyncMock(return_value=raw)
        entry = SimpleNamespace(entry_id="demo")
        hass = SimpleNamespace(data={"plejd": {"demo": site}})
        result = await async_get_config_entry_diagnostics(hass, entry)
        self.assertFalse(result["ble_health"]["connected"])
        self.assertEqual(raw["site"]["cryptoKey"], "test")
        self.assertNotEqual(result["site"]["cryptoKey"], "test")
