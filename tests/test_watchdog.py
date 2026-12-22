"""Simulate BLE events without a radio or cloud credentials."""

import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/plejd"))
from pyplejd import PlejdManager
from pyplejd.ble import BleakError, gatt
from pyplejd.interface.plejd_light import PlejdLight
from pyplejd.interface.plejd_hardware import PlejdHardware


class Watchdog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = PlejdManager("", "", "")
        self.mesh = self.manager.mesh
        self.mesh.set_key("00" * 16)
        self.node = PlejdHardware("001122334455", True)
        self.node.see(-50, SimpleNamespace(name="demo"))
        self.mesh.expect_device(self.node)
        self.states = []
        self.manager.devices = [SimpleNamespace(set_available=self.states.append)]
        self.open = AsyncMock(side_effect=lambda *a, **k: self.client())
        for mock in (
            patch("pyplejd.ble.establish_connection", self.open),
            patch.object(self.mesh, "_authenticate", AsyncMock(return_value=True)),
            patch("pyplejd.asyncio.sleep", AsyncMock()),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def client(self):
        c = SimpleNamespace(
            is_connected=True, start_notify=AsyncMock(), disconnect=AsyncMock()
        )

        def send(key, data, **kw):
            if key == gatt.PLEJD_PING:
                c.response = bytes([(data[0] + 1) % 256])

        c.write_gatt_char = AsyncMock(side_effect=send)
        c.read_gatt_char = AsyncMock(side_effect=lambda key: c.response)
        return c

    async def test_stalled_session(self):
        self.assertTrue(await self.manager.ping())
        old = self.mesh._client
        old.read_gatt_char.side_effect = TimeoutError
        self.assertTrue(await self.manager.ping())
        self.assertEqual(self.states, [True, False, True])
        self.assertEqual(self.mesh.stats["failed_probes"], 2)
        old.disconnect.assert_awaited_once()
        self.mesh._lost(old)
        self.assertTrue(self.mesh.connected)
        self.assertEqual(self.mesh.stats["disconnects"], 1)

    async def test_missing_callback(self):
        await self.manager.ping()
        self.mesh._client.is_connected = False
        self.assertFalse(self.mesh.connected)
        await self.manager.ping()
        self.assertEqual(self.states, [True, False, True])

    async def test_failed_reconnect(self):
        await self.manager.ping()
        self.node.blacklisted = True
        self.mesh._client.read_gatt_char.side_effect = lambda _: b""
        self.assertFalse(await self.manager.ping())
        self.assertEqual(self.states, [True, False])
        self.node.blacklisted = False
        self.assertTrue(await self.manager.ping())
        self.assertTrue(self.states[-1])

    async def test_transient(self):
        await self.manager.ping()
        c = self.mesh._client
        n = 0

        def read(_):
            nonlocal n
            n += 1
            return c.response if n > 1 else b""

        c.read_gatt_char.side_effect = read
        self.assertTrue(await self.manager.ping())
        self.assertEqual(self.states, [True])
        self.assertEqual(self.mesh.stats["failed_probes"], 1)

    async def test_write_error(self):
        await self.manager.ping()
        self.mesh._client.write_gatt_char.side_effect = BleakError("lost")
        with self.assertRaises(BleakError):
            await self.mesh.write("00")
        self.assertEqual(self.states, [True, False])
        self.assertEqual(self.mesh.stats["write_errors"], 1)
        with self.assertRaises(BleakError):
            await self.mesh.write("00")

    async def test_dimming(self):
        await self.manager.ping()
        c = self.mesh._client
        c.write_gatt_char.reset_mock()
        lamp = SimpleNamespace(
            address=1, _mesh=self.mesh, colortemp=None, _poll_colortemp=AsyncMock()
        )
        await asyncio.gather(*(PlejdLight.turn_on(lamp, i) for i in range(10, 251, 10)))
        self.assertEqual(c.write_gatt_char.await_count, 25)
        lamp._poll_colortemp.assert_not_awaited()
        lamp.colortemp = [2200, 4000]
        await PlejdLight.turn_on(lamp, 30)
        lamp._poll_colortemp.assert_awaited_once()

    async def test_parallel_health_checks(self):
        await asyncio.gather(self.manager.ping(), self.manager.ping())
        self.assertEqual(self.open.await_count, 1)
        self.assertEqual(self.states, [True])
        self.assertTrue(self.mesh.stats["last_pong_utc"])
        self.assertEqual(
            sum(
                call.args[0] == gatt.PLEJD_LIGHTLEVEL
                for call in self.mesh._client.write_gatt_char.await_args_list
            ),
            1,
        )

    async def test_last_rssi(self):
        new = Mock()
        self.node.see(-80, new)
        self.assertEqual(self.node.rssi, -80)
        self.assertIs(self.node.bleDevice, new)

    async def test_callback(self):
        await self.manager.ping()
        self.open.await_args.kwargs["disconnected_callback"](self.mesh._client)
        self.assertEqual(self.states, [True, False])
        self.assertFalse(self.node.is_gateway)
