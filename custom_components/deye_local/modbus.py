"""Modbus requests and register values, independent of how they reach the inverter.

Deye inverters accept settings only through "write multiple registers".
"""

from __future__ import annotations

SLAVE_ID = 0x01
READ_HOLDING = 0x03
WRITE_MULTIPLE = 0x10
ILLEGAL_FUNCTION = 0x01
ILLEGAL_DATA_ADDRESS = 0x02


class ProtocolError(Exception):
    """A reply could not be parsed or failed validation."""


class ExceptionReply(ProtocolError):
    """The inverter answered with a Modbus exception."""

    def __init__(self, code: int) -> None:
        super().__init__(f"inverter rejected the request (exception {code})")
        self.code = code


def read_request(start: int, count: int) -> bytes:
    """'Read holding registers', from the function code on."""
    if not 0 <= start <= 0xFFFF or not 1 <= count <= 125:
        raise ValueError(f"invalid read {start:#06x}+{count}")
    return bytes([READ_HOLDING, start >> 8, start & 0xFF, 0, count])


def write_request(start: int, values: list[int]) -> bytes:
    """'Write multiple registers', from the function code on."""
    count = len(values)
    if not 0 <= start <= 0xFFFF or not 1 <= count <= 123:
        raise ValueError(f"invalid write {start:#06x}+{count}")
    if any(not 0 <= value <= 0xFFFF for value in values):
        raise ValueError(f"register values out of range: {values}")
    return bytes([WRITE_MULTIPLE, start >> 8, start & 0xFF, 0, count, 2 * count]) + b"".join(
        value.to_bytes(2, "big") for value in values
    )


def parse_read_reply(reply: bytes, count: int) -> list[int]:
    """The registers in a read reply, given from the function code on."""
    _raise_if_rejected(reply)
    if reply[:2] != bytes([READ_HOLDING, 2 * count]) or len(reply) != 2 + 2 * count:
        raise ProtocolError(f"unexpected reply {reply.hex()}")
    return register_values(reply[2:])


def check_write_reply(reply: bytes, start: int, count: int) -> None:
    """Check that the inverter echoed the address and count it was asked to write."""
    _raise_if_rejected(reply)
    if reply != bytes([WRITE_MULTIPLE, start >> 8, start & 0xFF, 0, count]):
        raise ProtocolError(f"unexpected reply {reply.hex()}")


def _raise_if_rejected(reply: bytes) -> None:
    if reply[0] & 0x80:
        raise ExceptionReply(reply[1])


def register_values(data: bytes) -> list[int]:
    return [data[i] << 8 | data[i + 1] for i in range(0, len(data), 2)]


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
