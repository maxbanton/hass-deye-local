"""Setup, polling, unload and battery module tests."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.deye_local import async_remove_config_entry_device
from custom_components.deye_local.const import (
    CONF_COARSE,
    CONF_DEVICE_TYPE,
    CONF_KEEP_CONNECTED,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    CONF_VARIANTS,
    DOMAIN,
)
from custom_components.deye_local.models import Variant

from .common import ADDRESS, FakeTransport, service_info
from .framework import MockConfigEntry
from .snapshot import BATTERIES, SNAPSHOT, SNAPSHOT_10K, SNAPSHOT_SG06
from .three_phase_dumps import SG04LP3_10K_SOLAR_SELL_OFF, SG04LP3_10K_SOLAR_SELL_ON, SG05LP3_12K

BATTERY_1 = "25000000E0000001"
BATTERY_2 = "25000000E0000002"
SLOT_1 = range(0x2730, 0x2756)
SLOT_2 = range(0x2756, 0x277C)

SOC = "sensor.deye_single_phase_hybrid_battery_soc"
STATE = "sensor.deye_single_phase_hybrid_device_state"
FAULT = "sensor.deye_single_phase_hybrid_fault"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    return


@pytest.fixture(autouse=True)
def bluetooth_device(enable_bluetooth):
    info = service_info()
    with (
        patch(
            "custom_components.deye_local.bluetooth.async_ble_device_from_address",
            return_value=info.device,
        ),
        patch(
            "custom_components.deye_local.coordinator.bluetooth.async_last_service_info",
            return_value=info,
        ),
    ):
        yield info


@pytest.fixture(autouse=True)
def fake_transport():
    FakeTransport.instances.clear()
    with patch("custom_components.deye_local.coordinator.DeyeTransport", FakeTransport):
        yield


def transport() -> FakeTransport:
    return FakeTransport.instances[-1]


async def _setup(
    hass: HomeAssistant, device_type: int = 3, options: dict | None = None
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: device_type, CONF_SERIAL: "2600000001"},
        options=options or {},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_reads_the_mapped_registers(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(SOC).state == "86"
    assert hass.states.get(STATE).state == "normal"
    assert hass.states.get(FAULT).state == "OK"
    device_type = hass.states.get("sensor.deye_single_phase_hybrid_device_type")
    assert device_type.state == "Single phase hybrid"
    assert device_type.attributes["code"] == "0x0003"
    assert all(count <= 16 for _, count in transport().reads)


async def test_default_releases_the_logger_between_polls(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    assert entry.runtime_data.update_interval.total_seconds() == 30
    fake = transport()
    assert not fake.connected
    await entry.runtime_data.async_refresh()
    assert (fake.connects, fake.disconnects) == (2, 2)
    assert hass.states.get(SOC).state == "86"


async def test_persistent_mode_keeps_one_session(hass: HomeAssistant) -> None:
    entry = await _setup(hass, options={CONF_KEEP_CONNECTED: True})
    await entry.runtime_data.async_refresh()
    assert (transport().connects, transport().disconnects) == (1, 0)


@pytest.mark.parametrize(
    ("stored", "migrated"),
    [
        ({}, {}),
        ({CONF_SCAN_INTERVAL: 10, CONF_KEEP_CONNECTED: True}, {}),
        ({CONF_SCAN_INTERVAL: 10, CONF_KEEP_CONNECTED: False}, {}),
        ({CONF_SCAN_INTERVAL: 120, CONF_KEEP_CONNECTED: True}, {CONF_SCAN_INTERVAL: 120}),
    ],
)
async def test_migration_moves_entries_to_per_poll_mode(
    hass: HomeAssistant, stored: dict, migrated: dict
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"},
        options=stored,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 2
    assert dict(entry.options) == migrated
    assert not entry.runtime_data.keep_connected


async def test_signal_strength_reports_the_link(hass: HomeAssistant) -> None:
    await _setup(hass)
    state = hass.states.get("sensor.deye_single_phase_hybrid_signal_strength")
    assert state.state == "-60"
    assert state.attributes["unit_of_measurement"] == "dBm"
    assert state.attributes["source"] == "local"


async def test_logger_out_of_range_retries_setup(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.deye_local.bluetooth.async_ble_device_from_address",
        return_value=None,
    ):
        entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_one_failed_poll_keeps_the_last_values(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    transport().fail = True
    await coordinator.async_refresh()
    assert hass.states.get(SOC).state == "86"
    assert transport().disconnects == 1


async def test_values_go_unavailable_after_the_stale_timeout(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    transport().fail = True
    with patch(
        "custom_components.deye_local.coordinator.time.monotonic",
        return_value=coordinator._last_success + 61,
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get(SOC).state == STATE_UNAVAILABLE


@pytest.mark.parametrize("device_type", [0x0005, 0x0006])
async def test_mapped_families_raise_no_repair_issue(hass: HomeAssistant, device_type: int) -> None:
    entry = await _setup(hass, device_type=device_type)
    issue_id = f"model_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # One left by an earlier version goes away on the next start.
    await hass.config_entries.async_unload(entry.entry_id)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="experimental",
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_unsupported_family_exposes_identity_only(hass: HomeAssistant) -> None:
    entry = await _setup(hass, device_type=0x0004)
    assert entry.state is ConfigEntryState.LOADED
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"model_{entry.entry_id}")
    assert issue.translation_key == "unsupported"
    assert transport().reads == [(0, 3)]


async def test_unload_releases_the_logger(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not transport().connected


def _devices(hass: HomeAssistant) -> list[dr.DeviceEntry]:
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


def _battery_devices(hass: HomeAssistant) -> dict[str, dr.DeviceEntry]:
    return {
        device.serial_number: device
        for device in _devices(hass)
        if device.model == "Battery module"
    }


def _inverter_device(hass: HomeAssistant) -> dr.DeviceEntry:
    return next(device for device in _devices(hass) if (DOMAIN, "2600000001") in device.identifiers)


async def _rescan(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.runtime_data._last_battery_scan = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_battery_modules_become_devices(hass: HomeAssistant) -> None:
    await _setup(hass)
    inverter = _inverter_device(hass)
    devices = _battery_devices(hass)
    assert set(devices) == {BATTERY_1, BATTERY_2}
    assert all(device.via_device_id == inverter.id for device in devices.values())
    assert hass.states.get("sensor.deye_single_phase_hybrid_battery_soc") is not None

    assert hass.states.get("sensor.deye_battery_1_soc").state == "87.6"
    assert hass.states.get("sensor.deye_battery_1_current").state == "-4.0"
    assert hass.states.get("sensor.deye_battery_1_cell_voltage_difference").state == "4"
    assert hass.states.get("sensor.deye_battery_2_soc").state == "90.5"
    assert hass.states.get("sensor.deye_battery_2_cycles").state == "3"


async def test_battery_added_later_appears_without_reload(hass: HomeAssistant) -> None:
    with patch.object(FakeTransport, "__init__", _one_battery):
        entry = await _setup(hass)
    assert set(_battery_devices(hass)) == {BATTERY_1}
    assert hass.states.get("sensor.deye_battery_2_soc") is None

    transport().registers.update({a: BATTERIES[a] for a in SLOT_2})
    await _rescan(hass, entry)
    assert set(_battery_devices(hass)) == {BATTERY_1, BATTERY_2}
    assert hass.states.get("sensor.deye_battery_2_soc").state == "90.5"


async def test_removed_battery_goes_unavailable_and_can_be_deleted(
    hass: HomeAssistant,
) -> None:
    entry = await _setup(hass)
    for address in SLOT_1:
        transport().registers[address] = 0
    await _rescan(hass, entry)

    assert hass.states.get("sensor.deye_battery_1_soc").state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.deye_battery_2_soc").state == "90.5"
    devices = _battery_devices(hass)
    assert await async_remove_config_entry_device(hass, entry, devices[BATTERY_1])
    assert not await async_remove_config_entry_device(hass, entry, devices[BATTERY_2])
    inverter = _inverter_device(hass)
    assert not await async_remove_config_entry_device(hass, entry, inverter)


async def test_module_moving_slots_keeps_its_entities(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    fake = transport()
    for offset in range(0x26):
        fake.registers[0x2730 + offset] = BATTERIES[0x2756 + offset]
        fake.registers[0x2756 + offset] = BATTERIES[0x2730 + offset]
    await _rescan(hass, entry)
    assert entry.runtime_data.battery_slots == {BATTERY_2: 0, BATTERY_1: 1}
    # Entity ids follow the serial, not the slot.
    assert hass.states.get("sensor.deye_battery_2_soc").state == "90.5"
    assert hass.states.get("sensor.deye_battery_1_soc").state == "87.6"


async def test_inverter_without_battery_registers(hass: HomeAssistant) -> None:
    with patch.object(FakeTransport, "__init__", _no_battery_area):
        entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert _battery_devices(hass) == {}
    reads = len(transport().reads)
    await _rescan(hass, entry)
    assert not any(start >= 0x2700 for start, _ in transport().reads[reads:])


_original_init = FakeTransport.__init__


def _no_battery_area(self, device, registers=None):
    _original_init(self, device, registers)
    self.unavailable_from = 0x2700


def _one_battery(self, device, registers=None):
    _original_init(self, device, registers)
    for address in SLOT_2:
        self.registers[address] = 0


async def test_transient_error_while_scanning_keeps_modules(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    fake = transport()
    fake.busy_from = 0x2700
    await _rescan(hass, entry)
    assert entry.runtime_data._scan_batteries
    fake.busy_from = None
    await _rescan(hass, entry)
    assert set(entry.runtime_data.battery_slots) == {BATTERY_1, BATTERY_2}


async def test_removed_module_reported_missing_does_not_fail_the_poll(
    hass: HomeAssistant,
) -> None:
    entry = await _setup(hass)
    transport().unavailable_blocks = {0x2730}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert hass.states.get(SOC).state == "86"
    assert hass.states.get("sensor.deye_battery_1_soc").state == STATE_UNAVAILABLE

    await entry.runtime_data.async_refresh()  # the removal triggers a rescan
    await hass.async_block_till_done()
    assert entry.runtime_data.battery_slots == {BATTERY_2: 1}
    assert entry.runtime_data._scan_batteries
    assert hass.states.get("sensor.deye_battery_2_soc").state == "90.5"


async def test_placeholder_and_duplicate_serials_are_ignored(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    fake = transport()
    for offset in range(8):
        fake.registers[0x277C + offset] = BATTERIES[0x2756 + offset]  # slot 3 copies slot 2
        fake.registers[0x27A2 + offset] = 0x3030  # slot 4 reads "0000..."
    await _rescan(hass, entry)
    assert entry.runtime_data.battery_slots == {BATTERY_1: 0, BATTERY_2: 1}


async def test_stale_window_covers_long_poll_intervals(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"},
        options={CONF_SCAN_INTERVAL: 120},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    transport().fail = True
    with patch(
        "custom_components.deye_local.coordinator.time.monotonic",
        return_value=coordinator._last_success + 130,
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get(SOC).state == "86"


async def test_diagnostics_sweep_in_per_poll_mode_releases_the_logger(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"},
        options={CONF_KEEP_CONNECTED: False},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    dump, _ = await asyncio.gather(coordinator.async_dump(), coordinator.async_refresh())
    assert not any(isinstance(v, str) for v in dump.values())
    assert not transport().connected


async def test_unload_closes_the_transport(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    fake = transport()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert fake.closed


async def test_failed_first_poll_releases_the_logger(hass: HomeAssistant) -> None:
    class Unreachable(FakeTransport):
        def __init__(self, device, registers=None) -> None:
            super().__init__(device, registers)
            self.fail = True

    with patch("custom_components.deye_local.coordinator.DeyeTransport", Unreachable):
        entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert transport().closed


async def test_advertisements_update_the_route(hass: HomeAssistant) -> None:
    from homeassistant.components import bluetooth
    from homeassistant.components.bluetooth import BluetoothChange

    callbacks = []
    register = bluetooth.async_register_callback

    def capture(hass_, callback, matcher, mode):
        callbacks.append(callback)
        return register(hass_, callback, matcher, mode)

    with patch("custom_components.deye_local.bluetooth.async_register_callback", capture):
        entry = await _setup(hass)
    info = service_info()
    callbacks[0](info, BluetoothChange.ADVERTISEMENT)
    assert transport().device is info.device
    assert entry.runtime_data.rssi == -60


async def test_entry_from_a_newer_version_is_not_loaded(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"},
        version=2,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_changed_options_apply_at_once(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: 60})
    await hass.async_block_till_done()
    assert entry.runtime_data.update_interval.total_seconds() == 60


async def test_removing_the_entry_clears_its_issue(hass: HomeAssistant) -> None:
    entry = await _setup(hass, device_type=0x0004)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"model_{entry.entry_id}") is not None
    await hass.config_entries.async_remove(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, f"model_{entry.entry_id}") is None


def _ten_kw(self, device, registers=None):
    _original_init(self, device, registers)
    self.registers.update(SNAPSHOT_10K)


GRID = "sensor.deye_single_phase_hybrid_grid_power"


async def test_coarse_units_are_detected_and_kept(hass: HomeAssistant) -> None:
    with patch.object(FakeTransport, "__init__", _ten_kw):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        assert hass.states.get(GRID).state == "385"
        for _ in range(2):
            await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(GRID).state == "3850"
        assert entry.data[CONF_VARIANTS] == ["battery_current", "power"]
        # Saving the units does not reload the entry.
        assert entry.runtime_data is coordinator

        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(GRID).state == "3850"
    assert hass.states.get("sensor.deye_single_phase_hybrid_pv3_power") is not None


DC_TEMPERATURE = "sensor.deye_single_phase_hybrid_dc_temperature"


def _sg06(self, device, registers=None):
    _original_init(self, device, registers)
    self.registers.update(SNAPSHOT_SG06)


async def test_dc_temperature_without_the_offset(hass: HomeAssistant) -> None:
    with patch.object(FakeTransport, "__init__", _sg06):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        for _ in range(2):
            await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(DC_TEMPERATURE).state == "49.5"
        assert entry.data[CONF_VARIANTS] == ["dc_temperature"]
        # Versions up to 0.7.1 fail to load a name they do not know from here.
        assert CONF_COARSE not in entry.data

        # Hot enough to be nearer AC temperature with the offset.
        transport().registers[0x005A] = 950
        for _ in range(4):
            await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(DC_TEMPERATURE).state == "95.0"

        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(DC_TEMPERATURE).state == "49.5"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({CONF_COARSE: ["power"]}, {Variant.POWER}),
        ({CONF_COARSE: ["power"], CONF_VARIANTS: []}, set()),
        ({CONF_VARIANTS: ["dc_temperature", "from_a_newer_version"]}, {Variant.DC_TEMPERATURE}),
    ],
)
async def test_stored_variants_from_other_versions(hass: HomeAssistant, stored, expected) -> None:
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **stored})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.variants == expected


async def test_units_change_only_after_agreeing_polls(hass: HomeAssistant) -> None:
    with patch.object(FakeTransport, "__init__", _ten_kw):
        entry = await _setup(hass)
    coordinator = entry.runtime_data
    fake = transport()
    await coordinator.async_refresh()
    # A snapshot that reads as documented units breaks the run.
    fake.registers.update({0x00A9: 300, 0x00AF: 1500, 0x00B2: 1800})
    await coordinator.async_refresh()
    fake.registers.update(SNAPSHOT_10K)
    await coordinator.async_refresh()
    assert coordinator.variants == {Variant.BATTERY_CURRENT}
    for _ in range(2):
        await coordinator.async_refresh()
    assert coordinator.variants == {Variant.BATTERY_CURRENT, Variant.POWER}

    for _ in range(3):
        fake.registers.update({0x00A9: 300, 0x00AF: 1500, 0x00B2: 1800})
        await coordinator.async_refresh()
    assert coordinator.variants == {Variant.BATTERY_CURRENT}
    assert entry.data[CONF_VARIANTS] == ["battery_current"]


async def test_pv3_is_left_out_on_two_string_units(hass: HomeAssistant) -> None:
    await _setup(hass)
    assert hass.states.get("sensor.deye_single_phase_hybrid_pv2_power") is not None
    assert hass.states.get("sensor.deye_single_phase_hybrid_pv3_power") is None


async def test_three_phase_grid_relay_and_rated_power(hass: HomeAssistant) -> None:
    from .snapshot import SETTINGS

    with (
        patch.dict(SETTINGS, {0x0014: 54464, 0x0015: 1}),
        patch.dict(SNAPSHOT, {0x0228: 5}),
    ):
        entry = await _setup(hass, device_type=5)
    three = "deye_three_phase_hybrid"
    assert hass.states.get(f"binary_sensor.{three}_grid_relay").state == "on"
    assert hass.states.get(f"sensor.{three}_rated_power").state == "12000.0"
    coordinator = entry.runtime_data
    coordinator.async_set_updated_data({**coordinator.data, 0x0228: 1})
    await hass.async_block_till_done()
    assert hass.states.get(f"binary_sensor.{three}_grid_relay").state == "off"
    coordinator.async_set_updated_data({})
    await hass.async_block_till_done()
    assert hass.states.get(f"binary_sensor.{three}_grid_relay").state == STATE_UNAVAILABLE


async def test_single_phase_grid_relay_and_rated_power(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    one = "deye_single_phase_hybrid"
    assert hass.states.get(f"binary_sensor.{one}_grid_relay").state == "on"
    assert hass.states.get(f"sensor.{one}_rated_power").state == "6000.0"
    # Read during a grid outage on the same inverter.
    coordinator = entry.runtime_data
    coordinator.async_set_updated_data({**coordinator.data, 0x00C2: 0})
    await hass.async_block_till_done()
    assert hass.states.get(f"binary_sensor.{one}_grid_relay").state == "off"


THREE = "sensor.deye_three_phase_hybrid"
THREE_PHASE_SPLITS = {
    "grid_power": "grid_l{}_power",
    "external_ct_power": "external_ct_l{}_power",
    "inverter_power": "inverter_l{}_power",
    "ups_power": "ups_l{}_power",
    "load_power": "load_l{}_power",
}


async def _setup_three_phase(hass: HomeAssistant, registers: dict[int, int]) -> MockConfigEntry:
    """Set up a three phase hybrid on a dump, with its disabled totals enabled."""
    registry = er.async_get(hass)
    for key in ("grid_l1_power", "grid_l2_power", "grid_l3_power", "external_ct_power"):
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"2600000001_{key}",
            suggested_object_id=f"deye_three_phase_hybrid_{key}",
        )
    with patch(
        "custom_components.deye_local.coordinator.DeyeTransport",
        lambda device: FakeTransport(device, registers),
    ):
        return await _setup(hass, device_type=5)


def _watts(hass: HomeAssistant, key: str) -> float:
    return float(hass.states.get(f"{THREE}_{key}").state)


@pytest.mark.parametrize(
    "registers,expected",
    [
        (
            SG04LP3_10K_SOLAR_SELL_OFF,
            {"grid_power": 12, "inverter_power": 1664, "load_power": 1669},
        ),
        (SG04LP3_10K_SOLAR_SELL_ON, {"grid_power": 12, "inverter_power": 3833, "load_power": 3847}),
        (SG05LP3_12K, {"external_ct_power": 2766, "inverter_power": -106, "ups_power": 2648}),
    ],
    ids=["10k-solar-sell-off", "10k-solar-sell-on", "12k"],
)
async def test_three_phase_dumps_add_up(hass: HomeAssistant, registers, expected) -> None:
    await _setup_three_phase(hass, registers)
    for key, watts in expected.items():
        assert _watts(hass, key) == watts, key
    for total, phase in THREE_PHASE_SPLITS.items():
        assert _watts(hass, total) == sum(_watts(hass, phase.format(n)) for n in (1, 2, 3)), total


async def test_three_phase_totals_never_read_the_high_words(hass: HomeAssistant) -> None:
    # External CT power near 0 W from issue #11: the stale high words would have read
    # +65,503 W and -65,522 W.
    registers = {**SG05LP3_12K, 0x026B: 0xFFDF, 0x02C4: 0x0000, 0x0271: 0x000E, 0x02B2: 0xFFFF}
    await _setup_three_phase(hass, registers)
    assert _watts(hass, "external_ct_power") == -33
    assert _watts(hass, "grid_power") == 14
    # Load and generator high words still arrive inside the reads of their neighbours.
    assert all(start + count <= 0x02AF for start, count in transport().reads if start < 0x2700)


@pytest.mark.parametrize(("device_type", "kept"), [(5, False), (3, True)])
async def test_dc_temperature_left_by_an_older_version(
    hass: HomeAssistant, device_type: int, kept: bool
) -> None:
    # Three phase hybrids hold a fixed 25.0 °C in the DC temperature register.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: device_type, CONF_SERIAL: "2600000001"},
        minor_version=2,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity_ids = {
        key: registry.async_get_or_create(
            "sensor", DOMAIN, f"2600000001_{key}", config_entry=entry
        ).entity_id
        for key in ("dc_temperature", "ac_temperature")
    }
    # The platform creates a removed entity again, so watch the removals.
    removed: list[str] = []

    @callback
    def _on_update(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] == "remove":
            removed.append(event.data["entity_id"])

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_update)

    registers = SG05LP3_12K if device_type == 5 else None
    with patch(
        "custom_components.deye_local.coordinator.DeyeTransport",
        lambda device: FakeTransport(device, registers),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert removed == ([] if kept else [entity_ids["dc_temperature"]])
    dc = registry.async_get_entity_id("sensor", DOMAIN, "2600000001_dc_temperature")
    assert (dc is not None) is kept
