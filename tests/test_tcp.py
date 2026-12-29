"""Modbus TCP tests against a small Modbus server on the loopback interface."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.deye_local.const import (
    CONF_DEVICE_TYPE,
    CONF_KEEP_CONNECTED,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    DOMAIN,
)
from custom_components.deye_local.diagnostics import async_get_config_entry_diagnostics
from custom_components.deye_local.tcp import TcpTransport
from custom_components.deye_local.transport import RegisterUnavailable, TransportError

from .common import ADDRESS
from .framework import MockConfigEntry
from .snapshot import BATTERIES, SETTINGS, SNAPSHOT

HOST = "127.0.0.1"
SERIAL = "2600000001"
SOC = "sensor.deye_single_phase_hybrid_battery_soc"
MAX_CHARGE = "number.deye_single_phase_hybrid_battery_max_charge_current"
TIMEOUT = "custom_components.deye_local.tcp.TCP_REPLY_TIMEOUT"


class ModbusServer:
    """Answers function codes 3 and 16; ``mangle`` can change the bytes sent back."""

    def __init__(self) -> None:
        self.registers = {**SNAPSHOT, **SETTINGS, **BATTERIES}
        self.requests: list[bytes] = []
        self.connections = 0
        self.unavailable: set[int] = set()
        self.unavailable_code = 2
        self.mangle = lambda transaction, reply: self.frame(transaction, reply)
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []

    @staticmethod
    def frame(transaction: int, reply: bytes) -> bytes:
        return struct.pack(">HHHB", transaction, 0, len(reply) + 1, 1) + reply

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        try:
            while True:
                transaction, protocol, length, unit = struct.unpack(
                    ">HHHB", await reader.readexactly(7)
                )
                assert (protocol, unit) == (0, 1)
                request = await reader.readexactly(length - 1)
                self.requests.append(request)
                answer = self.mangle(transaction, self.answer(request))
                if answer is None:
                    break
                writer.write(answer)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def answer(self, request: bytes) -> bytes:
        function, start, count = struct.unpack(">BHH", request[:5])
        if start in self.unavailable:
            return bytes([function | 0x80, self.unavailable_code])
        if function == 3:
            values = [self.registers.get(start + i, 0) for i in range(count)]
            return struct.pack(f">BB{count}H", 3, 2 * count, *values)
        assert function == 16
        assert request[5] == 2 * count
        for i, value in enumerate(struct.unpack(f">{count}H", request[6:])):
            self.registers[start + i] = value
        return request[:5]

    def drop_connections(self) -> None:
        for writer in self._writers:
            writer.close()


@pytest.fixture
async def server(socket_enabled) -> AsyncIterator[ModbusServer]:
    fake = ModbusServer()
    listener = await asyncio.start_server(fake.handle, HOST, 0)
    fake.port = listener.sockets[0].getsockname()[1]
    yield fake
    listener.close()
    fake.drop_connections()
    await asyncio.sleep(0)


@pytest.fixture
async def transport(server: ModbusServer) -> AsyncIterator[TcpTransport]:
    transport = TcpTransport(HOST, server.port)
    yield transport
    await transport.async_close()


async def test_read_and_write(server, transport) -> None:
    await transport.async_connect()
    assert await transport.async_read(0x00B8, 1) == [86]
    await transport.async_write(0x00D2, [41, 90])
    assert server.requests[-1] == bytes.fromhex("1000d20002040029005a")
    assert await transport.async_read(0x00D2, 2) == [41, 90]


async def test_connect_is_repeatable(server, transport) -> None:
    await transport.async_connect()
    await transport.async_connect()
    await transport.async_read(0, 1)
    assert server.connections == 1
    await transport.async_disconnect()
    assert not transport.connected
    await transport.async_connect()
    await transport.async_read(0, 1)
    assert server.connections == 2


async def test_reply_in_pieces_is_put_together(server, transport) -> None:
    async def dribble(reader, writer) -> None:
        request = await reader.readexactly(12)
        reply = server.frame(struct.unpack(">H", request[:2])[0], bytes.fromhex("03040001 0002"))
        for byte in reply:
            writer.write(bytes([byte]))
            await writer.drain()
            await asyncio.sleep(0)
        await reader.read()
        writer.close()

    listener = await asyncio.start_server(dribble, HOST, 0)
    slow = TcpTransport(HOST, listener.sockets[0].getsockname()[1])
    await slow.async_connect()
    assert await slow.async_read(0, 2) == [1, 2]
    await slow.async_close()
    listener.close()


@pytest.mark.parametrize("code", [1, 2])
async def test_missing_registers_are_told_apart_from_failures(server, transport, code) -> None:
    server.unavailable.add(0x2730)
    server.unavailable_code = code
    await transport.async_connect()
    with pytest.raises(RegisterUnavailable, match=f"exception {code}"):
        await transport.async_read(0x2730, 8)
    assert transport.connected
    assert await transport.async_read(0x00B8, 1) == [86]


@pytest.mark.parametrize("code", [1, 3, 4, 6, 11])
async def test_other_rejections_are_failures(server, transport, code) -> None:
    server.mangle = lambda transaction, reply: server.frame(
        transaction, bytes([reply[0] | 0x80, code])
    )
    await transport.async_connect()
    with pytest.raises(TransportError, match=f"exception {code}") as raised:
        await transport.async_read(0, 1)
    assert not isinstance(raised.value, RegisterUnavailable)
    with pytest.raises(TransportError, match=rf"write 0x00d2\+1.*exception {code}"):
        await transport.async_write(0x00D2, [40])


async def test_copy_of_an_earlier_reply_is_skipped(server, transport) -> None:
    earlier: list[bytes] = []

    def repeat(transaction: int, reply: bytes) -> bytes:
        frame = server.frame(transaction, reply)
        earlier.append(frame)
        return b"".join(earlier)

    server.mangle = repeat
    await transport.async_connect()
    assert await transport.async_read(0x00B8, 1) == [86]
    assert await transport.async_read(0x0000, 1) == [3]
    assert await transport.async_read(0x00B8, 1) == [86]


@pytest.mark.parametrize(
    "header",
    [
        struct.pack(">HHHB", 1, 7, 5, 1),
        struct.pack(">HHHB", 1, 0, 2, 1),
        struct.pack(">HHHB", 1, 0, 255, 1),
    ],
)
async def test_bytes_that_are_not_modbus_end_the_session(server, transport, header) -> None:
    server.mangle = lambda transaction, reply: header + reply
    await transport.async_connect()
    with pytest.raises(TransportError, match="not a Modbus TCP reply"):
        await transport.async_read(0, 1)
    assert not transport.connected


@pytest.mark.parametrize("reply", ["0302", "03040003", "040200 03", "1000d30001"])
async def test_reply_that_does_not_fit_the_request_is_refused(server, transport, reply) -> None:
    server.mangle = lambda transaction, _reply: server.frame(transaction, bytes.fromhex(reply))
    await transport.async_connect()
    with pytest.raises(TransportError, match="unexpected reply"):
        await transport.async_read(0, 1)
    with pytest.raises(TransportError, match="unexpected reply"):
        await transport.async_write(0x00D2, [40])


async def test_silent_logger_times_out_and_the_next_poll_reconnects(server, transport) -> None:
    server.mangle = lambda transaction, reply: b""
    await transport.async_connect()
    with patch(TIMEOUT, 0.05), pytest.raises(TransportError, match="no reply"):
        await transport.async_read(0, 1)
    assert not transport.connected
    with pytest.raises(TransportError, match="not connected"):
        await transport.async_read(0, 1)

    server.mangle = server.frame
    await transport.async_connect()
    assert await transport.async_read(0, 1) == [3]
    assert server.connections == 2


async def test_logger_closing_the_connection(server, transport) -> None:
    server.mangle = lambda transaction, reply: None
    await transport.async_connect()
    with pytest.raises(TransportError, match="closed the connection"):
        await transport.async_read(0, 1)
    assert not transport.connected


async def test_connection_closed_between_polls_is_noticed(server, transport) -> None:
    await transport.async_connect()
    await transport.async_read(0, 1)
    server.drop_connections()
    async with asyncio.timeout(1):
        while transport.connected:
            await asyncio.sleep(0)
    await transport.async_connect()
    assert await transport.async_read(0, 1) == [3]


async def test_cancelled_request_does_not_leave_its_reply_behind(server, transport) -> None:
    server.mangle = lambda transaction, reply: b""
    await transport.async_connect()
    task = asyncio.create_task(transport.async_read(0, 1))
    async with asyncio.timeout(1):
        while not server.requests:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not transport.connected


async def test_requests_do_not_overlap(server, transport) -> None:
    await transport.async_connect()
    results = await asyncio.gather(*(transport.async_read(0x00B8, 1) for _ in range(5)))
    assert results == [[86]] * 5


async def test_refused_connection_does_not_name_the_address(server) -> None:
    listener = await asyncio.start_server(server.handle, HOST, 0)
    port = listener.sockets[0].getsockname()[1]
    listener.close()
    await listener.wait_closed()
    with pytest.raises(TransportError, match="could not connect") as raised:
        await TcpTransport(HOST, port).async_connect()
    assert HOST not in str(raised.value)


async def test_invalid_host_name_is_a_connection_failure() -> None:
    with (
        patch(
            "custom_components.deye_local.tcp.asyncio.open_connection",
            side_effect=UnicodeError("label empty or too long"),
        ),
        pytest.raises(TransportError, match="could not connect"),
    ):
        await TcpTransport("logger..lan", 502).async_connect()


async def test_closed_transport_stays_closed(server, transport) -> None:
    await transport.async_connect()
    await transport.async_close()
    with pytest.raises(TransportError, match="transport closed"):
        await transport.async_connect()


async def test_closing_while_connecting_leaves_nothing_open(server, transport) -> None:
    connect = asyncio.open_connection
    started, go = asyncio.Event(), asyncio.Event()

    async def slow(host, port):
        started.set()
        await go.wait()
        return await connect(host, port)

    with patch("custom_components.deye_local.tcp.asyncio.open_connection", slow):
        task = asyncio.create_task(transport.async_connect())
        await started.wait()
        await transport.async_close()
        go.set()
        with pytest.raises(TransportError, match="closed while connecting"):
            await task
    assert not transport.connected


# With Home Assistant


@pytest.fixture
def integration(enable_custom_integrations, enable_bluetooth) -> None:
    return


async def _setup(hass: HomeAssistant, server: ModbusServer, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=data.get(CONF_ADDRESS, SERIAL),
        data={
            CONF_HOST: HOST,
            CONF_PORT: server.port,
            CONF_DEVICE_TYPE: 3,
            CONF_SERIAL: SERIAL,
            **data,
        },
        options={CONF_KEEP_CONNECTED: True},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_entry_over_tcp(hass: HomeAssistant, integration, server) -> None:
    entry = await _setup(hass, server)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(SOC).state == "86"
    assert len(entry.runtime_data.battery_slots) == 2
    assert not entry.runtime_data.transport.connected
    device = dr.async_get(hass).async_get(entry.runtime_data.inverter_device_id)
    assert device.connections == set()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_inverter_without_battery_modules(hass: HomeAssistant, integration, server) -> None:
    server.unavailable.update(range(0x2700, 0x2800))
    server.unavailable_code = 1
    entry = await _setup(hass, server)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(SOC).state == "86"
    assert entry.runtime_data.battery_slots == {}
    server.requests.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert not any(request[1] == 0x27 for request in server.requests)


async def test_setting_changed_over_tcp(hass: HomeAssistant, integration, server) -> None:
    await _setup(hass, server)
    server.requests.clear()
    await hass.services.async_call(
        "number", "set_value", {"entity_id": MAX_CHARGE, "value": 55}, blocking=True
    )
    assert server.registers[0x00D2] == 55
    assert [request[0] for request in server.requests] == [3, 16, 3]
    assert hass.states.get(MAX_CHARGE).state == "55"


async def test_entry_switched_from_bluetooth(hass: HomeAssistant, integration, server) -> None:
    registry = er.async_get(hass)
    unique_id = f"{SERIAL}_signal_strength"
    registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=None)
    entry = await _setup(hass, server, **{CONF_ADDRESS: ADDRESS})
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(SOC).state == "86"
    registry.async_update_entity(
        registry.async_get_entity_id("sensor", DOMAIN, unique_id),
        config_entry_id=entry.entry_id,
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None


async def test_tcp_polls_more_often_by_default(hass: HomeAssistant, integration, server) -> None:
    entry = await _setup(hass, server)
    assert entry.runtime_data.update_interval.total_seconds() == 10
    hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: 60})
    await hass.async_block_till_done()
    assert entry.runtime_data.update_interval.total_seconds() == 60


async def test_unreachable_logger_is_retried(hass: HomeAssistant, integration, server) -> None:
    server.mangle = lambda transaction, reply: None
    entry = await _setup(hass, server)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_diagnostics_hide_the_address(hass: HomeAssistant, integration, server) -> None:
    entry = await _setup(hass, server)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["logger"] == {"connection": "modbus_tcp", "port": server.port}
    assert diagnostics["register_dump"]["0000"][0] == 3
    assert HOST not in str(diagnostics)
