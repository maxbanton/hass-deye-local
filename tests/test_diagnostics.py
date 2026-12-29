"""Diagnostics tests."""

from __future__ import annotations

import pytest

from custom_components.deye_local.diagnostics import _name_shape

from .framework import PACKAGE
from .test_init import _setup, bluetooth_device, fake_transport  # noqa: F401

diagnostics_helper = pytest.importorskip(
    f"{PACKAGE}.components.diagnostics",
    reason="diagnostics test helper not available in this test framework release",
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    return


async def test_diagnostics_include_a_register_dump(hass, hass_client) -> None:
    entry = await _setup(hass)
    diagnostics = await diagnostics_helper.get_diagnostics_for_config_entry(
        hass, hass_client, entry
    )
    assert diagnostics["family"] == {
        "key": "single_phase_hybrid",
        "name": "Single phase hybrid",
        "support": "supported",
    }
    assert diagnostics["polled_registers"]["00B8"] == 86
    assert diagnostics["register_dump"]["0000"][0] == 3
    assert diagnostics["logger"]["handshake"] == "21511,21511"
    assert diagnostics["logger"]["source"] == "local"
    assert diagnostics["logger"]["layout"] == "0922"
    assert diagnostics["variants"] == []
    assert diagnostics["values"]["battery_soc"] == 86
    assert diagnostics["values"]["inverter_power"] == -41


async def test_diagnostics_redact_identifiers(hass, hass_client) -> None:
    entry = await _setup(hass)
    diagnostics = await diagnostics_helper.get_diagnostics_for_config_entry(
        hass, hass_client, entry
    )
    text = str(diagnostics)
    for secret in ("2600000001", "02:00:00:00:00:01", "D20000000001", "25000000E0000001"):
        assert secret not in text
    assert diagnostics["entry"]["data"]["serial"] == "**REDACTED**"
    assert diagnostics["register_dump"]["0000"][3:8] == ["**REDACTED**"] * 5
    assert diagnostics["register_dump"]["2730"][:8] == ["**REDACTED**"] * 8
    assert diagnostics["register_dump"]["2730"][8] == 537  # battery 1 voltage stays
    assert diagnostics["batteries"] == [
        {"slot": 1, "serial": "**REDACTED**"},
        {"slot": 2, "serial": "**REDACTED**"},
    ]


@pytest.mark.parametrize(
    ("name", "shape"),
    [("D20000000001", "D***********"), ("AP_3030303030", "AP_**********"), ("AP_", "AP_")],
)
def test_logger_name_keeps_only_its_start(name, shape) -> None:
    assert _name_shape(name) == shape
