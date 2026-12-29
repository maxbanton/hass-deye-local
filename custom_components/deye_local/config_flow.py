"""Config flow for Deye Local."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import voluptuous as vol
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import config_validation as cv

from .ble import BluetoothTransport
from .const import (
    AP_MANUFACTURER_DATA,
    AP_MANUFACTURER_ID,
    CONF_DEVICE_TYPE,
    CONF_KEEP_CONNECTED,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TCP_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    SERVICE_UUID,
)
from .modbus import decode_ascii
from .models import IDENTITY_BLOCK, REG_DEVICE_TYPE, REG_SERIAL, Support, family_for
from .tcp import TcpTransport
from .transport import Transport, TransportError

_LOGGER = logging.getLogger(__name__)


@dataclass
class Identity:
    device_type: int
    serial: str


async def async_identify(transport: Transport) -> Identity:
    try:
        await transport.async_connect()
        words = await transport.async_read(*IDENTITY_BLOCK)
    finally:
        await transport.async_disconnect()
    start, count = IDENTITY_BLOCK
    regs = dict(zip(range(start, start + count), words, strict=True))
    return Identity(
        device_type=regs[REG_DEVICE_TYPE],
        serial=decode_ascii([regs[r] for r in REG_SERIAL]),
    )


TCP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
    }
)

SUPPORT_TEXT = {
    Support.SUPPORTED: "Supported.",
    Support.EXPERIMENTAL: (
        "Experimental: the register map for this family is not yet confirmed on real "
        "hardware. Please report any value or setting that looks wrong."
    ),
    Support.UNSUPPORTED: (
        "Not supported yet. The device is added with its identity only, so you can "
        "download diagnostics (they include a register dump) and open an issue to get "
        "this model added."
    ),
}


def _is_logger(info: BluetoothServiceInfoBleak) -> bool:
    """Service 0922, or an AP_ name with 10 digits and the AP_ manufacturer data."""
    if SERVICE_UUID in info.service_uuids:
        return True

    name = info.name or ""
    serial = name[3:]

    return (
        name.startswith("AP_")
        and len(serial) == 10
        and serial.isascii()
        and serial.isdigit()
        and info.manufacturer_data.get(AP_MANUFACTURER_ID) == AP_MANUFACTURER_DATA
    )


def _display_name(info: BluetoothServiceInfoBleak) -> str:
    """The logger advertises its serial as its name, but only in scan responses."""
    if info.name and info.name.replace("-", ":").upper() != info.address.upper():
        return info.name
    return f"Deye data logger {info.address}"


class DeyeLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a Deye inverter through its data logger."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._info: BluetoothServiceInfoBleak | None = None
        self._identity: Identity | None = None
        self._candidates: dict[str, BluetoothServiceInfoBleak] = {}
        # What the entry stores to reach the logger, and how forms call it.
        self._connection: dict[str, Any] = {}
        self._logger_name = ""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return DeyeLocalOptionsFlow()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        if not _is_logger(discovery_info):
            return self.async_abort(reason="no_devices_found")

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._use_bluetooth(discovery_info)
        self.context["title_placeholders"] = {"name": self._logger_name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before connecting: the logger has a single connection slot."""
        if user_input is not None:
            return await self.async_step_identify()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"logger": self._logger_name},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["pick_logger", "tcp"])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change how an inverter is reached, keeping its entities and their history."""
        return self.async_show_menu(step_id="reconfigure", menu_options=["pick_logger", "tcp"])

    async def async_step_pick_logger(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._use_bluetooth(self._candidates[user_input[CONF_ADDRESS]])
            if self.source != SOURCE_RECONFIGURE:
                await self.async_set_unique_id(
                    self._connection[CONF_ADDRESS], raise_on_progress=False
                )
                self._abort_if_unique_id_configured()
            return await self.async_step_identify()

        configured = self._async_current_ids(include_ignore=False)
        if self.source == SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
            if CONF_HOST in entry.data:
                configured.discard(entry.unique_id)
        self._candidates = {
            info.address: info
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if _is_logger(info) and info.address not in configured
        }
        if not self._candidates:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="pick_logger",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {
                            address: f"{_display_name(info)} ({info.rssi} dBm)"
                            for address, info in self._candidates.items()
                        }
                    )
                }
            ),
        )

    def _use_bluetooth(self, info: BluetoothServiceInfoBleak) -> None:
        self._info = info
        self._connection = {CONF_ADDRESS: info.address}
        self._logger_name = _display_name(info)

    async def async_step_identify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Read the inverter behind the logger; offer a retry if it cannot be reached."""
        assert self._info is not None
        try:
            self._identity = await async_identify(BluetoothTransport(self._info.device))
        except TransportError as err:
            _LOGGER.debug("Could not identify the inverter behind %s: %s", self._info.address, err)
            return self.async_show_form(
                step_id="identify",
                errors={"base": "cannot_connect"},
                description_placeholders={"logger": self._logger_name},
            )
        if self.source == SOURCE_RECONFIGURE:
            return self._async_change_connection()
        self._abort_if_inverter_configured()
        return await self.async_step_confirm()

    async def async_step_tcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host, port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            self._connection = {CONF_HOST: host, CONF_PORT: port}
            self._logger_name = host
            if self.source != SOURCE_RECONFIGURE:
                self._async_abort_entries_match(self._connection)
            try:
                self._identity = await async_identify(TcpTransport(host, port))
            except TransportError as err:
                _LOGGER.debug("Could not identify the inverter behind %s: %s", host, err)
                errors["base"] = "cannot_connect"
            else:
                if self.source == SOURCE_RECONFIGURE:
                    return self._async_change_connection()
                self._abort_if_inverter_configured()
                if self._identity.serial:
                    await self.async_set_unique_id(self._identity.serial, raise_on_progress=False)
                return await self.async_step_tcp_confirm()
        elif self.source == SOURCE_RECONFIGURE:
            user_input = dict(self._get_reconfigure_entry().data)

        return self.async_show_form(
            step_id="tcp",
            data_schema=self.add_suggested_values_to_schema(TCP_SCHEMA, user_input),
            errors=errors,
        )

    def _abort_if_inverter_configured(self) -> None:
        """Entities are named after the inverter's serial, so it can have one entry only."""
        assert self._identity is not None
        serial = self._identity.serial
        if serial and any(
            entry.data.get(CONF_SERIAL) == serial
            for entry in self._async_current_entries(include_ignore=False)
        ):
            raise AbortFlow("inverter_configured")

    @callback
    def _async_change_connection(self) -> ConfigFlowResult:
        assert self._identity is not None
        entry = self._get_reconfigure_entry()
        if self._identity.serial != entry.data.get(CONF_SERIAL):
            return self.async_abort(reason="wrong_inverter")
        data = {k: v for k, v in entry.data.items() if k not in (CONF_HOST, CONF_PORT)}
        self.hass.config_entries.async_update_entry(
            entry,
            data={**data, **self._connection},
            # Bluetooth discovery finds a configured logger by its address.
            unique_id=self._connection.get(CONF_ADDRESS, entry.unique_id),
        )
        # Home Assistant's own update-and-reload helper is not meant for entries
        # with an update listener, which this one has for its options.
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._async_confirm("confirm", user_input)

    async def async_step_tcp_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._async_confirm("tcp_confirm", user_input)

    @callback
    def _async_confirm(self, step_id: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        assert self._identity is not None
        family = family_for(self._identity.device_type)
        if user_input is not None:
            return self.async_create_entry(
                title=f"Deye {family.name}",
                data={
                    **self._connection,
                    CONF_DEVICE_TYPE: self._identity.device_type,
                    CONF_SERIAL: self._identity.serial,
                },
            )
        return self.async_show_form(
            step_id=step_id,
            description_placeholders={
                "logger": self._logger_name,
                "model": family.name,
                "serial": self._identity.serial or "unknown",
                "support": SUPPORT_TEXT[family.support],
            },
        )


class DeyeLocalOptionsFlow(OptionsFlow):
    """Polling interval, and for Bluetooth whether to stay connected."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if CONF_HOST in self.config_entry.data:
            return await self.async_step_tcp()
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=self._interval_schema(DEFAULT_SCAN_INTERVAL).extend(
                {
                    vol.Required(
                        CONF_KEEP_CONNECTED,
                        default=options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED),
                    ): bool,
                }
            ),
        )

    async def async_step_tcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="tcp", data_schema=self._interval_schema(DEFAULT_TCP_SCAN_INTERVAL)
        )

    def _interval_schema(self, default: int) -> vol.Schema:
        current = self.config_entry.options.get(CONF_SCAN_INTERVAL, default)
        return vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                ),
            }
        )
