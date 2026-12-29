"""Framing for the WiBLE logger's local command channel, independent of Home Assistant.

The logger speaks ASCII over BLE:

* ``AT+DTYPE`` is the handshake; the reply is ``+ok=<a>,<b>``.
* ``AT+INVDATA=<n>,<hex>`` forwards a Modbus RTU frame of ``n`` bytes to the
  inverter; the reply is ``+ok=<hex>`` carrying the inverter's Modbus response.

Replies can arrive split over several notifications and without a line ending,
so completeness is judged from the content rather than a terminator.
"""

from __future__ import annotations

import re

from .modbus import (
    READ_HOLDING,
    SLAVE_ID,
    WRITE_MULTIPLE,
    ExceptionReply,
    ProtocolError,
    read_request,
    register_values,
    write_request,
)

HANDSHAKE = "AT+DTYPE"

_OK = "+ok="
_HANDSHAKE_RE = re.compile(r"\+ok=\d+,\d+")


def crc16(data: bytes) -> int:
    """CRC-16/Modbus."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _rtu(request: bytes) -> bytes:
    """Wrap a request for the serial line, CRC low byte first."""
    body = bytes([SLAVE_ID]) + request
    crc = crc16(body)
    return body + bytes([crc & 0xFF, crc >> 8])


def read_frame(start: int, count: int) -> bytes:
    return _rtu(read_request(start, count))


def write_frame(start: int, values: list[int]) -> bytes:
    return _rtu(write_request(start, values))


def _command(frame: bytes) -> str:
    return f"AT+INVDATA={len(frame)},{frame.hex().upper()}"


def read_command(start: int, count: int) -> str:
    return _command(read_frame(start, count))


def write_command(start: int, values: list[int]) -> str:
    return _command(write_frame(start, values))


def is_error(buffer: str) -> bool:
    return "ERR" in buffer.upper()


def handshake_complete(buffer: str) -> bool:
    return _HANDSHAKE_RE.search(buffer) is not None or is_error(buffer)


def parse_handshake(buffer: str) -> str:
    match = _HANDSHAKE_RE.search(buffer)
    if match is None:
        raise ProtocolError(f"unexpected handshake reply {buffer.strip()!r}")
    return match.group(0)[len(_OK) :]


def _find_reply(buffer: str, header: bytes, size: int, rejection: bool = True) -> bytes | None:
    """The first intact reply of ``size`` bytes that starts with ``header``.

    A second copy of the previous reply can come in ahead of the wanted one, so
    every reply in the buffer is checked. Modbus exceptions are shorter than a
    normal reply and count as an answer unless ``rejection`` is off.
    """
    wanted = [(header, size)]
    if rejection:
        wanted.append((bytes([header[0], header[1] | 0x80]), 5))
    for part in buffer.split(_OK)[1:]:
        text = part.strip()
        for start, length in wanted:
            try:
                raw = bytes.fromhex(text[: 2 * length])
            except ValueError:
                continue
            if (
                len(raw) == length
                and raw.startswith(start)
                and crc16(raw[:-2]) == raw[-2] | raw[-1] << 8
            ):
                return raw
    return None


def _find_read(buffer: str, count: int, rejection: bool = True) -> bytes | None:
    # slave, function, byte count, data, crc (2)
    header = bytes([SLAVE_ID, READ_HOLDING, 2 * count])
    return _find_reply(buffer, header, 5 + 2 * count, rejection)


def _find_write(buffer: str, start: int, count: int) -> bytes | None:
    # slave, function, address (2), count (2), crc (2)
    header = bytes([SLAVE_ID, WRITE_MULTIPLE, start >> 8, start & 0xFF, 0, count])
    return _find_reply(buffer, header, 8)


def read_complete(buffer: str, count: int, rejection: bool = True) -> bool:
    return _find_read(buffer, count, rejection) is not None or is_error(buffer)


def write_complete(buffer: str, start: int, count: int) -> bool:
    return _find_write(buffer, start, count) is not None or is_error(buffer)


def _checked(raw: bytes | None, buffer: str) -> bytes:
    if raw is None:
        raise ProtocolError(f"logger returned {buffer.strip()!r}")
    if raw[1] & 0x80:
        raise ExceptionReply(raw[2])
    return raw


def parse_read(buffer: str, count: int, rejection: bool = True) -> list[int]:
    return register_values(_checked(_find_read(buffer, count, rejection), buffer)[3:-2])


def parse_write(buffer: str, start: int, count: int) -> None:
    """Check that the inverter echoed the address and count it was asked to write."""
    _checked(_find_write(buffer, start, count), buffer)
