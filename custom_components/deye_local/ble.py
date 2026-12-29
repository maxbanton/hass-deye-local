"""BLE session with the WiBLE data logger.

The logger replies to every command on one notify characteristic, so commands
are serialised with a lock, and notifications that arrive while no command is
waiting are dropped rather than mistaken for the next reply.

Some setups deliver a reply twice, the second copy during the next command. A
read reply carries its length but not its address, so two reads of the same
length in a row are kept apart by a short read of another length.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTService
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from . import protocol
from .const import (
    COMMAND_CHAR,
    FEE7_NOTIFY_CHAR,
    FEE7_SERVICE_UUID,
    MAX_BLOCK,
    NOTIFY_CHAR,
    REPLY_TIMEOUT,
)
from .modbus import ILLEGAL_DATA_ADDRESS, ExceptionReply, ProtocolError
from .transport import RegisterUnavailable, Transport, TransportError

_LOGGER = logging.getLogger(__name__)

SUBSCRIBE_TIMEOUT = 10.0
DEVICE_TYPE = 0x0000  # present on every inverter
BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"


class BluetoothTransport(Transport):
    max_block = MAX_BLOCK

    def __init__(self, device: BLEDevice) -> None:
        self._device = device
        self._client: BleakClientWithServiceCache | None = None
        self._command_char: BleakGATTCharacteristic | None = None
        self._lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._last_read: tuple[int, int] | None = None
        self._last_rejected = False
        self._connect_lock = asyncio.Lock()
        self._buffer = ""
        self._received = asyncio.Event()
        self._waiting = False
        self._closed = False
        self.logger_type: str | None = None
        self.layout: str | None = None

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def set_device(self, device: BLEDevice) -> None:
        """Use a fresher BLEDevice (for example one routed through another proxy)."""
        self._device = device

    async def async_connect(self) -> None:
        async with self._connect_lock:
            if self._closed:
                raise TransportError("transport closed")
            if not self.connected:
                await self._async_open()

    async def _async_open(self) -> None:
        try:
            self._client = await establish_connection(
                BleakClientWithServiceCache,
                self._device,
                self._device.name or self._device.address,
                disconnected_callback=self._on_disconnect,
                ble_device_callback=lambda: self._device,
                max_attempts=3,
            )
            if self._closed:
                raise TransportError("transport closed while connecting")
            try:
                self._command_char, notify = self._resolve_characteristics(self._client)
            except TransportError:
                # Bleak may have reused a service list from an earlier
                # connection; drop it so the next attempt discovers again.
                await self._async_clear_cache()
                raise
            async with asyncio.timeout(SUBSCRIBE_TIMEOUT):
                await self._client.start_notify(notify, self._on_notify)
            reply = await self._command(protocol.HANDSHAKE, protocol.handshake_complete)
            self.logger_type = protocol.parse_handshake(reply)
        except TransportError:
            await self.async_disconnect()
            raise
        except BaseException as err:
            # Includes cancellation: never leave a half-open session holding the
            # logger's only connection slot.
            await self.async_disconnect()
            if isinstance(err, Exception):
                raise TransportError(f"could not open a session: {err}") from err
            raise

    async def async_read(self, start: int, count: int) -> list[int]:
        async with self._read_lock:
            if self._fits_last_reply(start, count):
                # Its own reply comes in after any copy of the last one.
                await self._async_read(DEVICE_TYPE, 2 if count == 1 else 1, rejection=False)
            return await self._async_read(start, count)

    def _fits_last_reply(self, start: int, count: int) -> bool:
        """Whether a copy of the last reply would pass for the reply to this read."""
        if self._last_read is None:
            return False
        last_start, last_count = self._last_read
        return self._last_rejected or (last_count == count and last_start != start)

    async def _async_read(self, start: int, count: int, rejection: bool = True) -> list[int]:
        if not self.connected:
            raise TransportError("not connected")
        self._last_read = (start, count)
        self._last_rejected = False
        reply = await self._command(
            protocol.read_command(start, count),
            lambda buffer: protocol.read_complete(buffer, count, rejection),
        )
        try:
            return protocol.parse_read(reply, count, rejection)
        except ExceptionReply as err:
            self._last_rejected = True
            if err.code == ILLEGAL_DATA_ADDRESS:
                raise RegisterUnavailable(f"read {start:#06x}+{count}: {err}") from err
            raise TransportError(f"read {start:#06x}+{count}: {err}") from err
        except ProtocolError as err:
            raise TransportError(f"read {start:#06x}+{count}: {err}") from err

    async def async_write(self, start: int, values: list[int]) -> None:
        if not self.connected:
            raise TransportError("not connected")
        reply = await self._command(
            protocol.write_command(start, values),
            lambda buffer: protocol.write_complete(buffer, start, len(values)),
        )
        try:
            protocol.parse_write(reply, start, len(values))
        except ProtocolError as err:
            raise TransportError(f"write {start:#06x}+{len(values)}: {err}") from err

    async def async_disconnect(self) -> None:
        client, self._client = self._client, None
        self._command_char = None

        if client is None:
            return
        try:
            async with asyncio.timeout(10):
                await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Disconnect from %s failed: %s", self._device.address, err)

    async def async_close(self) -> None:
        self._closed = True
        await self.async_disconnect()

    def describe(self) -> dict[str, Any]:
        return {"connection": "bluetooth", "handshake": self.logger_type, "layout": self.layout}

    async def _command(self, text: str, complete: Callable[[str], bool]) -> str:
        async with self._lock:
            client = self._client
            command_char = self._command_char

            if client is None or command_char is None:
                raise TransportError("not connected")
            self._buffer = ""
            self._received.clear()
            self._waiting = True
            try:
                async with asyncio.timeout(REPLY_TIMEOUT):
                    # Some loggers (M5406) offer only write without response,
                    # and BlueZ refuses a write with response there. The line
                    # goes out as one write: split, its reads answer "no data".
                    await client.write_gatt_char(
                        command_char,
                        (text + "\n").encode(),
                        response="write" in command_char.properties,
                    )
                    while not complete(self._buffer):
                        await self._received.wait()
                        self._received.clear()
                        if not client.is_connected:
                            raise TransportError("logger disconnected")
            except TransportError:
                raise
            except TimeoutError as err:
                raise TransportError(
                    f"no complete reply to {text.split(',')[0]} (got {self._buffer!r})"
                ) from err
            except Exception as err:  # noqa: BLE001
                raise TransportError(f"{type(err).__name__}: {err}") from err
            finally:
                self._waiting = False
            return self._buffer

    def _on_notify(self, _sender: object, data: bytearray) -> None:
        if not self._waiting:
            return
        self._buffer += data.decode("ascii", errors="replace")
        self._received.set()

    def _on_disconnect(self, _client: object) -> None:
        _LOGGER.debug("Logger %s disconnected", self._device.address)
        self._received.set()

    async def _async_clear_cache(self) -> None:
        assert self._client is not None
        try:
            await self._client.clear_cache()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Clearing the service cache of %s failed: %s", self._device.address, err)

    def _resolve_characteristics(
        self, client: BleakClientWithServiceCache
    ) -> tuple[BleakGATTCharacteristic, BleakGATTCharacteristic]:
        """Resolve the command and reply characteristics.

        Searched service by service: a UUID lookup across all services fails
        when two services carry the same characteristic.
        """
        services = list(client.services)

        # FEC7 and FED8 are used in whichever service holds them both.
        for service in services:
            command = service.get_characteristic(COMMAND_CHAR)
            notify = service.get_characteristic(NOTIFY_CHAR)
            if command is not None and notify is not None:
                self.layout = "0922"
                _LOGGER.debug("Using the 0922 GATT layout")
                return command, notify

        for service in services:
            if service.uuid != FEE7_SERVICE_UUID:
                continue
            command = service.get_characteristic(COMMAND_CHAR)
            notify = service.get_characteristic(FEE7_NOTIFY_CHAR)
            if command is not None and notify is not None:
                self.layout = "FEE7"
                _LOGGER.debug("Using the FEE7 GATT layout")
                return command, notify

        raise TransportError(f"unsupported GATT layout: {_describe(services) or 'no services'}")


class BluetoothRoute:
    """How Home Assistant last heard the logger: through which adapter, how strongly."""

    def __init__(self, hass: HomeAssistant, transport: BluetoothTransport, address: str) -> None:
        self._hass = hass
        self._transport = transport
        self._address = address
        self.name: str | None = None
        self.rssi: int | None = None
        self.source: str | None = None

    @callback
    def refresh(self) -> None:
        info = bluetooth.async_last_service_info(self._hass, self._address, connectable=True)
        if info is not None:
            self.update(info)

    @callback
    def update(self, info: BluetoothServiceInfoBleak) -> None:
        self._transport.set_device(info.device)
        self.name = info.name
        self.rssi = info.rssi
        scanner = bluetooth.async_scanner_by_source(self._hass, info.source)
        self.source = scanner.name if scanner is not None else info.source

    @callback
    def async_follow(self) -> CALLBACK_TYPE:
        """Follow the logger's advertisements until the returned callback is called."""

        @callback
        def _seen(info: BluetoothServiceInfoBleak, _change: BluetoothChange) -> None:
            self.update(info)

        return bluetooth.async_register_callback(
            self._hass,
            _seen,
            BluetoothCallbackMatcher(address=self._address, connectable=True),
            BluetoothScanningMode.PASSIVE,
        )


def _short_uuid(uuid: str) -> str:
    if uuid.startswith("0000") and uuid.endswith(BASE_UUID_SUFFIX):
        return uuid[4:8]
    return uuid


def _describe(services: list[BleakGATTService]) -> str:
    """Services and their characteristics, e.g. 0922[fec7,fed8]."""
    return ", ".join(
        f"{_short_uuid(service.uuid)}"
        f"[{','.join(_short_uuid(char.uuid) for char in service.characteristics)}]"
        for service in services
    )
