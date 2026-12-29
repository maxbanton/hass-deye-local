"""Modbus TCP session with the data logger or a Modbus gateway.

A reply repeats the number of its request, so a reply to an earlier request is
skipped rather than mistaken for the one being waited for.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
from typing import Any

from . import modbus
from .const import TCP_MAX_BLOCK, TCP_REPLY_TIMEOUT
from .modbus import (
    ILLEGAL_DATA_ADDRESS,
    ILLEGAL_FUNCTION,
    SLAVE_ID,
    ExceptionReply,
    ProtocolError,
)
from .models import REG_DEVICE_TYPE
from .transport import RegisterUnavailable, Transport, TransportError

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0

# Transaction number, protocol (0 for Modbus), length of what follows, unit.
_HEADER = struct.Struct(">HHHB")
# The length counts the unit, then a function code and at least one more byte.
_MIN_LENGTH = 3
_MAX_LENGTH = 254


class TcpTransport(Transport):
    max_block = TCP_MAX_BLOCK

    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._transaction = 0
        self._closed = False

    @property
    def connected(self) -> bool:
        return (
            self._reader is not None
            and self._writer is not None
            and not self._reader.at_eof()
            and not self._writer.is_closing()
        )

    async def async_connect(self) -> None:
        async with self._connect_lock:
            if self._closed:
                raise TransportError("transport closed")
            if self.connected:
                return
            await self.async_disconnect()
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    self._reader, self._writer = await asyncio.open_connection(
                        self._host, self._port
                    )
            except (OSError, UnicodeError) as err:  # UnicodeError: not a valid host name
                # The message would carry the address, and errors end up in the
                # diagnostics users share.
                _LOGGER.debug("Connecting to %s:%d failed: %s", self._host, self._port, err)
                raise TransportError(f"could not connect ({type(err).__name__})") from err
            if self._closed:
                await self.async_disconnect()
                raise TransportError("transport closed while connecting")

    async def async_read(self, start: int, count: int) -> list[int]:
        try:
            return await self._read(start, count)
        except ExceptionReply as err:
            # The logger reports "illegal function" for registers the inverter
            # does not have, and also when the inverter does not answer at all.
            if err.code == ILLEGAL_DATA_ADDRESS or (
                err.code == ILLEGAL_FUNCTION and await self._inverter_answers()
            ):
                raise RegisterUnavailable(f"read {start:#06x}+{count}: {err}") from err
            raise TransportError(f"read {start:#06x}+{count}: {err}") from err
        except ProtocolError as err:
            raise TransportError(f"read {start:#06x}+{count}: {err}") from err

    async def _read(self, start: int, count: int) -> list[int]:
        reply = await self._request(modbus.read_request(start, count))
        return modbus.parse_read_reply(reply, count)

    async def _inverter_answers(self) -> bool:
        try:
            await self._read(REG_DEVICE_TYPE, 1)
        except ProtocolError:
            return False
        return True

    async def async_write(self, start: int, values: list[int]) -> None:
        try:
            reply = await self._request(modbus.write_request(start, values))
            modbus.check_write_reply(reply, start, len(values))
        except ProtocolError as err:
            raise TransportError(f"write {start:#06x}+{len(values)}: {err}") from err

    async def async_disconnect(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is None:
            return
        writer.close()
        with contextlib.suppress(OSError):
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await writer.wait_closed()

    async def async_close(self) -> None:
        self._closed = True
        await self.async_disconnect()

    def describe(self) -> dict[str, Any]:
        return {"connection": "modbus_tcp", "port": self._port}

    async def _request(self, request: bytes) -> bytes:
        async with self._lock:
            reader, writer = self._reader, self._writer
            if reader is None or writer is None or not self.connected:
                raise TransportError("not connected")
            self._transaction = self._transaction % 0xFFFF + 1
            try:
                async with asyncio.timeout(TCP_REPLY_TIMEOUT):
                    header = _HEADER.pack(self._transaction, 0, len(request) + 1, SLAVE_ID)
                    writer.write(header + request)
                    await writer.drain()
                    return await self._reply(reader)
            except BaseException as err:
                # Part of the reply may still be on its way, and what follows
                # could no longer be split into replies.
                writer.close()
                if isinstance(err, TimeoutError):
                    raise TransportError("no reply from the logger") from err
                if isinstance(err, (OSError, EOFError)):
                    raise TransportError("the logger closed the connection") from err
                raise

    async def _reply(self, reader: asyncio.StreamReader) -> bytes:
        while True:
            header = await reader.readexactly(_HEADER.size)
            transaction, protocol, length, _unit = _HEADER.unpack(header)
            if protocol != 0 or not _MIN_LENGTH <= length <= _MAX_LENGTH:
                raise ProtocolError(f"not a Modbus TCP reply: {header.hex()}")
            reply = await reader.readexactly(length - 1)
            if transaction == self._transaction:
                return reply
            _LOGGER.debug("Skipping a reply to request %d", transaction)
