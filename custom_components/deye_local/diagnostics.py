"""Diagnostics, including a register dump that helps map new inverter families.

Serial numbers and the logger's address are redacted, also where they appear as
raw register values, because users are asked to share this file publicly.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_ADDRESS, CONF_HOST
from homeassistant.core import HomeAssistant

from . import DeyeLocalConfigEntry
from .ble import BluetoothRoute
from .const import CONF_SERIAL
from .models import MAX_BATTERIES, REG_SERIAL, battery_serial_block, decode

TO_REDACT = {CONF_ADDRESS, CONF_HOST, CONF_SERIAL}
_MAC = re.compile(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")


def _serial_registers() -> set[int]:
    registers = set(REG_SERIAL)
    for index in range(MAX_BATTERIES):
        start, count = battery_serial_block(index)
        registers.update(range(start, start + count))
    return registers


def _name_shape(name: str) -> str:
    """The start of the name, which tells logger types apart; the rest is the serial."""
    prefix = "AP_" if name.startswith("AP_") else name[:1]
    return prefix.ljust(len(name), "*")


def _describe_route(route: BluetoothRoute | None) -> dict[str, Any]:
    if route is None:
        return {}
    route.refresh()
    return {
        "name": _name_shape(route.name) if route.name else None,
        "rssi": route.rssi,
        "source": _MAC.sub(REDACTED, route.source) if route.source else None,
    }


def _redact_dump(dump: dict[str, Any], hidden: set[int]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, values in dump.items():
        if isinstance(values, list):
            start = int(key, 16)
            values = [
                REDACTED if start + offset in hidden else value
                for offset, value in enumerate(values)
            ]
        redacted[key] = values
    return redacted


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DeyeLocalConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    family = coordinator.family
    hidden = _serial_registers()

    dump = await coordinator.async_dump()

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "family": {
            "key": family.key,
            "name": family.name,
            "support": family.support.value,
        },
        "logger": {**_describe_route(coordinator.route), **coordinator.transport.describe()},
        "last_error": coordinator.last_error,
        "variants": sorted(coordinator.variants),
        # What the entities show, so a report can be checked against the
        # inverter or the Deye Cloud without screenshots.
        "values": {
            sensor.key: decode(sensor, coordinator.data or {}, coordinator.variants)
            for sensor in family.sensors
            if not set(sensor.registers) & hidden
        },
        "batteries": [
            {"slot": index + 1, "serial": REDACTED}
            for index in sorted(coordinator.battery_slots.values())
        ],
        "polled_registers": {
            f"{address:04X}": REDACTED if address in hidden else value
            for address, value in sorted((coordinator.data or {}).items())
        },
        "register_dump": _redact_dump(dump, hidden),
    }
