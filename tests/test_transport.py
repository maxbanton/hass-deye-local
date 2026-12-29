"""BLE session tests against a scripted fake of the logger's GATT interface."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from custom_components.deye_local import protocol
from custom_components.deye_local.const import (
    COMMAND_CHAR,
    FEE7_NOTIFY_CHAR,
    FEE7_SERVICE_UUID,
    MAX_BLOCK,
    NOTIFY_CHAR,
    SERVICE_UUID,
)
from custom_components.deye_local.models import (
    MAX_BATTERIES,
    SINGLE_PHASE,
    THREE_PHASE,
    battery_serial_block,
)
from custom_components.deye_local.transport import (
    DeyeTransport,
    RegisterUnavailable,
    TransportError,
)

from .common import service_info

HANDSHAKE = "+ok=21511,21511"


def reply_for(start: int, count: int, values: list[int]) -> str:
    body = bytes([1, 3, 2 * count]) + b"".join(v.to_bytes(2, "big") for v in values)
    crc = protocol.crc16(body)
    return "+ok=" + (body + bytes([crc & 0xFF, crc >> 8])).hex().upper()


def fake_service(uuid: str, characteristics: dict[str, MagicMock]) -> MagicMock:
    service = MagicMock()
    service.uuid = uuid
    service.characteristics = list(characteristics.values())
    service.get_characteristic.side_effect = characteristics.get
    return service


class FakeLogger:
    """Answers commands like the logger: replies arrive as one or more notifications."""

    def __init__(
        self,
        chunk: int = 20,
        service_uuid: str = SERVICE_UUID,
        notify_char: str = NOTIFY_CHAR,
        *,
        has_command: bool = True,
        has_notify: bool = True,
        command_properties: tuple[str, ...] = ("write",),
    ) -> None:
        self.chunk = chunk
        self.is_connected = True
        self.written: list[tuple[str, bytes, bool]] = []
        self.registers: dict[int, int] = {0: 3, 1: 0x0101}
        self.silent = False
        # Deliver every reply twice, the second copy ahead of the next reply.
        self.repeats = False
        self._copy = ""
        self.unavailable_from: int | None = None
        self._notify = None

        self.service_uuid = service_uuid
        self.notify_char = notify_char

        self.command_characteristic = MagicMock()
        self.command_characteristic.uuid = COMMAND_CHAR
        self.command_characteristic.properties = list(command_properties)

        self.notify_characteristic = MagicMock()
        self.notify_characteristic.uuid = notify_char
        self.notify_characteristic.properties = [
            "indicate" if notify_char == FEE7_NOTIFY_CHAR else "notify"
        ]

        characteristics = {}
        if has_command:
            characteristics[COMMAND_CHAR] = self.command_characteristic
        if has_notify:
            characteristics[notify_char] = self.notify_characteristic

        self.services = [fake_service(service_uuid, characteristics)]
        self.cache_cleared = 0

    async def clear_cache(self) -> bool:
        self.cache_cleared += 1
        return True

    async def start_notify(self, char, callback) -> None:
        assert char is self.notify_characteristic
        self._notify = callback

    async def write_gatt_char(self, char, data: bytes, response: bool) -> None:
        assert char is self.command_characteristic
        self.written.append((char.uuid, data, response))
        if self.silent:
            return
        text = data.decode().strip()
        if text == protocol.HANDSHAKE:
            reply = HANDSHAKE
        else:
            frame = bytes.fromhex(text.split(",", 1)[1])
            start, count = frame[2] << 8 | frame[3], frame[5]
            if frame[1] == protocol.WRITE_MULTIPLE:
                data = frame[7:-2]
                for i in range(count):
                    self.registers[start + i] = data[2 * i] << 8 | data[2 * i + 1]
                body = frame[:6]
                crc = protocol.crc16(body)
                reply = "+ok=" + (body + bytes([crc & 0xFF, crc >> 8])).hex().upper()
            elif self.unavailable_from is not None and start >= self.unavailable_from:
                body = bytes([1, 0x83, 2])
                crc = protocol.crc16(body)
                reply = "+ok=" + (body + bytes([crc & 0xFF, crc >> 8])).hex().upper()
            else:
                values = [self.registers.get(start + i, 0) for i in range(count)]
                reply = reply_for(start, count, values)
        if self.repeats:
            reply, self._copy = self._copy + reply, reply
        loop = asyncio.get_running_loop()
        for i in range(0, len(reply), self.chunk):
            loop.call_soon(self._notify, None, bytearray(reply[i : i + self.chunk].encode()))

    async def disconnect(self) -> None:
        self.is_connected = False


@pytest.fixture(
    params=[
        (SERVICE_UUID, NOTIFY_CHAR),
        (FEE7_SERVICE_UUID, FEE7_NOTIFY_CHAR),
    ],
    ids=["0922", "fee7"],
)
def logger(request):
    service_uuid, notify_char = request.param

    fake = FakeLogger(
        service_uuid=service_uuid,
        notify_char=notify_char,
    )

    async def connect(*args, **kwargs):
        fake.is_connected = True
        return fake

    with patch(
        "custom_components.deye_local.transport.establish_connection",
        connect,
    ):
        yield fake


@pytest.fixture
def transport():
    return DeyeTransport(service_info().device)


async def test_handshake_without_line_ending(logger, transport) -> None:
    await transport.async_connect()
    assert transport.logger_type == "21511,21511"
    assert (
        transport.layout == {SERVICE_UUID: "0922", FEE7_SERVICE_UUID: "FEE7"}[logger.service_uuid]
    )
    char, data, response = logger.written[0]
    assert (char, data, response) == (COMMAND_CHAR, b"AT+DTYPE\n", True)


@pytest.mark.parametrize(
    ("properties", "response"),
    [
        (("write",), True),
        (("write", "write-without-response"), True),
        (("write-without-response",), False),
    ],
)
async def test_commands_use_the_write_mode_the_logger_offers(
    transport, properties, response
) -> None:
    fake = FakeLogger(
        service_uuid=FEE7_SERVICE_UUID,
        notify_char=FEE7_NOTIFY_CHAR,
        command_properties=properties,
    )

    async def connect(*args, **kwargs):
        return fake

    with patch("custom_components.deye_local.transport.establish_connection", connect):
        await transport.async_connect()
        assert await transport.async_read(0, 1) == [3]
        await transport.async_disconnect()

    assert [written[2] for written in fake.written] == [response, response]
    # Each command is a single write of the whole line, longer than one BLE packet.
    assert all(data.endswith(b"\n") for _, data, _ in fake.written)
    assert len(fake.written[1][1]) > 20


async def test_reply_split_over_notifications_is_reassembled(logger, transport) -> None:
    logger.chunk = 7
    logger.registers.update({0x00B8: 86, 0x00B9: 0xFFD4})
    await transport.async_connect()
    assert await transport.async_read(0x00B8, 2) == [86, 0xFFD4]


async def test_only_handshake_and_register_reads_are_sent(logger, transport) -> None:
    await transport.async_connect()
    await transport.async_read(0x0000, 8)
    commands = [data.decode() for _, data, _ in logger.written]
    assert commands[0] == "AT+DTYPE\n"
    assert all(c.startswith("AT+INVDATA=8,0103") for c in commands[1:])


async def test_exception_reply_means_register_unavailable(logger, transport) -> None:
    logger.unavailable_from = 0x2700
    await transport.async_connect()
    with pytest.raises(RegisterUnavailable):
        await transport.async_read(0x2730, 8)
    assert await transport.async_read(0x0000, 1) == [3]


async def test_silence_times_out_and_the_next_command_recovers(logger, transport) -> None:
    await transport.async_connect()
    logger.silent = True
    with (
        patch("custom_components.deye_local.transport.REPLY_TIMEOUT", 0.05),
        pytest.raises(TransportError, match="no complete reply"),
    ):
        await transport.async_read(0x0000, 1)
    logger.silent = False
    assert await transport.async_read(0x0000, 1) == [3]


async def test_concurrent_reads_are_serialised(logger, transport) -> None:
    logger.registers.update({0x0010: 111, 0x0020: 222})
    await transport.async_connect()
    first, second = await asyncio.gather(
        transport.async_read(0x0010, 1), transport.async_read(0x0020, 1)
    )
    assert (first, second) == ([111], [222])


async def test_failed_handshake_closes_the_session(logger, transport) -> None:
    logger.silent = True
    with (
        patch("custom_components.deye_local.transport.REPLY_TIMEOUT", 0.05),
        pytest.raises(TransportError),
    ):
        await transport.async_connect()
    assert not transport.connected
    assert not logger.is_connected


async def test_reading_without_a_session_fails_cleanly(transport) -> None:
    with pytest.raises(TransportError, match="not connected"):
        await transport.async_read(0x0000, 1)


async def test_disconnect_during_a_command_fails_fast(logger, transport) -> None:
    await transport.async_connect()
    logger.silent = True
    task = asyncio.create_task(transport.async_read(0x0000, 1))
    await asyncio.sleep(0)
    logger.is_connected = False
    transport._on_disconnect(None)
    with pytest.raises(TransportError, match="disconnected"):
        await asyncio.wait_for(task, 1)


async def test_late_reply_is_not_taken_for_the_next_one(logger, transport) -> None:
    await transport.async_connect()
    logger.registers[0x0010] = 111
    transport._on_notify(None, bytearray(reply_for(0x0099, 1, [999]).encode()))
    assert await transport.async_read(0x0010, 1) == [111]


async def test_repeated_replies_never_land_in_another_read(logger, transport) -> None:
    """Every read plan of both families, with each reply delivered twice (#18)."""
    logger.registers = {r: (r * 7 + 1) & 0xFFFF for r in range(0x3000)}
    logger.repeats = True
    await transport.async_connect()
    for family in (SINGLE_PHASE, THREE_PHASE):
        blocks = [
            *(battery_serial_block(i) for i in range(MAX_BATTERIES)),
            *protocol.plan_blocks(family.setting_registers, MAX_BLOCK),
            *protocol.plan_blocks(family.registers, MAX_BLOCK),
            (0x0010, 1),
            (0x0020, 1),
        ]
        for start, count in blocks:
            expected = [logger.registers[r] for r in range(start, start + count)]
            assert await transport.async_read(start, count) == expected


async def test_repeated_rejection_does_not_reject_the_next_read(logger, transport) -> None:
    logger.repeats = True
    logger.unavailable_from = 0x2700
    logger.registers[0x0010] = 111
    await transport.async_connect()
    for start in (0x2730, 0x2756):
        with pytest.raises(RegisterUnavailable):
            await transport.async_read(start, 8)
    assert await transport.async_read(0x0010, 1) == [111]


async def test_repeated_write_echo_is_skipped(logger, transport) -> None:
    logger.repeats = True
    await transport.async_connect()
    await transport.async_write(0x00D2, [50])
    await transport.async_write(0x00D3, [60])
    assert await transport.async_read(0x00D3, 1) == [60]


async def test_reads_of_the_same_length_are_kept_apart(logger, transport) -> None:
    await transport.async_connect()
    for start, count in ((0x00A6, 13), (0x00A6, 13), (0x00B6, 13), (0x00C6, 5)):
        await transport.async_read(start, count)
    frames = [bytes.fromhex(data.decode().split(",")[1]) for _, data, _ in logger.written[1:]]
    assert [(f[2] << 8 | f[3], f[5]) for f in frames] == [
        (0x00A6, 13),
        (0x00A6, 13),
        (0x0000, 1),
        (0x00B6, 13),
        (0x00C6, 5),
    ]


async def test_closed_transport_refuses_to_reconnect(logger, transport) -> None:
    await transport.async_connect()
    await transport.async_close()
    assert not logger.is_connected
    with pytest.raises(TransportError, match="closed"):
        await transport.async_connect()


async def test_close_while_connecting_releases_the_logger(transport) -> None:
    fake = FakeLogger()
    started = asyncio.Event()

    async def slow_connect(*args, **kwargs):
        started.set()
        await asyncio.sleep(0.05)
        return fake

    with patch("custom_components.deye_local.transport.establish_connection", slow_connect):
        connecting = asyncio.create_task(transport.async_connect())
        await started.wait()
        await transport.async_close()
        with pytest.raises(TransportError):
            await connecting
    assert not fake.is_connected
    assert not transport.connected


async def test_cancelled_open_releases_the_logger(transport) -> None:
    fake = FakeLogger()
    fake.silent = True

    async def connect(*args, **kwargs):
        return fake

    with patch("custom_components.deye_local.transport.establish_connection", connect):
        task = asyncio.create_task(transport.async_connect())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not fake.is_connected


async def test_hung_write_times_out(logger, transport) -> None:
    await transport.async_connect()

    async def hang(*args, **kwargs):
        await asyncio.sleep(10)

    logger.write_gatt_char = hang
    with (
        patch("custom_components.deye_local.transport.REPLY_TIMEOUT", 0.05),
        pytest.raises(TransportError, match="no complete reply"),
    ):
        await transport.async_read(0x0000, 1)


@pytest.mark.parametrize(
    "code,error",
    [(2, RegisterUnavailable), (6, TransportError)],
    ids=["illegal-address", "slave-busy"],
)
async def test_only_illegal_address_means_unavailable(logger, transport, code, error) -> None:
    await transport.async_connect()
    body = bytes([1, 0x83, code])
    crc = protocol.crc16(body)
    reply = "+ok=" + (body + bytes([crc & 0xFF, crc >> 8])).hex().upper()

    async def answer(char, data, response):
        asyncio.get_running_loop().call_soon(logger._notify, None, bytearray(reply.encode()))

    logger.write_gatt_char = answer
    with pytest.raises(error) as caught:
        await transport.async_read(0x2730, 8)
    if error is TransportError:
        assert not isinstance(caught.value, RegisterUnavailable)


async def test_write_sends_write_multiple_and_checks_the_echo(logger, transport) -> None:
    await transport.async_connect()
    await transport.async_write(0x00D2, [50])
    assert logger.registers[0x00D2] == 50
    command = logger.written[-1][1].decode()
    assert command.startswith("AT+INVDATA=11,011000D2000102")
    assert await transport.async_read(0x00D2, 1) == [50]


async def test_failed_connection_is_reported(transport) -> None:
    async def refuse(*args, **kwargs):
        raise OSError("adapter busy")

    with (
        patch("custom_components.deye_local.transport.establish_connection", refuse),
        pytest.raises(TransportError, match="could not open"),
    ):
        await transport.async_connect()


async def test_garbled_reply_is_a_transport_error(logger, transport) -> None:
    await transport.async_connect()
    with (
        patch(
            "custom_components.deye_local.transport.protocol.parse_read",
            side_effect=protocol.ProtocolError("reply failed its CRC check"),
        ),
        pytest.raises(TransportError, match="CRC"),
    ):
        await transport.async_read(0, 1)


async def test_write_needs_a_session(transport) -> None:
    with pytest.raises(TransportError, match="not connected"):
        await transport.async_write(0x00D2, [50])


async def test_write_with_a_bad_echo_fails(logger, transport) -> None:
    await transport.async_connect()
    with (
        patch(
            "custom_components.deye_local.transport.protocol.parse_write",
            side_effect=protocol.ProtocolError("echo mismatch"),
        ),
        pytest.raises(TransportError, match="echo mismatch"),
    ):
        await transport.async_write(0x00D2, [50])


async def test_failed_disconnect_is_not_raised(logger, transport) -> None:
    await transport.async_connect()

    async def broken() -> None:
        raise OSError("already gone")

    logger.disconnect = broken
    await transport.async_disconnect()
    assert not transport.connected


async def test_command_after_the_session_dropped_fails(transport) -> None:
    with pytest.raises(TransportError, match="not connected"):
        await transport._command(protocol.HANDSHAKE, protocol.handshake_complete)


async def test_gatt_failure_is_a_transport_error(logger, transport) -> None:
    await transport.async_connect()

    async def broken(*args, **kwargs) -> None:
        raise OSError("ATT error")

    logger.write_gatt_char = broken
    with pytest.raises(TransportError, match="OSError: ATT error"):
        await transport.async_read(0, 1)


def test_fresher_device_is_used(transport) -> None:
    info = service_info()
    transport.set_device(info.device)
    assert transport._device is info.device


@pytest.mark.parametrize(
    "service_uuid,notify_char,has_command,has_notify",
    [
        (FEE7_SERVICE_UUID, FEE7_NOTIFY_CHAR, False, True),
        (FEE7_SERVICE_UUID, FEE7_NOTIFY_CHAR, True, False),
        (SERVICE_UUID, NOTIFY_CHAR, False, True),
        (SERVICE_UUID, NOTIFY_CHAR, True, False),
        (SERVICE_UUID, NOTIFY_CHAR, False, False),
        (
            "0000ffff-0000-1000-8000-00805f9b34fb",
            FEE7_NOTIFY_CHAR,
            True,
            True,
        ),
    ],
)
async def test_unsupported_gatt_layout(
    transport, service_uuid, notify_char, has_command, has_notify
) -> None:
    fake = FakeLogger(
        service_uuid=service_uuid,
        notify_char=notify_char,
        has_command=has_command,
        has_notify=has_notify,
    )

    async def connect(*args, **kwargs):
        return fake

    with (
        patch(
            "custom_components.deye_local.transport.establish_connection",
            connect,
        ),
        pytest.raises(
            TransportError,
            match="unsupported GATT layout",
        ),
    ):
        await transport.async_connect()

    assert not transport.connected
    assert not fake.is_connected
    assert not fake.written
    assert fake.cache_cleared == 1


async def _connect_to(transport, fake) -> None:
    async def connect(*args, **kwargs):
        return fake

    with patch("custom_components.deye_local.transport.establish_connection", connect):
        await transport.async_connect()


async def test_unsupported_gatt_layout_names_what_was_found(transport) -> None:
    fake = FakeLogger(has_notify=False)
    fake.services.append(fake_service("0000180a-0000-1000-8000-00805f9b34fb", {}))
    custom = MagicMock(uuid="12345678-1234-1234-1234-123456789abc")
    fake.services.append(fake_service(custom.uuid, {custom.uuid: custom}))

    with pytest.raises(TransportError) as err:
        await _connect_to(transport, fake)

    assert str(err.value) == (
        "unsupported GATT layout: 0922[fec7], 180a[], "
        "12345678-1234-1234-1234-123456789abc[12345678-1234-1234-1234-123456789abc]"
    )


async def test_unsupported_gatt_layout_without_services(transport) -> None:
    fake = FakeLogger()
    fake.services = []

    with pytest.raises(TransportError, match="unsupported GATT layout: no services"):
        await _connect_to(transport, fake)


async def test_failed_cache_clear_keeps_the_layout_error(transport) -> None:
    fake = FakeLogger(has_command=False)

    async def broken() -> bool:
        raise OSError("gone")

    fake.clear_cache = broken

    with pytest.raises(TransportError, match="unsupported GATT layout"):
        await _connect_to(transport, fake)
    assert not fake.is_connected


async def test_command_characteristic_in_another_service_too(transport) -> None:
    fake = FakeLogger()
    stray = MagicMock(uuid=COMMAND_CHAR)
    fake.services.insert(
        0, fake_service("0000ffff-0000-1000-8000-00805f9b34fb", {COMMAND_CHAR: stray})
    )

    await _connect_to(transport, fake)
    assert await transport.async_read(0, 1) == [3]
    assert fake.cache_cleared == 0


async def test_0922_characteristics_in_another_service(
    transport,
) -> None:
    fake = FakeLogger(
        service_uuid="0000ffff-0000-1000-8000-00805f9b34fb",
        notify_char=NOTIFY_CHAR,
    )

    async def connect(*args, **kwargs):
        return fake

    with patch(
        "custom_components.deye_local.transport.establish_connection",
        connect,
    ):
        await transport.async_connect()
        assert await transport.async_read(0, 1) == [3]
        await transport.async_disconnect()


async def test_reconnect_resolves_fresh_characteristics(
    transport,
) -> None:
    first = FakeLogger()
    second = FakeLogger(
        service_uuid=FEE7_SERVICE_UUID,
        notify_char=FEE7_NOTIFY_CHAR,
    )

    clients = iter([first, second])

    async def connect(*args, **kwargs):
        return next(clients)

    with patch(
        "custom_components.deye_local.transport.establish_connection",
        connect,
    ):
        await transport.async_connect()
        assert await transport.async_read(0, 1) == [3]
        await transport.async_disconnect()

        await transport.async_connect()
        assert await transport.async_read(0, 1) == [3]
        await transport.async_disconnect()

    assert len(first.written) == 2
    assert len(second.written) == 2
    assert not first.is_connected
    assert not second.is_connected
