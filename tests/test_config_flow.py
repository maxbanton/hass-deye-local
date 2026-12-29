"""Config and options flow tests."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.deye_local.config_flow import Identity, _is_logger
from custom_components.deye_local.const import (
    CONF_DEVICE_TYPE,
    CONF_KEEP_CONNECTED,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    DOMAIN,
)
from custom_components.deye_local.tcp import TcpTransport
from custom_components.deye_local.transport import TransportError

from .common import ADDRESS, NAME, service_info
from .framework import MockConfigEntry

IDENTIFY = "custom_components.deye_local.config_flow.async_identify"
DISCOVERED = "custom_components.deye_local.config_flow.bluetooth.async_discovered_service_info"
SINGLE_PHASE = Identity(device_type=0x0003, serial="2600000001")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations, enable_bluetooth):
    return


@pytest.fixture(autouse=True)
def no_setup():
    with patch("custom_components.deye_local.async_setup_entry", return_value=True):
        yield


async def _choose(hass: HomeAssistant, option: str, entry: MockConfigEntry | None = None):
    """Start adding an inverter, or reconfiguring an entry, and pick how to connect."""
    if entry is None:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    else:
        result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["pick_logger", "tcp"]
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": option}
    )


async def _discover(hass: HomeAssistant, info=None, identify=None):
    """Run discovery up to the step after the user agrees to connect."""
    identify = identify or AsyncMock(return_value=SINGLE_PHASE)
    with patch(IDENTIFY, identify):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=info or service_info()
        )
        assert result["step_id"] == "bluetooth_confirm"
        identify.assert_not_awaited()
        return await hass.config_entries.flow.async_configure(result["flow_id"], {})


async def test_discovery_does_not_connect_before_confirmation(hass: HomeAssistant) -> None:
    identify = AsyncMock(return_value=SINGLE_PHASE)
    with patch(IDENTIFY, identify):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=service_info()
        )
    assert result["step_id"] == "bluetooth_confirm"
    identify.assert_not_awaited()


async def test_bluetooth_discovery_creates_an_entry(hass: HomeAssistant) -> None:
    result = await _discover(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    placeholders = result["description_placeholders"]
    assert placeholders["model"] == "Single phase hybrid"
    assert placeholders["serial"] == "2600000001"
    assert placeholders["support"] == "Supported."

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Deye Single phase hybrid"
    assert result["data"] == {
        CONF_ADDRESS: ADDRESS,
        CONF_DEVICE_TYPE: 3,
        CONF_SERIAL: "2600000001",
    }
    assert result["result"].unique_id == ADDRESS


async def test_experimental_family_is_flagged(hass: HomeAssistant) -> None:
    result = await _discover(hass, identify=AsyncMock(return_value=Identity(0x0006, "X")))
    assert result["description_placeholders"]["support"].startswith("Experimental")


async def test_unreachable_logger_offers_a_retry(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.deye_local")
    result = await _discover(hass, identify=AsyncMock(side_effect=TransportError("timeout")))
    assert result["step_id"] == "identify"
    assert result["errors"] == {"base": "cannot_connect"}
    assert f"Could not identify the inverter behind {ADDRESS}: timeout" in caplog.text

    with patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "confirm"


async def test_discovery_of_a_configured_logger_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_flow_without_loggers_explains_what_is_needed(
    hass: HomeAssistant,
) -> None:
    with patch(DISCOVERED, return_value=[]):
        result = await _choose(hass, "pick_logger")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_flow_picks_a_discovered_logger(hass: HomeAssistant) -> None:
    with patch(DISCOVERED, return_value=[service_info()]):
        result = await _choose(hass, "pick_logger")
    assert result["step_id"] == "pick_logger"
    with patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: ADDRESS}
        )
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["logger"] == NAME


async def test_options_flow_enforces_the_minimum_interval(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"

    with pytest.raises(Exception):  # noqa: B017
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: 5}
        )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 30, CONF_KEEP_CONNECTED: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 30, CONF_KEEP_CONNECTED: False}


async def test_logger_without_a_name_gets_a_readable_label(hass: HomeAssistant) -> None:
    # Passive scanners never see the scan response that carries the logger's name.
    result = await _discover(hass, info=service_info(name=ADDRESS))
    assert result["description_placeholders"]["logger"] == f"Deye data logger {ADDRESS}"


async def test_identify_reads_the_model_and_serial_and_lets_go() -> None:
    from custom_components.deye_local.config_flow import async_identify

    from .common import FakeTransport, service_info
    from .snapshot import SERIAL_WORDS

    class Logger(FakeTransport):
        def __init__(self, device) -> None:
            super().__init__(device)
            self.registers.update(zip(range(3, 8), SERIAL_WORDS, strict=True))

    FakeTransport.instances.clear()
    identity = await async_identify(Logger(service_info().device))
    assert identity.device_type == 3
    assert identity.serial == "2600000001"
    assert not FakeTransport.instances[-1].connected


@pytest.mark.parametrize(
    "name,manufacturer_data,expected",
    [
        ("AP_9876543210", {0x3030: b"\x30"}, True),
        ("AP_1234567890", {0x3030: b"\x30"}, True),
        ("AP_9876543210", {}, False),
        ("AP_9876543210", {0x3030: b"\x31"}, False),
        ("AP_9876543210", {0x3031: b"\x30"}, False),
        ("AP_123", {0x3030: b"\x30"}, False),
        ("AP_123456789A", {0x3030: b"\x30"}, False),
        ("OTHER_DEVICE", {0x3030: b"\x30"}, False),
        ("AP_12345678901", {0x3030: b"\x30"}, False),
        ("AP_１２３４５６７８９０", {0x3030: b"\x30"}, False),
    ],
)
def test_ap_logger_advertisement(name, manufacturer_data, expected) -> None:
    info = service_info(
        name=name,
        service_uuids=[],
        manufacturer_data=manufacturer_data,
    )
    assert _is_logger(info) is expected


def test_0922_advertisement() -> None:
    assert _is_logger(service_info())


async def test_user_flow_discovers_ap_logger(
    hass: HomeAssistant,
) -> None:
    info = service_info(
        name="AP_9876543210",
        service_uuids=[],
        manufacturer_data={0x3030: b"\x30"},
    )

    with patch(DISCOVERED, return_value=[info]):
        result = await _choose(hass, "pick_logger")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_logger"

    with patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: ADDRESS}
        )

    assert result["step_id"] == "confirm"


async def test_bluetooth_discovery_of_ap_logger(
    hass: HomeAssistant,
) -> None:
    info = service_info(
        name="AP_9876543210",
        service_uuids=[],
        manufacturer_data={0x3030: b"\x30"},
    )

    result = await _discover(hass, info=info)

    assert result["step_id"] == "confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ADDRESS


async def test_bluetooth_discovery_rejects_unrelated_device(
    hass: HomeAssistant,
) -> None:
    info = service_info(
        name="AP_9876543210",
        service_uuids=[],
        manufacturer_data={0x3030: b"\x31"},
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=info,
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


TCP = {CONF_HOST: "192.0.2.10", CONF_PORT: 502}
BLUETOOTH_DATA = {CONF_ADDRESS: ADDRESS, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"}
TCP_DATA = {**TCP, CONF_DEVICE_TYPE: 3, CONF_SERIAL: "2600000001"}


def _add_entry(hass: HomeAssistant, data: dict, unique_id: str, **kwargs) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=unique_id, data=data, minor_version=2, **kwargs
    )
    entry.add_to_hass(hass)
    return entry


async def test_tcp_flow_creates_an_entry(hass: HomeAssistant) -> None:
    result = await _choose(hass, "tcp")
    assert result["step_id"] == "tcp"
    assert not result["errors"]
    identify = AsyncMock(return_value=SINGLE_PHASE)
    with patch(IDENTIFY, identify):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: " 192.0.2.10 ", CONF_PORT: 502}
        )
    assert isinstance(identify.await_args.args[0], TcpTransport)
    assert result["step_id"] == "tcp_confirm"
    assert result["description_placeholders"]["logger"] == "192.0.2.10"
    assert result["description_placeholders"]["model"] == "Single phase hybrid"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == TCP_DATA
    assert result["result"].unique_id == "2600000001"


async def test_tcp_flow_recovers_from_an_unreachable_logger(hass: HomeAssistant) -> None:
    result = await _choose(hass, "tcp")
    with patch(IDENTIFY, AsyncMock(side_effect=TransportError("refused"))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["step_id"] == "tcp"
    assert result["errors"] == {"base": "cannot_connect"}
    with patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["step_id"] == "tcp_confirm"


async def test_tcp_flow_without_a_serial_has_no_unique_id(hass: HomeAssistant) -> None:
    result = await _choose(hass, "tcp")
    with patch(IDENTIFY, AsyncMock(return_value=Identity(device_type=3, serial=""))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["description_placeholders"]["serial"] == "unknown"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None


async def test_tcp_flow_aborts_for_a_configured_address(hass: HomeAssistant) -> None:
    _add_entry(hass, TCP_DATA, "2600000001")
    result = await _choose(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_tcp_flow_aborts_for_an_inverter_set_up_over_bluetooth(hass: HomeAssistant) -> None:
    _add_entry(hass, BLUETOOTH_DATA, ADDRESS)
    result = await _choose(hass, "tcp")
    with patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "inverter_configured"


async def test_discovery_aborts_for_an_inverter_set_up_over_tcp(hass: HomeAssistant) -> None:
    _add_entry(hass, TCP_DATA, "2600000001")
    result = await _discover(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "inverter_configured"


async def test_reconfigure_switches_from_bluetooth_to_tcp(hass: HomeAssistant) -> None:
    entry = _add_entry(hass, {**BLUETOOTH_DATA, "variants": ["x"]}, ADDRESS)
    result = await _choose(hass, "tcp", entry)
    with (
        patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {**BLUETOOTH_DATA, **TCP, "variants": ["x"]}
    assert entry.unique_id == ADDRESS
    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.parametrize(
    ("data", "unique_id"),
    [(TCP_DATA, "2600000001"), ({**BLUETOOTH_DATA, **TCP}, ADDRESS)],
)
async def test_reconfigure_switches_from_tcp_to_bluetooth(
    hass: HomeAssistant, data: dict, unique_id: str
) -> None:
    entry = _add_entry(hass, data, unique_id)
    with patch(DISCOVERED, return_value=[service_info()]):
        result = await _choose(hass, "pick_logger", entry)
    assert result["step_id"] == "pick_logger"
    with (
        patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: ADDRESS}
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == BLUETOOTH_DATA
    assert entry.unique_id == ADDRESS


async def test_reconfigure_does_not_offer_the_logger_in_use(hass: HomeAssistant) -> None:
    entry = _add_entry(hass, BLUETOOTH_DATA, ADDRESS)
    with patch(DISCOVERED, return_value=[service_info()]):
        result = await _choose(hass, "pick_logger", entry)
    assert result["reason"] == "no_devices_found"


async def test_reconfigure_changes_the_address(hass: HomeAssistant) -> None:
    entry = _add_entry(hass, TCP_DATA, "2600000001")
    result = await _choose(hass, "tcp", entry)
    suggested = {
        key.schema: key.description["suggested_value"] for key in result["data_schema"].schema
    }
    assert suggested == TCP
    with (
        patch(IDENTIFY, AsyncMock(return_value=SINGLE_PHASE)),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "logger.lan", CONF_PORT: 1502}
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {**TCP_DATA, CONF_HOST: "logger.lan", CONF_PORT: 1502}


async def test_reconfigure_refuses_another_inverter(hass: HomeAssistant) -> None:
    entry = _add_entry(hass, BLUETOOTH_DATA, ADDRESS)
    result = await _choose(hass, "tcp", entry)
    with patch(IDENTIFY, AsyncMock(return_value=Identity(3, "2999999999"))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TCP)
    assert result["reason"] == "wrong_inverter"
    assert entry.data == BLUETOOTH_DATA


async def test_tcp_options_leave_out_the_bluetooth_session(hass: HomeAssistant) -> None:
    entry = _add_entry(hass, TCP_DATA, "2600000001", options={CONF_KEEP_CONNECTED: True})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "tcp"
    (interval,) = result["data_schema"].schema
    assert (interval, interval.default()) == (CONF_SCAN_INTERVAL, 10)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 20}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 20}
