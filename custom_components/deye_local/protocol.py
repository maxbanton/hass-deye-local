"""Framing for the WiBLE logger's local command channel, independent of Home Assistant.

The logger speaks ASCII over BLE:

* ``AT+DTYPE`` is the handshake; the reply is ``+ok=<a>,<b>``.
* ``AT+INVDATA=<n>,<hex>`` forwards a Modbus RTU frame of ``n`` bytes to the
  inverter; the reply is ``+ok=<hex>`` carrying the inverter's Modbus response.
  Deye inverters accept settings only through "write multiple registers".

Replies can arrive split over several notifications and without a line ending,
so completeness is judged from the content rather than a terminator.
"""

from __future__ import annotations

import re

HANDSHAKE = "AT+DTYPE"
SLAVE_ID = 0x01
READ_HOLDING = 0x03
WRITE_MULTIPLE = 0x10
ILLEGAL_DATA_ADDRESS = 0x02

_OK = "+ok="
_HANDSHAKE_RE = re.compile(r"\+ok=\d+,\d+")


class ProtocolError(Exception):
    """A reply could not be parsed or failed validation."""


class ExceptionReply(ProtocolError):
    """The inverter answered with a Modbus exception."""

    def __init__(self, code: int) -> None:
        super().__init__(f"inverter rejected the request (exception {code})")
        self.code = code


def crc16(data: bytes) -> int:
    """CRC-16/Modbus."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def read_frame(start: int, count: int) -> bytes:
    """Modbus RTU 'read holding registers' request, CRC low byte first."""
    if not 0 <= start <= 0xFFFF or not 1 <= count <= 125:
        raise ValueError(f"invalid read {start:#06x}+{count}")
    body = bytes([SLAVE_ID, READ_HOLDING, start >> 8, start & 0xFF, 0, count])
    crc = crc16(body)
    return body + bytes([crc & 0xFF, crc >> 8])


def write_frame(start: int, values: list[int]) -> bytes:
    """Modbus RTU 'write multiple registers' request, CRC low byte first."""
    count = len(values)
    if not 0 <= start <= 0xFFFF or not 1 <= count <= 123:
        raise ValueError(f"invalid write {start:#06x}+{count}")
    if any(not 0 <= value <= 0xFFFF for value in values):
        raise ValueError(f"register values out of range: {values}")
    body = bytes(
        [SLAVE_ID, WRITE_MULTIPLE, start >> 8, start & 0xFF, 0, count, 2 * count]
    ) + b"".join(value.to_bytes(2, "big") for value in values)
    crc = crc16(body)
    return body + bytes([crc & 0xFF, crc >> 8])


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
    data = _checked(_find_read(buffer, count, rejection), buffer)[3:-2]
    return [data[i] << 8 | data[i + 1] for i in range(0, len(data), 2)]


def parse_write(buffer: str, start: int, count: int) -> None:
    """Check that the inverter echoed the address and count it was asked to write."""
    _checked(_find_write(buffer, start, count), buffer)


def plan_blocks(
    addresses: set[int] | list[int], max_block: int, max_gap: int = 4
) -> list[tuple[int, int]]:
    """Group register addresses into as few reads as possible.

    Neighbouring addresses are merged when the gap between them is small, and no
    read is longer than ``max_block`` registers.
    """
    blocks: list[tuple[int, int]] = []
    for address in sorted(set(addresses)):
        if blocks:
            start, count = blocks[-1]
            end = start + count - 1
            if address - end <= max_gap + 1 and address - start < max_block:
                blocks[-1] = (start, address - start + 1)
                continue
        blocks.append((address, 1))
    return blocks


def decode_ascii(words: list[int], swapped: bool = False) -> str:
    """Decode registers holding two ASCII characters each.

    Battery modules store the low byte first, the inverter the high byte first.
    """
    chars = []
    for word in words:
        pair = (word & 0xFF, word >> 8) if swapped else (word >> 8, word & 0xFF)
        chars.extend(pair)
    return bytes(c for c in chars if 32 <= c < 127).decode("ascii").strip()
