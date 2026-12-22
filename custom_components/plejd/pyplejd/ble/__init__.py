import asyncio
import binascii
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Callable
import time

from bleak import BleakClient, BleakError
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection, BleakClientWithServiceCache

from .crypto import auth_response, encrypt_decrypt
from . import ble_characteristics as gatt
from . import payload_encode
from .lastdata import LastData, MiniPkg
from .lightlevel import parse_lightlevels, LightLevel
from .ble_characteristics import PLEJD_SERVICE
from .debug import rec_log

_LOGGER = logging.getLogger("pyplejd.ble")
_CONNECTION_LOG = logging.getLogger("pyplejd.ble.connection")

SLOW_MIN_CONN_INTERVAL = 24  # 24 * 1.25ms = 30ms
SLOW_MAX_CONN_INTERVAL = 40  # 40 * 1.25ms = 50ms
SLOW_CONN_LATENCY = 0  # No latency
SLOW_CONN_TIMEOUT = 800  # 800 * 10ms = 8s


class GentleBleakLient(BleakClientWithServiceCache):

    async def connect(self, *args, **kwargs):

        await super().connect(*args, **kwargs)

        loop = asyncio.get_running_loop()

        await self._reconfigure()

        # habluetooth overrides connection parameters on connection. Twice.
        # So schedule a couple of updates to increase our chances of getting
        # the last one. Thanks to @jongud for the idea
        loop.call_later(5, self._schedule_reconfigure)
        loop.call_later(10, self._schedule_reconfigure)
        loop.call_later(30, self._schedule_reconfigure)

    def _schedule_reconfigure(self):
        loop = asyncio.get_running_loop()
        loop.create_task(self._reconfigure())

    async def _reconfigure(self):
        if self.is_connected:
            try:
                await self.set_connection_params(
                    SLOW_MIN_CONN_INTERVAL,
                    SLOW_MAX_CONN_INTERVAL,
                    SLOW_CONN_LATENCY,
                    SLOW_CONN_TIMEOUT,
                )
            except (BleakError, OSError, NotImplementedError) as exc:
                _CONNECTION_LOG.debug("Optional BLE tuning unavailable: %s", exc)


class MeshDevice:
    BLEaddress: str
    connectable: bool
    last_seen: datetime = None
    rssi: int = None
    bleDevice: BLEDevice = None
    is_gateway: bool = False

    def see(self, rssi, bleDevice: BLEDevice) -> bool:
        # Returns true if first seen
        first_seen = self.rssi is None
        self.bleDevice = bleDevice
        self.last_seen = datetime.now(timezone.utc)
        self.rssi = rssi
        return first_seen

    def update():
        pass


def normalize_address(addr: str) -> str:
    return addr.replace(":", "").upper()


class PlejdMesh:
    def __init__(self, manager):
        self.manager = manager
        self._mesh_devices: dict[str, MeshDevice] = {}
        self._gateway_node: MeshDevice | None = None
        self._crypto_key: bytearray = None
        self._client: BleakClient = None

        self._ble_lock = asyncio.Lock()
        self._last_poll = None
        self.stats = dict(
            connections=0,
            disconnects=0,
            failed_probes=0,
            write_errors=0,
            last_pong_utc=None,
            last_rx_utc=None,
        )

    @property
    def connected(self):
        return self._client is not None and self._client.is_connected

    def expect_device(self, node: MeshDevice = None):
        self._mesh_devices[node.BLEaddress] = node

    def see_device(self, node: BLEDevice, rssi: int) -> bool:
        _CONNECTION_LOG.debug(f"Saw device {node} (rssi: {rssi})")
        addr = normalize_address(node.address)
        if hw := self._mesh_devices.get(addr):
            return hw.see(rssi, node)
        return False

    def set_key(self, key: str):
        self._crypto_key = key

    def _lost(self, client):
        # A late callback from a retired session must not drop its successor.
        if client is None or client is not self._client:
            return
        self._client = None
        node, self._gateway_node = self._gateway_node, None
        self._last_poll = None
        self.stats["disconnects"] += 1
        self.manager.connect_callback(False)
        if node:
            node.is_gateway = False
            node.update()
        _CONNECTION_LOG.debug("BLE session closed")

    async def _close(self, client):
        self._lost(client)
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 5)
            except (BleakError, TimeoutError, OSError) as exc:
                _CONNECTION_LOG.debug("Disconnect failed: %s", exc)

    async def disconnect(self):
        async with self._ble_lock:
            await self._close(self._client)

    async def connect(self):
        if self.connected:
            return True
        if self._client is not None:
            await self._close(self._client)
        _CONNECTION_LOG.debug("Trying to connect to BLE mesh")

        # Try to connect to nodes in order of decreasing RSSI
        filtered_nodes = filter(
            lambda n: n.connectable and n.rssi is not None,
            self._mesh_devices.values(),
        )
        sorted_nodes = sorted(filtered_nodes, key=lambda n: n.rssi, reverse=True)

        if not sorted_nodes:
            return False
        client = None
        for node in sorted_nodes:
            try:
                _CONNECTION_LOG.debug("Attempting to connect to %s", node)
                client = await establish_connection(
                    GentleBleakLient,
                    node.bleDevice,
                    node.bleDevice.name,
                    disconnected_callback=self._lost,
                    max_attempts=2,
                )

                try:
                    if not await self._authenticate(client):
                        await self._close(client)
                        continue
                    await self._subscribe(client)
                    if not client.is_connected:
                        raise BleakError("Disconnected during setup")
                except BaseException:
                    await self._close(client)
                    raise

                self._gateway_node = node
                self._client = client
                self.stats["connections"] += 1
                node.is_gateway = True
                node.update()
                self.manager.connect_callback(True)
                _CONNECTION_LOG.info(
                    "Plejd BLE connected (session %d)", self.stats["connections"]
                )
                return True

            except (BleakError, asyncio.TimeoutError) as e:
                _CONNECTION_LOG.warning("Failed to connect to %s: %s", node, str(e))

        else:
            _CONNECTION_LOG.warning(
                "Failed to connect to plejd mesh - %s", sorted_nodes
            )
            return False

    async def _subscribe(self, client):
        async def _lastdata_listener(_arg, lastdata: bytearray):
            if client is not self._client or not self.connected:
                return
            self.stats["last_rx_utc"] = datetime.now(timezone.utc).isoformat()

            data = encrypt_decrypt(
                self._crypto_key, self._gateway_node.BLEaddress, lastdata
            )

            ld = LastData(data)
            rec_log(f"lastdata {ld}")
            if (
                ld.command_type == LastData.CMDT_DONT_RESPOND
                or ld.command_type == LastData.CMDT_WRITE
                or ld.command_type & LastData.CMDT_ACK
            ):
                await self.manager.lastdata_callback(ld)

                if ld.command == LastData.CMD_EVENT_FIRED:
                    await self.poll_buttons()

            return True

        async def _lightlevel_listener(_, lightlevel: bytearray):
            if client is not self._client or not self.connected:
                return
            self.stats["last_rx_utc"] = datetime.now(timezone.utc).isoformat()

            rec_log(f"lightlevel {lightlevel}")
            await self.manager.lightlevel_callback(parse_lightlevels(lightlevel))

        await client.start_notify(gatt.PLEJD_LASTDATA, _lastdata_listener)
        await client.start_notify(gatt.PLEJD_LIGHTLEVEL, _lightlevel_listener)

    async def poll_buttons(self):
        await self.write(LastData(command=LastData.CMD_EVENT_PREPARE).hex)

    async def ping(self):
        """Probe frequently but keep full state requests at the upstream cadence."""
        async with self._ble_lock:
            try:
                async with asyncio.timeout(30):
                    if not await self.connect():
                        return False
                async with asyncio.timeout(6):
                    client = self._client
                    if not await self._ping(client) or client is not self._client:
                        return False
                    now = time.monotonic()
                    if self._last_poll is None or now - self._last_poll >= 180:
                        await client.write_gatt_char(
                            gatt.PLEJD_LIGHTLEVEL, b"\x01", response=True
                        )
                        await self._write_locked(
                            LastData(command=LastData.CMD_EVENT_PREPARE).hex
                        )
                        self._last_poll = now
                    return self.connected and client is self._client
            except (BleakError, TimeoutError, OSError) as exc:
                _CONNECTION_LOG.debug("BLE probe failed: %s", exc)
                return False

    async def poll_time(self, address: int):
        if not self.connected:
            return

        async with self._ble_lock:
            client, node = self._client, self._gateway_node
            if not self.connected:
                return
            async with asyncio.timeout(6):
                await self._write_locked(payload_encode.request_time(self, address))
                retval = await client.read_gatt_char(gatt.PLEJD_LASTDATA)
            if client is not self._client:
                return
            data = encrypt_decrypt(self._crypto_key, node.BLEaddress, retval)
        ts = int.from_bytes(data[5:9], "little")
        dt = datetime.fromtimestamp(ts)

        now = datetime.now() + timedelta(seconds=3600 * time.daylight)
        if abs(dt - now) > timedelta(seconds=60):
            _LOGGER.debug(f"Device {address} repported the wrong time {dt} ({now=})")
            return True
        return False

    async def broadcast_time(self):
        payloads = payload_encode.set_time(self)
        await self.write(payloads)

    async def write(self, *payloads: str):
        """Never replay an old dim step on a new BLE session."""
        client = self._client
        async with self._ble_lock:
            if client is None or client is not self._client:
                raise BleakError("Plejd connection unavailable or changed")
            try:
                async with asyncio.timeout(6):
                    await self._write_locked(*payloads)
            except (BleakError, TimeoutError, OSError) as exc:
                self.stats["write_errors"] += 1
                _CONNECTION_LOG.warning("BLE write failed, resetting session: %s", exc)
                await self._close(client)
                raise

    async def _write_locked(self, *payloads):
        if not self.connected:
            raise BleakError("Plejd disconnected")
        client, node = self._client, self._gateway_node
        for payload in payloads:
            packet = encrypt_decrypt(
                self._crypto_key,
                node.BLEaddress,
                binascii.a2b_hex(payload.replace(" ", "")),
            )
            await client.write_gatt_char(gatt.PLEJD_DATA, packet, response=True)
            if client is not self._client or not client.is_connected:
                raise BleakError("Disconnected during write")

    async def _ping(self, client):
        if client is None:
            return False
        try:
            ping = bytearray(os.urandom(1))
            _LOGGER.debug("Ping(%s)", int.from_bytes(ping, "little"))
            await client.write_gatt_char(gatt.PLEJD_PING, ping, response=True)
            pong = await client.read_gatt_char(gatt.PLEJD_PING)
            _LOGGER.debug("Pong(%s)", int.from_bytes(pong, "little"))
            if pong and (ping[0] + 1) & 0xFF == pong[0]:
                self.stats["last_pong_utc"] = datetime.now(timezone.utc).isoformat()
                return True
        except (BleakError, asyncio.TimeoutError) as e:
            _LOGGER.warning("Plejd mesh keepalive signal failed: %s", str(e))
        return False

    async def _authenticate(self, client: BleakClient):
        if client is None:
            return False
        try:
            _CONNECTION_LOG.debug("Authenticating with plejd mesh")
            await client.write_gatt_char(gatt.PLEJD_AUTH, b"\x00", response=True)
            _CONNECTION_LOG.debug("Requested auth")
            challenge = await client.read_gatt_char(gatt.PLEJD_AUTH)
            _CONNECTION_LOG.debug("Got challenge")
            response = auth_response(self._crypto_key, challenge)
            await client.write_gatt_char(gatt.PLEJD_AUTH, response, response=True)
            _CONNECTION_LOG.debug("Wrote response")
            if not await self._ping(client):
                _CONNECTION_LOG.debug("Authentication failed!")
                return False
            _CONNECTION_LOG.debug("Authentication successful")
            return True
        except (BleakError, asyncio.TimeoutError) as e:
            _CONNECTION_LOG.warning("Plejd mesh authentication failed: %s", str(e))
        return False
