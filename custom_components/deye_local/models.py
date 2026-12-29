"""Inverter families and their register maps.

Register 0 of every Deye inverter reports its family, and each family has its
own layout. Multi-register values are stored low word first.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cache
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)

REG_DEVICE_TYPE = 0x0000
REG_PROTOCOL = 0x0002
REG_SERIAL = tuple(range(0x0003, 0x0008))
IDENTITY_BLOCK = (0x0000, 8)


class Support(StrEnum):
    SUPPORTED = "supported"
    EXPERIMENTAL = "experimental"
    UNSUPPORTED = "unsupported"


class Kind(StrEnum):
    U16 = "u16"
    S16 = "s16"
    U32 = "u32"
    STATE = "state"
    ALARM = "alarm"
    FAULT = "fault"
    CLOCK = "clock"
    DEVICE_TYPE = "device_type"
    DIFFERENCE = "difference"
    # Four hex digits, as the Deye app shows the protocol version.
    HEX = "hex"


class Variant(StrEnum):
    """Readings some units report differently from Deye's protocol documents.

    No register tells which units do, so the coordinator works it out from the
    readings themselves (see ``Family.unit_checks``).
    """

    # Ten times coarser.
    POWER = "power"
    BATTERY_CURRENT = "battery_current"
    # Without the offset.
    DC_TEMPERATURE = "dc_temperature"


DEVICE_STATES = ["standby", "self_test", "normal", "alarm", "fault"]

# Deye displays fault bit n as code F(n+1).
FAULT_NAMES = {
    6: "DC/DC soft start failure",
    9: "Auxiliary power supply failure",
    12: "Working mode changed",
    17: "AC over-current",
    18: "Tz integration fault",
    19: "DC over-current",
    22: "AC current leakage",
    63: "Temperature too high",
}
ALARM_NAMES = {
    1: "Fan failure",
    2: "Grid phase failure",
    3: "Meter communication failure",
    30: "Battery loss",
    31: "Parallel communication quality",
}


@dataclass(frozen=True, kw_only=True)
class RegisterSensor:
    key: str
    name: str
    registers: tuple[int, ...]
    kind: Kind = Kind.U16
    scale: float = 1
    offset: int = 0
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    precision: int | None = None
    enabled: bool = True
    diagnostic: bool = False
    variant: Variant | None = None
    # PV string the sensor belongs to, when the unit may not have it.
    string: int | None = None
    # Fixed values, read with the settings instead of on every poll.
    setting: bool = False


@dataclass(frozen=True, kw_only=True)
class RegisterFlag:
    """One bit of a status register, shown as a binary sensor."""

    key: str
    name: str
    register: int
    bit: int
    enabled: bool = True


class ControlPlatform(StrEnum):
    NUMBER = "number"
    SELECT = "select"
    SWITCH = "switch"
    TIME = "time"


@dataclass(frozen=True, kw_only=True)
class Control:
    """A setting held in one holding register.

    ``mask`` limits a control to some bits of its register; the other bits are
    kept as the inverter reports them at write time, except ``write_bits``,
    which every write sets. Times are stored as HHMM in decimal.
    """

    key: str
    name: str
    register: int
    platform: ControlPlatform
    mask: int = 0xFFFF
    write_bits: int = 0
    scale: float = 1
    minimum: float = 0
    # None: the inverter's rated power.
    maximum: float | None = 100
    step: float = 1
    slider: bool = False
    unit: str | None = None
    device_class: str | None = None
    options: dict[int, str] = field(default_factory=dict)
    enabled: bool = True
    config: bool = True
    tou_slot: int | None = None


@dataclass(frozen=True)
class Family:
    key: str
    name: str
    codes: frozenset[int]
    support: Support
    sensors: tuple[RegisterSensor, ...] = field(default=())
    flags: tuple[RegisterFlag, ...] = field(default=())
    has_battery_modules: bool = False
    controls: tuple[Control, ...] = field(default=())
    rated_power: tuple[int, ...] = field(default=())
    # Keys of sensors an older version created, removed from the registry on setup.
    retired: tuple[str, ...] = field(default=())
    # Holds the MPPT count in bits 8-11.
    mppt_register: int | None = None
    # Each check returns True for the variant, False for documented units and
    # None when the readings cannot tell.
    unit_checks: tuple[tuple[Variant, Callable[[dict[int, int]], bool | None]], ...] = field(
        default=()
    )

    @property
    def registers(self) -> set[int]:
        return {
            reg for sensor in self.sensors if not sensor.setting for reg in sensor.registers
        } | {flag.register for flag in self.flags}

    @property
    def setting_registers(self) -> set[int]:
        mppt = {self.mppt_register} if self.mppt_register is not None else set()
        fixed = {reg for sensor in self.sensors if sensor.setting for reg in sensor.registers}
        return (
            {control.register for control in self.controls} | set(self.rated_power) | mppt | fixed
        )


def _words(regs: dict[int, int], addresses: tuple[int, ...]) -> int:
    value = 0
    for index, address in enumerate(addresses):
        value |= regs[address] << (16 * index)
    return value


def _bits(value: int) -> list[int]:
    return [bit for bit in range(value.bit_length()) if value >> bit & 1]


def decode(sensor: RegisterSensor, regs: dict[int, int], variants: Collection[Variant] = ()) -> Any:
    scale, offset = sensor.scale, sensor.offset
    if sensor.variant in variants:
        if sensor.variant is Variant.DC_TEMPERATURE:
            offset = 0
        else:
            scale *= 10
    try:
        raw = _words(regs, sensor.registers)
    except KeyError:
        return None
    width = 16 * len(sensor.registers)
    match sensor.kind:
        case Kind.S16:
            if raw >= 1 << (width - 1):
                raw -= 1 << width
        case Kind.STATE:
            return DEVICE_STATES[raw] if raw < len(DEVICE_STATES) else None
        case Kind.ALARM:
            return ", ".join(f"W{bit + 1:02d}" for bit in _bits(raw)) or "OK"
        case Kind.FAULT:
            return ", ".join(f"F{bit + 1:02d}" for bit in _bits(raw)) or "OK"
        case Kind.DEVICE_TYPE:
            return family_for(raw).name
        case Kind.HEX:
            return f"{raw:04X}"
        case Kind.DIFFERENCE:
            first, second = (regs[r] for r in sensor.registers)
            return round((first - second) * scale, sensor.precision or 0)
        case Kind.CLOCK:
            a, b, c = (regs[r] for r in sensor.registers)
            return (
                f"20{a >> 8:02d}-{a & 0xFF:02d}-{b >> 8:02d} "
                f"{b & 0xFF:02d}:{c >> 8:02d}:{c & 0xFF:02d}"
            )
    value = (raw - offset) * scale
    if sensor.precision is not None:
        return round(value, sensor.precision)
    return value


def describe_codes(sensor: RegisterSensor, regs: dict[int, int]) -> dict[str, str]:
    try:
        raw = _words(regs, sensor.registers)
    except KeyError:
        return {}
    if sensor.kind is Kind.FAULT:
        return {f"F{b + 1:02d}": FAULT_NAMES.get(b, "Unknown") for b in _bits(raw)}
    if sensor.kind is Kind.ALARM:
        return {f"W{b + 1:02d}": ALARM_NAMES.get(b, "Unknown") for b in _bits(raw)}
    return {}


P = SensorDeviceClass.POWER
E = SensorDeviceClass.ENERGY
V = SensorDeviceClass.VOLTAGE
A = SensorDeviceClass.CURRENT
T = SensorDeviceClass.TEMPERATURE
F = SensorDeviceClass.FREQUENCY
W = UnitOfPower.WATT
KWH = UnitOfEnergy.KILO_WATT_HOUR
VOLT = UnitOfElectricPotential.VOLT
AMP = UnitOfElectricCurrent.AMPERE
HZ = UnitOfFrequency.HERTZ
DEG = UnitOfTemperature.CELSIUS
TOTAL = SensorStateClass.TOTAL_INCREASING


def power(key, name, *regs, kind=Kind.S16, **kw) -> RegisterSensor:
    return RegisterSensor(
        key=key, name=name, registers=regs, kind=kind, unit=W, device_class=P, **kw
    )


def rated(*regs) -> RegisterSensor:
    return RegisterSensor(
        key="rated_power",
        name="Rated power",
        registers=regs,
        kind=Kind.U32,
        scale=0.1,
        precision=0,
        unit=W,
        device_class=P,
        state_class=None,
        diagnostic=True,
        setting=True,
    )


def hours(key, name, *regs, **kw) -> RegisterSensor:
    kind = Kind.U32 if len(regs) > 1 else Kind.U16
    return RegisterSensor(
        key=key,
        name=name,
        registers=regs,
        kind=kind,
        scale=0.1,
        unit=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=TOTAL,
        precision=1,
        **kw,
    )


def energy(key, name, *regs, **kw) -> RegisterSensor:
    kind = Kind.U32 if len(regs) > 1 else Kind.U16
    return RegisterSensor(
        key=key,
        name=name,
        registers=regs,
        kind=kind,
        scale=0.1,
        unit=KWH,
        device_class=E,
        state_class=TOTAL,
        precision=1,
        **kw,
    )


def volts(key, name, reg, scale=0.1, **kw) -> RegisterSensor:
    return RegisterSensor(
        key=key,
        name=name,
        registers=(reg,),
        scale=scale,
        unit=VOLT,
        device_class=V,
        precision=2 if scale < 0.1 else 1,
        **kw,
    )


def amps(key, name, reg, scale=0.01, kind=Kind.S16, **kw) -> RegisterSensor:
    return RegisterSensor(
        key=key,
        name=name,
        registers=(reg,),
        kind=kind,
        scale=scale,
        unit=AMP,
        device_class=A,
        precision=2 if scale < 0.1 else 1,
        **kw,
    )


TEMPERATURE_OFFSET = 1000


def temperature(key, name, reg, **kw) -> RegisterSensor:
    return RegisterSensor(
        key=key,
        name=name,
        registers=(reg,),
        kind=Kind.S16,
        scale=0.1,
        offset=TEMPERATURE_OFFSET,
        unit=DEG,
        device_class=T,
        precision=1,
        **kw,
    )


def hertz(key, name, reg, **kw) -> RegisterSensor:
    return RegisterSensor(
        key=key, name=name, registers=(reg,), scale=0.01, unit=HZ, device_class=F, precision=2, **kw
    )


def phases(make, key: str, name: str, first: int, **kw) -> tuple[RegisterSensor, ...]:
    """One sensor per phase, from three consecutive registers."""
    return tuple(make(key.format(n), name.format(n), first + n - 1, **kw) for n in (1, 2, 3))


def status(
    state: int, alarm: tuple[int, ...], fault: tuple[int, ...], clock: tuple[int, ...]
) -> tuple[RegisterSensor, ...]:
    return (
        RegisterSensor(
            key="device_state",
            name="Device state",
            registers=(state,),
            kind=Kind.STATE,
            device_class=SensorDeviceClass.ENUM,
            state_class=None,
        ),
        RegisterSensor(
            key="alarm", name="Alarm", registers=alarm, kind=Kind.ALARM, state_class=None
        ),
        RegisterSensor(
            key="fault", name="Fault", registers=fault, kind=Kind.FAULT, state_class=None
        ),
        RegisterSensor(
            key="inverter_clock",
            name="Inverter clock",
            registers=clock,
            kind=Kind.CLOCK,
            state_class=None,
            enabled=False,
            diagnostic=True,
        ),
    )


def bms(base: int, *, current_scale: float = 1) -> tuple[RegisterSensor, ...]:
    sensors = (
        volts("bms_charge_voltage", "BMS charge voltage", base, scale=0.01),
        volts("bms_discharge_voltage", "BMS discharge voltage", base + 1, scale=0.01),
        amps(
            "bms_charge_current_limit", "BMS charge current limit", base + 2, scale=1, kind=Kind.U16
        ),
        amps(
            "bms_discharge_current_limit",
            "BMS discharge current limit",
            base + 3,
            scale=1,
            kind=Kind.U16,
        ),
        RegisterSensor(
            key="bms_soc",
            name="BMS SOC",
            registers=(base + 4,),
            unit=PERCENTAGE,
            device_class=SensorDeviceClass.BATTERY,
        ),
        volts("bms_voltage", "BMS voltage", base + 5, scale=0.01),
        amps("bms_current", "BMS current", base + 6, scale=current_scale),
        amps(
            "bms_max_charge_current",
            "BMS max charge current",
            base + 8,
            scale=1,
            kind=Kind.U16,
            enabled=False,
        ),
        amps(
            "bms_max_discharge_current",
            "BMS max discharge current",
            base + 9,
            scale=1,
            kind=Kind.U16,
            enabled=False,
        ),
    )
    return tuple(replace(sensor, enabled=False) for sensor in sensors)


IDENTITY = (
    RegisterSensor(
        key="device_type",
        name="Device type",
        registers=(REG_DEVICE_TYPE,),
        kind=Kind.DEVICE_TYPE,
        state_class=None,
        diagnostic=True,
    ),
    RegisterSensor(
        key="protocol_version",
        name="Protocol version",
        registers=(REG_PROTOCOL,),
        kind=Kind.HEX,
        state_class=None,
        diagnostic=True,
        enabled=False,
    ),
)


# Per-module battery blocks, one every BATTERY_STRIDE registers. Offsets are
# relative to the start of a block; the first eight registers hold the serial.
BATTERY_BASE = 0x2730
BATTERY_STRIDE = 0x26
MAX_BATTERIES = 4
BATTERY_SERIAL_LENGTH = 8


def battery_serial_block(index: int) -> tuple[int, int]:
    return BATTERY_BASE + index * BATTERY_STRIDE, BATTERY_SERIAL_LENGTH


@cache
def battery_sensors(index: int) -> tuple[RegisterSensor, ...]:
    base = BATTERY_BASE + index * BATTERY_STRIDE
    mv = UnitOfElectricPotential.MILLIVOLT
    return (
        RegisterSensor(
            key="soc",
            name="SOC",
            registers=(base + 15,),
            scale=0.1,
            unit=PERCENTAGE,
            device_class=SensorDeviceClass.BATTERY,
            precision=1,
        ),
        volts("voltage", "Voltage", base + 8),
        amps("current", "Current", base + 9, scale=0.1),
        temperature("temperature", "Temperature", base + 10),
        RegisterSensor(
            key="max_cell_voltage",
            name="Max cell voltage",
            registers=(base + 22,),
            scale=0.001,
            unit=VOLT,
            device_class=V,
            precision=3,
        ),
        RegisterSensor(
            key="min_cell_voltage",
            name="Min cell voltage",
            registers=(base + 23,),
            scale=0.001,
            unit=VOLT,
            device_class=V,
            precision=3,
        ),
        RegisterSensor(
            key="cell_voltage_difference",
            name="Cell voltage difference",
            registers=(base + 22, base + 23),
            kind=Kind.DIFFERENCE,
            unit=mv,
            device_class=V,
            precision=0,
        ),
        RegisterSensor(
            key="soh",
            name="State of health",
            registers=(base + 16,),
            scale=0.1,
            unit=PERCENTAGE,
            precision=1,
        ),
        RegisterSensor(key="cycles", name="Cycles", registers=(base + 24,), state_class=TOTAL),
        RegisterSensor(
            key="capacity",
            name="Capacity",
            registers=(base + 18,),
            scale=0.1,
            unit="Ah",
            precision=1,
            enabled=False,
        ),
        temperature("max_cell_temperature", "Max cell temperature", base + 11, enabled=False),
        temperature("min_cell_temperature", "Min cell temperature", base + 12, enabled=False),
        temperature("mos_temperature", "MOS temperature", base + 13, enabled=False),
    )


def battery_sensor(index: int, key: str) -> RegisterSensor:
    return next(sensor for sensor in battery_sensors(index) if sensor.key == key)


def control_value(control: Control, regs: dict[int, int]) -> int | None:
    """The control's raw field: its register with the mask applied and shifted down."""
    raw = regs.get(control.register)
    if raw is None:
        return None
    shift = (control.mask & -control.mask).bit_length() - 1
    return (raw & control.mask) >> shift


def with_control_value(control: Control, current: int, value: int) -> int:
    shift = (control.mask & -control.mask).bit_length() - 1
    value = value << shift & control.mask
    return (current & ~control.mask & 0xFFFF) | value | control.write_bits


def rated_power(family: Family, regs: dict[int, int]) -> float | None:
    if not family.rated_power:
        return None
    try:
        return _words(regs, family.rated_power) * 0.1
    except KeyError:
        return None


def has_string(family: Family, sensor: RegisterSensor, regs: dict[int, int]) -> bool:
    if sensor.string is None or family.mppt_register is None:
        return True
    count = regs.get(family.mppt_register, 0) >> 8 & 0x0F
    return sensor.string <= (count or 2)


TOU_SLOTS = 6


def _current(key, name, reg, **kw) -> Control:
    return Control(
        key=key,
        name=name,
        register=reg,
        platform=ControlPlatform.NUMBER,
        maximum=240,
        unit=AMP,
        device_class="current",
        **kw,
    )


def _soc(key, name, reg, **kw) -> Control:
    return Control(
        key=key,
        name=name,
        register=reg,
        platform=ControlPlatform.NUMBER,
        slider=True,
        unit=PERCENTAGE,
        device_class="battery",
        **kw,
    )


def tou_controls(time: int, power: int, voltage: int, soc: int, charge: int) -> tuple[Control, ...]:
    controls: list[Control] = []
    for i in range(TOU_SLOTS):
        n = i + 1
        controls += [
            Control(
                key=f"tou{n}_time",
                name=f"TOU slot {n} time",
                register=time + i,
                platform=ControlPlatform.TIME,
                tou_slot=i,
            ),
            _soc(f"tou{n}_soc", f"TOU slot {n} SOC", soc + i, tou_slot=i),
            Control(
                key=f"tou{n}_power",
                name=f"TOU slot {n} power",
                register=power + i,
                platform=ControlPlatform.NUMBER,
                maximum=None,
                step=10,
                slider=True,
                unit=W,
                device_class="power",
                enabled=False,
                tou_slot=i,
            ),
            Control(
                key=f"tou{n}_voltage",
                name=f"TOU slot {n} voltage",
                register=voltage + i,
                platform=ControlPlatform.NUMBER,
                scale=0.01,
                maximum=65,
                step=0.1,
                unit=VOLT,
                device_class="voltage",
                enabled=False,
                tou_slot=i,
            ),
            Control(
                key=f"tou{n}_grid_charge",
                name=f"TOU slot {n} grid charge",
                register=charge + i,
                platform=ControlPlatform.SWITCH,
                mask=0x0001,
                enabled=False,
                tou_slot=i,
            ),
            Control(
                key=f"tou{n}_generator_charge",
                name=f"TOU slot {n} generator charge",
                register=charge + i,
                platform=ControlPlatform.SWITCH,
                mask=0x0002,
                enabled=False,
                tou_slot=i,
            ),
        ]
    return tuple(controls)


def _s16(value: int) -> int:
    return value - 0x10000 if value >= 0x8000 else value


# Some single phase units (a SUN-10K-SG02LP1-EU-AM3 among them) report grid, CT
# and load power in 10 W and battery current in 0.1 A, while others (the
# SUN-6K-SG05LP1-EU-AM2-P) use the documented 1 W and 0.01 A. Rated power,
# MPPT count and firmware words differ between such units but none is known to
# mark the units, and ha-solarman leaves the choice to the user. Both cases are
# told apart instead with readings whose units do not vary.
SINGLE_PHASE_GRID = 0x00A9
SINGLE_PHASE_LOAD = 0x00B2
SINGLE_PHASE_INVERTER = 0x00AF
SINGLE_PHASE_BATTERY_VOLTAGE = 0x00B7
SINGLE_PHASE_BATTERY_POWER = 0x00BE
SINGLE_PHASE_BATTERY_CURRENT = 0x00BF
# Below these the readings are too small to tell the units apart.
MIN_CHECK_POWER = 500  # W
MIN_CHECK_CURRENT = 5  # A


def _single_phase_power_coarse(regs: dict[int, int]) -> bool | None:
    """Grid plus inverter output equals load, in whichever units balance it.

    Inverter power is in 1 W on every unit. On a coarse unit the documented
    units leave 90% of the inverter power unbalanced, on a documented one the
    coarse units leave 900%, so the margin is wide.
    """
    try:
        grid, load, inverter = (
            _s16(regs[r]) for r in (SINGLE_PHASE_GRID, SINGLE_PHASE_LOAD, SINGLE_PHASE_INVERTER)
        )
    except KeyError:
        return None
    if abs(inverter) < MIN_CHECK_POWER:
        return None
    fine = abs(grid + inverter - load)
    coarse = abs(10 * grid + inverter - 10 * load)
    limit = 0.3 * abs(inverter)
    if coarse <= limit < fine:
        return True
    if fine <= limit < coarse:
        return False
    return None


def _single_phase_battery_current_coarse(regs: dict[int, int]) -> bool | None:
    """Battery current against battery power over voltage, both in fixed units."""
    try:
        voltage = regs[SINGLE_PHASE_BATTERY_VOLTAGE] * 0.01
        power = _s16(regs[SINGLE_PHASE_BATTERY_POWER])
        current = _s16(regs[SINGLE_PHASE_BATTERY_CURRENT]) * 0.01
    except KeyError:
        return None
    if not voltage or abs(power / voltage) < MIN_CHECK_CURRENT:
        return None
    ratio = current / (power / voltage)
    if 0.07 <= ratio <= 0.14:
        return True
    if 0.7 <= ratio <= 1.4:
        return False
    return None


# A SUN-6K-SG06LP1-EU-BM2 reports DC temperature without the offset and every
# other temperature with it.
SINGLE_PHASE_DC_TEMPERATURE = 0x005A
SINGLE_PHASE_AC_TEMPERATURE = 0x005B
# The two decodings are 100 °C apart, so at most one is this close.
MAX_DC_AC_GAP = 400  # 0.1 °C


def _single_phase_dc_temperature_bare(regs: dict[int, int]) -> bool | None:
    """DC temperature against AC temperature, which always has the offset."""
    dc = regs.get(SINGLE_PHASE_DC_TEMPERATURE)
    ac = regs.get(SINGLE_PHASE_AC_TEMPERATURE)
    # Zero is an empty register, and would pass for 0 °C.
    if not dc or not ac:
        return None
    dc = _s16(dc)
    ac -= TEMPERATURE_OFFSET
    if abs(dc - ac) <= MAX_DC_AC_GAP:
        return True
    if abs(dc - TEMPERATURE_OFFSET - ac) <= MAX_DC_AC_GAP:
        return False
    return None


# SUN-*K-SG0*LP1
SINGLE_PHASE = Family(
    key="single_phase_hybrid",
    name="Single phase hybrid",
    codes=frozenset({0x0003, 0x0300}),
    support=Support.SUPPORTED,
    has_battery_modules=True,
    sensors=(
        *IDENTITY,
        *status(
            0x003B, (0x0065, 0x0066), (0x0067, 0x0068, 0x0069, 0x006A), (0x0016, 0x0017, 0x0018)
        ),
        RegisterSensor(
            key="battery_soc",
            name="Battery SOC",
            registers=(0x00B8,),
            unit=PERCENTAGE,
            device_class=SensorDeviceClass.BATTERY,
        ),
        volts("battery_voltage", "Battery voltage", 0x00B7, scale=0.01),
        amps("battery_current", "Battery current", 0x00BF, variant=Variant.BATTERY_CURRENT),
        power("battery_power", "Battery power", 0x00BE),
        temperature("battery_temperature", "Battery temperature", 0x00B6),
        volts("grid_voltage", "Grid voltage", 0x0096),
        hertz("grid_frequency", "Grid frequency", 0x004F),
        power("grid_power", "Grid power", 0x00A9, variant=Variant.POWER),
        # Physical inverter grid port power, distinct from the external CT
        # measurement at the grid connection point.
        # Positive when importing, negative when exporting from the inverter.
        power(
            "inverter_grid_port_power",
            "Inverter grid port power",
            0x00A7,
            enabled=False,
            variant=Variant.POWER,
        ),
        amps("grid_current", "Grid current", 0x00A0, enabled=False),
        power(
            "external_ct_power", "External CT power", 0x00AC, enabled=False, variant=Variant.POWER
        ),
        volts("output_voltage", "Output voltage", 0x009C, enabled=False),
        hertz("output_frequency", "Output frequency", 0x00C1, enabled=False),
        power("inverter_power", "Inverter power", 0x00AF),
        power("load_power", "Load power", 0x00B2, variant=Variant.POWER),
        hertz("load_frequency", "Load frequency", 0x00C0, enabled=False),
        volts("load_voltage", "Load voltage", 0x009D, enabled=False),
        power("pv1_power", "PV1 power", 0x00BA, kind=Kind.U16),
        power("pv2_power", "PV2 power", 0x00BB, kind=Kind.U16),
        volts("pv1_voltage", "PV1 voltage", 0x006D, enabled=False),
        amps("pv1_current", "PV1 current", 0x006E, scale=0.1, kind=Kind.U16, enabled=False),
        volts("pv2_voltage", "PV2 voltage", 0x006F, enabled=False),
        amps("pv2_current", "PV2 current", 0x0070, scale=0.1, kind=Kind.U16, enabled=False),
        power("pv3_power", "PV3 power", 0x00BC, kind=Kind.U16, string=3),
        power("pv4_power", "PV4 power", 0x00BD, kind=Kind.U16, string=4),
        volts("pv3_voltage", "PV3 voltage", 0x0071, enabled=False, string=3),
        amps(
            "pv3_current", "PV3 current", 0x0072, scale=0.1, kind=Kind.U16, enabled=False, string=3
        ),
        volts("pv4_voltage", "PV4 voltage", 0x0073, enabled=False, string=4),
        amps(
            "pv4_current", "PV4 current", 0x0074, scale=0.1, kind=Kind.U16, enabled=False, string=4
        ),
        power("generator_power", "Generator power", 0x00A6, kind=Kind.U16, enabled=False),
        temperature(
            "dc_temperature",
            "DC temperature",
            SINGLE_PHASE_DC_TEMPERATURE,
            variant=Variant.DC_TEMPERATURE,
        ),
        temperature("ac_temperature", "AC temperature", SINGLE_PHASE_AC_TEMPERATURE),
        energy("today_battery_charge", "Today battery charge", 0x0046),
        energy("today_battery_discharge", "Today battery discharge", 0x0047),
        energy("total_battery_charge", "Total battery charge", 0x0048, 0x0049),
        energy("total_battery_discharge", "Total battery discharge", 0x004A, 0x004B),
        energy("today_grid_import", "Today grid import", 0x004C),
        energy("today_grid_export", "Today grid export", 0x004D),
        energy("total_grid_import", "Total grid import", 0x004E, 0x0050),
        energy("total_grid_export", "Total grid export", 0x0051, 0x0052),
        energy("today_load", "Today load consumption", 0x0054),
        energy("total_load", "Total load consumption", 0x0055, 0x0056),
        energy("today_production", "Today PV production", 0x006C),
        energy("total_production", "Total PV production", 0x0060, 0x0061),
        *bms(0x0138),
        rated(0x0010, 0x0011),
    ),
    flags=(RegisterFlag(key="grid_relay", name="Grid relay", register=0x00C2, bit=0),),
    rated_power=(0x0010, 0x0011),
    mppt_register=0x0012,
    unit_checks=(
        (Variant.POWER, _single_phase_power_coarse),
        (Variant.BATTERY_CURRENT, _single_phase_battery_current_coarse),
        (Variant.DC_TEMPERATURE, _single_phase_dc_temperature_bare),
    ),
    controls=(
        _current("max_charge_current", "Battery max charge current", 0x00D2, config=False),
        _current(
            "max_discharge_current",
            "Battery max discharge current",
            0x00D3,
            config=False,
            enabled=False,
        ),
        _current("grid_charge_current", "Grid charge current", 0x00E6, config=False),
        _soc("shutdown_soc", "Battery shutdown SOC", 0x00D9),
        _soc("restart_soc", "Battery restart SOC", 0x00DA),
        _soc("low_soc", "Battery low SOC", 0x00DB, enabled=False),
        _soc("grid_charge_start_soc", "Grid charge start SOC", 0x00E5, enabled=False),
        Control(
            key="grid_charge", name="Grid charge", register=0x00E8, platform=ControlPlatform.SWITCH
        ),
        Control(
            key="generator_charge",
            name="Generator charge",
            register=0x00E7,
            platform=ControlPlatform.SWITCH,
            enabled=False,
        ),
        Control(
            key="energy_pattern",
            name="Energy pattern",
            register=0x00F3,
            platform=ControlPlatform.SELECT,
            config=False,
            options={0: "battery_first", 1: "load_first"},
        ),
        Control(
            key="max_sell_power",
            name="Max sell power",
            register=0x00F5,
            platform=ControlPlatform.NUMBER,
            maximum=None,
            step=10,
            slider=True,
            unit=W,
            device_class="power",
            enabled=False,
        ),
        Control(
            key="zero_export_power",
            name="Zero export power",
            register=0x00CE,
            platform=ControlPlatform.NUMBER,
            maximum=1000,
            unit=W,
            device_class="power",
            enabled=False,
        ),
        Control(
            key="grid_peak_shaving",
            name="Grid peak shaving",
            register=0x0118,
            platform=ControlPlatform.SWITCH,
            mask=0x0100,
            enabled=False,
        ),
        Control(
            key="grid_peak_shaving_power",
            name="Grid peak shaving power",
            register=0x0125,
            platform=ControlPlatform.NUMBER,
            maximum=30000,
            step=10,
            unit=W,
            device_class="power",
            enabled=False,
        ),
        Control(
            key="work_mode",
            name="Work mode",
            register=0x00F4,
            platform=ControlPlatform.SELECT,
            options={0: "selling_first", 1: "zero_export_to_load", 2: "zero_export_to_ct"},
        ),
        Control(
            key="time_of_use",
            name="Time of use",
            register=0x00F8,
            platform=ControlPlatform.SWITCH,
            mask=0x0001,
        ),
        *tou_controls(time=0x00FA, power=0x0100, voltage=0x0106, soc=0x010C, charge=0x0112),
    ),
)


# Low voltage three phase hybrids hold the single phase settings 102 registers
# lower, with battery currents up to 350 A. Grid peak shaving is a bit pair:
# bit 4 holds the value and bit 5 marks it valid (10 off, 11 on).
THREE_PHASE_OFFSET = 0x0066
THREE_PHASE_OVERRIDES: dict[str, dict[str, Any]] = {
    "max_charge_current": {"maximum": 350},
    "max_discharge_current": {"maximum": 350},
    "grid_charge_current": {"maximum": 350},
    "grid_peak_shaving": {"mask": 0x0010, "write_bits": 0x0020},
}


# Settings the single phase map does not have, at their own addresses. Max solar
# power goes above the rated power (11000 W on a 10 kW unit, whose PV input takes
# up to 13000 W), so it is bounded by the range ha-solarman uses for these models.
THREE_PHASE_EXTRA_CONTROLS = (
    Control(key="solar_sell", name="Solar sell", register=0x0091, platform=ControlPlatform.SWITCH),
    Control(
        key="max_solar_power",
        name="Max solar power",
        register=0x0154,
        platform=ControlPlatform.NUMBER,
        maximum=32000,
        step=10,
        unit=W,
        device_class="power",
    ),
)


def three_phase_controls() -> tuple[Control, ...]:
    """The single phase controls at their three phase addresses, all enabled."""
    return (
        tuple(
            replace(
                c,
                register=c.register - THREE_PHASE_OFFSET,
                enabled=True,
                **THREE_PHASE_OVERRIDES.get(c.key, {}),
            )
            for c in SINGLE_PHASE.controls
        )
        + THREE_PHASE_EXTRA_CONTROLS
    )


# SUN-*K-SG0*LP3, SUN-*K-SG0*HP3
THREE_PHASE = Family(
    key="three_phase_hybrid",
    name="Three phase hybrid",
    codes=frozenset({0x0005, 0x0500}),
    support=Support.SUPPORTED,
    has_battery_modules=True,
    # Register 0x021C holds a fixed 25.0 °C on every unit seen, and the Deye app
    # does not show it.
    retired=("dc_temperature",),
    sensors=(
        *IDENTITY,
        *status(
            0x01F4, (0x0229, 0x022A), (0x022B, 0x022C, 0x022D, 0x022E), (0x003E, 0x003F, 0x0040)
        ),
        RegisterSensor(
            key="battery_soc",
            name="Battery SOC",
            registers=(0x024C,),
            unit=PERCENTAGE,
            device_class=SensorDeviceClass.BATTERY,
        ),
        volts("battery_voltage", "Battery voltage", 0x024B, scale=0.01),
        amps("battery_current", "Battery current", 0x024F),
        power("battery_power", "Battery power", 0x024E),
        temperature("battery_temperature", "Battery temperature", 0x024A),
        volts("grid_l1_voltage", "Grid L1 voltage", 0x0256),
        volts("grid_l2_voltage", "Grid L2 voltage", 0x0257),
        volts("grid_l3_voltage", "Grid L3 voltage", 0x0258),
        # Measured at the inverter's grid port, not at the meter: it is the grid
        # current the Deye Cloud shows, and reads several amps while grid power is
        # near 0 W.
        *phases(amps, "inverter_grid_port_l{}_current", "Inverter grid port L{} current", 0x0262),
        *phases(amps, "external_ct_l{}_current", "External CT L{} current", 0x0265),
        hertz("grid_frequency", "Grid frequency", 0x0261),
        # Totals are read from their original 16-bit registers: signed up to 32,767 W,
        # load and UPS unsigned up to 65,535 W. Protocol V104 added high words for
        # larger ones, but near 0 W the two words can disagree in sign and the reading
        # jumps by 65,536 W.
        power("grid_power", "Grid power", 0x0271),
        power("grid_l1_power", "Grid L1 power", 0x026E, enabled=False),
        power("grid_l2_power", "Grid L2 power", 0x026F, enabled=False),
        power("grid_l3_power", "Grid L3 power", 0x0270, enabled=False),
        power("external_ct_power", "External CT power", 0x026B, enabled=False),
        *phases(power, "external_ct_l{}_power", "External CT L{} power", 0x0268),
        power("inverter_power", "Inverter power", 0x027C),
        *phases(volts, "inverter_l{}_voltage", "Inverter L{} voltage", 0x0273),
        *phases(amps, "inverter_l{}_current", "Inverter L{} current", 0x0276),
        *phases(power, "inverter_l{}_power", "Inverter L{} power", 0x0279),
        power("ups_power", "UPS power", 0x0283, kind=Kind.U16),
        *phases(power, "ups_l{}_power", "UPS L{} power", 0x0280, kind=Kind.U16),
        power("load_power", "Load power", 0x028D, kind=Kind.U16),
        *phases(volts, "load_l{}_voltage", "Load L{} voltage", 0x0284),
        *phases(power, "load_l{}_power", "Load L{} power", 0x028A, kind=Kind.U16),
        hertz("load_frequency", "Load frequency", 0x028F, enabled=False),
        power("pv1_power", "PV1 power", 0x02A0, kind=Kind.U16),
        power("pv2_power", "PV2 power", 0x02A1, kind=Kind.U16),
        power("pv3_power", "PV3 power", 0x02A2, kind=Kind.U16, enabled=False),
        power("pv4_power", "PV4 power", 0x02A3, kind=Kind.U16, enabled=False),
        volts("pv1_voltage", "PV1 voltage", 0x02A4, enabled=False),
        amps("pv1_current", "PV1 current", 0x02A5, scale=0.1, kind=Kind.U16, enabled=False),
        volts("pv2_voltage", "PV2 voltage", 0x02A6, enabled=False),
        amps("pv2_current", "PV2 current", 0x02A7, scale=0.1, kind=Kind.U16, enabled=False),
        temperature("ac_temperature", "AC temperature", 0x021D),
        energy("today_battery_charge", "Today battery charge", 0x0202),
        energy("today_battery_discharge", "Today battery discharge", 0x0203),
        energy("total_battery_charge", "Total battery charge", 0x0204, 0x0205),
        energy("total_battery_discharge", "Total battery discharge", 0x0206, 0x0207),
        energy("today_grid_import", "Today grid import", 0x0208),
        energy("today_grid_export", "Today grid export", 0x0209),
        energy("total_grid_import", "Total grid import", 0x020A, 0x020B),
        energy("total_grid_export", "Total grid export", 0x020C, 0x020D),
        energy("today_load", "Today load consumption", 0x020E),
        energy("total_load", "Total load consumption", 0x020F, 0x0210),
        energy("today_production", "Today PV production", 0x0211),
        energy("total_production", "Total PV production", 0x0216, 0x0217),
        RegisterSensor(
            key="grid_power_factor",
            name="Grid power factor",
            registers=(0x026D,),
            kind=Kind.S16,
            scale=0.1,
            unit=PERCENTAGE,
            device_class=SensorDeviceClass.POWER_FACTOR,
            precision=1,
            enabled=False,
        ),
        power("generator_power", "Generator power", 0x029B, enabled=False),
        energy("today_generator_production", "Today generator production", 0x0218, enabled=False),
        energy(
            "total_generator_production",
            "Total generator production",
            0x0219,
            0x021A,
            enabled=False,
        ),
        hours("today_generator_runtime", "Today generator runtime", 0x021B, enabled=False),
        hours("total_generator_runtime", "Total generator runtime", 0x0200, 0x0201, enabled=False),
        *bms(0x00D2),
        rated(0x0014, 0x0015),
    ),
    # Deye's AC relay status word; bit 2 is the grid relay.
    flags=(RegisterFlag(key="grid_relay", name="Grid relay", register=0x0228, bit=2),),
    rated_power=(0x0014, 0x0015),
    controls=three_phase_controls(),
)

# High voltage models scale the time of use power (x10) and voltage (x0.1)
# differently, so they stay read only until one confirms the map.
THREE_PHASE_HV = replace(
    THREE_PHASE,
    codes=frozenset({0x0006}),
    controls=(),
    rated_power=(),
    sensors=tuple(s for s in THREE_PHASE.sensors if s.key != "rated_power"),
    support=Support.EXPERIMENTAL,
)


KNOWN_UNSUPPORTED = {
    0x0002: "String inverter",
    0x0200: "String inverter",
    0x0004: "Microinverter",
    0x0400: "Microinverter",
    0x0007: "HV three phase inverter",
    0x0600: "HV three phase inverter",
    0x0008: "HV three phase inverter",
    0x0601: "HV three phase inverter",
    0x0103: "Off grid inverter",
    0x0104: "Energy storage system",
}

FAMILIES = (SINGLE_PHASE, THREE_PHASE, THREE_PHASE_HV)


def family_for(device_type: int) -> Family:
    for family in FAMILIES:
        if device_type in family.codes:
            return family
    name = KNOWN_UNSUPPORTED.get(device_type, f"Unknown type {device_type:#06x}")
    return Family(
        key="unsupported",
        name=name,
        codes=frozenset({device_type}),
        support=Support.UNSUPPORTED,
        sensors=IDENTITY,
    )
