from __future__ import annotations

import importlib
import logging
import os
import uuid
from dataclasses import replace
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    MAJOR_VERSION as HA_MAJOR_VERSION,
    MINOR_VERSION as HA_MINOR_VERSION,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .battery_chain import chain_groups, first_out_of_order_pair
from .battery_profile_storage import (
    DO_NOT_CHANGE,
    PROFILE_ID_KEY as _PROFILE_ID,
    PROFILE_NAME_KEY as _PROFILE_NAME,
    is_current_schema as _is_current_schema,
    is_well_formed_record as _is_well_formed_record,  # noqa: F401 - test coverage calls this directly
    profile_container as _profile_container,
    profiles_sorted_by_name as _profiles_sorted_by_name,
    remove_profile as _remove_profile,
    replace_profile as _replace_profile,
    usable_profiles as _usable_profiles,
)
from .connection import (
    ConnectionConfig,
    ConnectionConfigError,
    NetworkConnection,
    SerialConnection,
    connection_from_entry_data,
    entry_data_with_connection,
    normalize_serial_settings,
)
from .const import (
    CONF_ADVANCED_SETTINGS,
    CONF_BATTERY_PROFILES,
    CONF_CONNECTION_TYPE,
    CONF_DEVICE_KEY,
    CONF_DEVICE_KEY_SOURCE,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_FLOW_CONTROL,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_STOPBITS,
    CONNECTION_TYPE_NETWORK,
    CONNECTION_TYPE_SERIAL,
    DEFAULT_ADVANCED_SETTINGS,
    DEFAULT_SERIAL_BAUDRATE,
    DEFAULT_SERIAL_BYTESIZE,
    DEFAULT_SERIAL_FLOW_CONTROL,
    DEFAULT_SERIAL_PARITY,
    DEFAULT_SERIAL_STOPBITS,
    DOMAIN,
    PROFILE_FIELD_ORDER,
    PROFILE_FIELD_TO_QPIRI_PARAM,
    PROFILE_NAME_MAX_LENGTH,
    SERIAL_FLOW_CONTROL_OPTIONS,
    SERIAL_PARITY_OPTIONS,
)
from .hub import Hub, LinkCheck, LinkCheckFailure, generate_device_key
from .inverter.inverterclient import fits_poll_budget
from .number import VOLTAGE_SETTINGS
from .select import CURRENT_SETTINGS

_LOGGER = logging.getLogger(__name__)

# Network fields, also used by Reconfigure. Reconfigure does not offer the advanced
# settings option, so it cannot reset it.
CONNECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
    }
)

# Initial setup also surfaces the advanced-settings gate so first-time
# users see that the riskier controls exist. Same key and default as the
# options flow; the chosen value is stored in entry.options.
ADVANCED_FIELD = {
    vol.Required(CONF_ADVANCED_SETTINGS, default=DEFAULT_ADVANCED_SETTINGS): bool,
}

# The first release that ships the serial library with Home Assistant.
SERIAL_MIN_HA_VERSION = (2026, 5)

BAUDRATE_CHOICES = (
    "1200", "2400", "4800", "9600", "19200", "38400", "57600", "115200",
)
# The Linux driver does not accept 1.5 stop bits, so it is not offered.
STOPBITS_CHOICES = ("1", "2")

_NETWORK_OPEN_ERRORS = {
    "dns": "dns_failed",
    "timeout": "connect_timeout",
}
_SERIAL_OPEN_ERRORS = {
    "missing": "serial_port_missing",
    "busy": "serial_port_busy",
    "permission": "serial_permission_denied",
    "unsupported": "serial_settings_unsupported",
    "invalid": "serial_settings_unsupported",
}


def normalize_host(raw: str) -> str:
    """Return stripped host, or raise ValueError if it cannot possibly work."""
    host = raw.strip()
    # Reject only values that cannot work; reachability is decided by the connect attempt.
    if not host or " " in host:
        raise ValueError("invalid_host")
    return host


def _network_from_input(
    user_input: dict[str, Any],
) -> tuple[NetworkConnection | None, dict[str, str]]:
    try:
        host = normalize_host(user_input[CONF_HOST])
    except ValueError:
        return None, {CONF_HOST: "invalid_host"}
    return NetworkConnection(host, user_input[CONF_PORT]), {}


def _serial_from_input(
    user_input: dict[str, Any],
) -> tuple[SerialConnection | None, dict[str, str]]:
    try:
        connection = normalize_serial_settings(
            {**user_input, CONF_SERIAL_BYTESIZE: DEFAULT_SERIAL_BYTESIZE}
        )
    except ConnectionConfigError as err:
        if err.field == CONF_SERIAL_PORT:
            url = "://" in str(user_input.get(CONF_SERIAL_PORT))
            key = "serial_url_not_supported" if url else "invalid_serial_port"
            return None, {CONF_SERIAL_PORT: key}
        if err.field == CONF_SERIAL_BAUDRATE:
            return None, {CONF_SERIAL_BAUDRATE: "invalid_baudrate"}
        return None, {"base": "serial_settings_unsupported"}
    if not fits_poll_budget(connection):
        return None, {CONF_SERIAL_BAUDRATE: "serial_settings_too_slow"}
    return connection, {}


def _link_error(connection: ConnectionConfig, check: LinkCheck) -> str:
    if check.failure is not LinkCheckFailure.OPEN_FAILED:
        return "no_valid_inverter_response"
    errors = (
        _SERIAL_OPEN_ERRORS
        if isinstance(connection, SerialConnection)
        else _NETWORK_OPEN_ERRORS
    )
    return errors.get(check.open_reason, "cannot_connect")


async def _async_check_new_link(
    hass: HomeAssistant, connection: ConnectionConfig
) -> LinkCheck:
    """Test a connection that no entry is using yet."""
    hub = Hub(hass, connection)
    try:
        return await hub.async_check_inverter()
    finally:
        await hub.async_close()


def _real_port(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


async def _async_same_port(hass: HomeAssistant, first: str, second: str) -> bool:
    """True if both paths lead to the same device, following symlinks."""
    if first == second:
        return True
    return await hass.async_add_executor_job(
        lambda: _real_port(first) == _real_port(second)
    )


def _same_address(first: NetworkConnection, second: NetworkConnection) -> bool:
    return first.port == second.port and first.host.casefold() == second.host.casefold()


async def _async_on_link(
    hass: HomeAssistant, connection: ConnectionConfig, link: ConnectionConfig
) -> ConnectionConfig | None:
    """Return `connection` with the port or address written as in `link`.

    Returns None if the two lead to different places.
    """
    if isinstance(link, NetworkConnection):
        if isinstance(connection, NetworkConnection) and _same_address(connection, link):
            return link
        return None
    if isinstance(connection, SerialConnection) and await _async_same_port(
        hass, connection.port, link.port
    ):
        return replace(connection, port=link.port)
    return None


def _address_in_use(hass: HomeAssistant, connection: NetworkConnection) -> bool:
    """True if an entry of this integration is set to use the address."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        try:
            other = connection_from_entry_data(entry.data)
        except ConnectionConfigError:
            continue
        if isinstance(other, NetworkConnection) and _same_address(connection, other):
            return True
    return False


async def _async_port_in_use(
    hass: HomeAssistant, path: str, *, ignore_entry_id: str | None = None
) -> bool:
    """True if another entry of this integration is set to use the port."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == ignore_entry_id:
            continue
        if entry.data.get(CONF_CONNECTION_TYPE) != CONNECTION_TYPE_SERIAL:
            continue
        other = entry.data.get(CONF_SERIAL_PORT)
        if isinstance(other, str) and await _async_same_port(hass, path, other):
            return True
    return False


def _serial_library_loads() -> bool:
    # Imported here so that network setups never load the serial code.
    from .inverter import serial_port

    return serial_port.is_available()


async def _async_serial_supported(hass: HomeAssistant) -> bool:
    if (HA_MAJOR_VERSION, HA_MINOR_VERSION) < SERIAL_MIN_HA_VERSION:
        return False
    return await hass.async_add_import_executor_job(_serial_library_loads)


def _list_ports() -> list:
    from .inverter import serial_port

    return serial_port.list_ports()


def _port_choices(ports, usb) -> list[selector.SelectOptionDict]:
    """List a label and a stable path for every port found. Blocking."""
    choices: dict[str, str] = {}
    for port in ports:
        device = str(port.device)
        path = device
        if usb is not None:
            try:
                path = usb.get_serial_by_id(device)
            except Exception:  # noqa: BLE001 - the plain path works too
                _LOGGER.debug("No stable path for %s", device, exc_info=True)
        name = " ".join(
            text
            for text in (
                getattr(port, "manufacturer", None),
                getattr(port, "product", None) or getattr(port, "description", None),
            )
            if text
        )
        choices[path] = f"{name} ({device})" if name else device
    return [
        selector.SelectOptionDict(value=path, label=label)
        for path, label in choices.items()
    ]


async def _async_port_choices(hass: HomeAssistant) -> list[selector.SelectOptionDict]:
    """Ports to offer. Empty on failure, as the path can still be typed."""
    usb = None
    try:
        usb = await hass.async_add_import_executor_job(
            importlib.import_module, "homeassistant.components.usb"
        )
    except Exception:  # noqa: BLE001 - usb may fail to import on a healthy system
        _LOGGER.debug("The usb integration cannot be imported", exc_info=True)

    ports = None
    if usb is not None and "usb" in hass.config.components:
        try:
            ports = await usb.async_scan_serial_ports(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Port scan by the usb integration failed", exc_info=True)

    try:
        if ports is None:
            ports = await hass.async_add_executor_job(_list_ports)
        return await hass.async_add_executor_job(_port_choices, ports, usb)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not list serial ports", exc_info=True)
        return []


def _dropdown(options, **kwargs) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(options),
            mode=selector.SelectSelectorMode.DROPDOWN,
            **kwargs,
        )
    )


def _type_schema(default: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CONNECTION_TYPE, default=default): _dropdown(
                (CONNECTION_TYPE_NETWORK, CONNECTION_TYPE_SERIAL),
                translation_key="connection_type",
            )
        }
    )


def _serial_schema(
    ports: list[selector.SelectOptionDict], stopbits: str | None = None
) -> vol.Schema:
    """`stopbits` is a stored value. List it even if it is not normally offered."""
    stopbits_choices = list(STOPBITS_CHOICES)
    if stopbits and stopbits not in stopbits_choices:
        stopbits_choices.append(stopbits)
    return vol.Schema(
        {
            vol.Required(CONF_SERIAL_PORT): _dropdown(ports, custom_value=True),
            vol.Required(
                CONF_SERIAL_BAUDRATE, default=str(DEFAULT_SERIAL_BAUDRATE)
            ): _dropdown(BAUDRATE_CHOICES, custom_value=True),
            vol.Required(CONF_SERIAL_PARITY, default=DEFAULT_SERIAL_PARITY): _dropdown(
                SERIAL_PARITY_OPTIONS, translation_key="serial_parity"
            ),
            vol.Required(
                CONF_SERIAL_STOPBITS, default=DEFAULT_SERIAL_STOPBITS
            ): _dropdown(stopbits_choices),
            vol.Required(
                CONF_SERIAL_FLOW_CONTROL, default=DEFAULT_SERIAL_FLOW_CONTROL
            ): _dropdown(
                SERIAL_FLOW_CONTROL_OPTIONS, translation_key="serial_flow_control"
            ),
        }
    )


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Inverter Xpert King.

    A connection is tested before it is saved. If the test fails, nothing is stored or
    reloaded.
    """

    VERSION = 2
    MINOR_VERSION = 2

    def __init__(self) -> None:
        # Tested settings waiting for the user to confirm the identity.
        self._tested: ConnectionConfig | None = None
        self._new_data: dict[str, Any] = {}
        # A running hub that released its port until the entry reloads.
        self._held_hub: Hub | None = None

    # --- Initial setup ----------------------------------------------------

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            if user_input[CONF_CONNECTION_TYPE] == CONNECTION_TYPE_SERIAL:
                return await self.async_step_serial()
            return await self.async_step_network()
        return self.async_show_form(
            step_id="user", data_schema=_type_schema(CONNECTION_TYPE_NETWORK)
        )

    async def async_step_network(self, user_input=None):
        errors: dict[str, str] = {}
        if user_input is not None:
            connection, errors = _network_from_input(user_input)
            if not errors:
                # Testing it would open a second connection to the same gateway.
                if _address_in_use(self.hass, connection):
                    return self.async_abort(reason="already_configured")
                result, errors = await self._async_add(connection, user_input)
                if result is not None:
                    return result
        schema = CONNECTION_SCHEMA.extend(ADVANCED_FIELD)
        return self.async_show_form(
            step_id="network",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_serial(self, user_input=None):
        if not await _async_serial_supported(self.hass):
            return self._show_serial_unsupported("serial")
        errors: dict[str, str] = {}
        if user_input is not None:
            connection, errors = _serial_from_input(user_input)
            if not errors and await _async_port_in_use(self.hass, connection.port):
                errors = {CONF_SERIAL_PORT: "serial_port_in_use"}
            if not errors:
                result, errors = await self._async_add(connection, user_input)
                if result is not None:
                    return result
        ports = await _async_port_choices(self.hass)
        if user_input is None and not ports:
            # Only a hint: a typed path is still accepted.
            errors = {CONF_SERIAL_PORT: "no_serial_ports"}
        schema = _serial_schema(ports).extend(ADVANCED_FIELD)
        return self.async_show_form(
            step_id="serial",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    def _show_serial_unsupported(self, step_id: str):
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            errors={"base": "serial_requires_newer_ha"},
        )

    async def _async_add(self, connection: ConnectionConfig, user_input):
        """Test new settings. Returns (flow result, None) or (None, errors)."""
        try:
            check = await _async_check_new_link(self.hass, connection)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception")
            return None, {"base": "unknown"}
        if not check.ok:
            return None, {"base": _link_error(connection, check)}

        self._tested = connection
        self._new_data = {
            CONF_DEVICE_KEY: check.serial or generate_device_key(),
            CONF_DEVICE_KEY_SOURCE: "qid" if check.serial else "generated",
            # The checkbox is also stored in data, which every supported HA version
            # saves when the entry is created. Setup copies it into options before the
            # platforms load, so it applies on first load even if create_entry ignores
            # options=. The integration reads it from options.
            CONF_ADVANCED_SETTINGS: user_input.get(
                CONF_ADVANCED_SETTINGS, DEFAULT_ADVANCED_SETTINGS
            ),
        }
        await self.async_set_unique_id(self._new_data[CONF_DEVICE_KEY])
        # Leave the existing entry unchanged. Its address changes only through
        # Reconfigure.
        self._abort_if_unique_id_configured()
        if not check.serial:
            return await self.async_step_confirm_identity(), None
        return self._create_entry(), None

    async def async_step_confirm_identity(self, user_input=None):
        """Tell the user what a missing serial number means."""
        if user_input is not None:
            return self._create_entry()
        return self.async_show_form(
            step_id="confirm_identity", data_schema=vol.Schema({})
        )

    def _create_entry(self):
        connection = self._tested
        title = (
            connection.host
            if isinstance(connection, NetworkConnection)
            else connection.port
        )
        return self.async_create_entry(
            title=title,
            data=entry_data_with_connection(self._new_data, connection),
            options={CONF_ADVANCED_SETTINGS: self._new_data[CONF_ADVANCED_SETTINGS]},
        )

    # --- Reconfigure ------------------------------------------------------

    def _reconfigured_entry(self) -> config_entries.ConfigEntry:
        # HA puts the entry_id in the flow context.
        return self.hass.config_entries.async_get_entry(self.context["entry_id"])

    async def async_step_reconfigure(self, user_input=None):
        """Choose how an existing inverter is connected from now on.

        Only the connection changes here. The identity (device_key) is set at
        setup or migration and is not read again.
        """
        entry = self._reconfigured_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_CONNECTION_TYPE] != CONNECTION_TYPE_SERIAL:
                return await self.async_step_reconfigure_network()
            # An entry that is still identified by its address has to stay on the
            # network until that is resolved.
            if entry.version >= 2:
                return await self.async_step_reconfigure_serial()
            errors = {"base": "identity_migration_pending"}
        current = entry.data.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_NETWORK)
        return self.async_show_form(
            step_id="reconfigure", data_schema=_type_schema(current), errors=errors
        )

    async def async_step_reconfigure_network(self, user_input=None):
        entry = self._reconfigured_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            connection, errors = _network_from_input(user_input)
            if not errors:
                result, errors = await self._async_change(entry, connection)
                if result is not None:
                    return result
        return self.async_show_form(
            step_id="reconfigure_network",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMA, user_input or entry.data
            ),
            errors=errors,
        )

    async def async_step_reconfigure_serial(self, user_input=None):
        entry = self._reconfigured_entry()
        if not await _async_serial_supported(self.hass):
            return self._show_serial_unsupported("reconfigure_serial")
        errors: dict[str, str] = {}
        if user_input is not None:
            connection, errors = _serial_from_input(user_input)
            if not errors and await _async_port_in_use(
                self.hass, connection.port, ignore_entry_id=entry.entry_id
            ):
                errors = {CONF_SERIAL_PORT: "serial_port_in_use"}
            if not errors:
                result, errors = await self._async_change(entry, connection)
                if result is not None:
                    return result

        suggested = user_input
        if suggested is None:
            suggested = dict(entry.data)
            if CONF_SERIAL_BAUDRATE in suggested:
                suggested[CONF_SERIAL_BAUDRATE] = str(suggested[CONF_SERIAL_BAUDRATE])
        ports = await _async_port_choices(self.hass)
        if user_input is None and not ports and not suggested.get(CONF_SERIAL_PORT):
            errors = {CONF_SERIAL_PORT: "no_serial_ports"}
        schema = _serial_schema(ports, entry.data.get(CONF_SERIAL_STOPBITS))
        return self.async_show_form(
            step_id="reconfigure_serial",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    async def _async_change(
        self, entry: config_entries.ConfigEntry, connection: ConnectionConfig
    ):
        """Test settings for an existing entry.

        Returns (flow result, None) or (None, errors).
        """
        try:
            current = connection_from_entry_data(entry.data)
        except ConnectionConfigError:
            current = None

        hub = None
        if entry.state is config_entries.ConfigEntryState.LOADED:
            hub = _get_hub(self.hass, entry)
        # Set if the new settings point to what the running hub is already using.
        shared = None
        if hub is not None:
            shared = await _async_on_link(self.hass, connection, hub.connection)
        if shared is not None and hub.online and shared == hub.connection:
            # The hub is working with this connection now, so there is nothing to
            # test.
            if connection == hub.connection or isinstance(connection, NetworkConnection):
                return self.async_abort(reason="reconfigure_successful"), None
            # The open port under another name: save the name the user chose.
            return self._save(entry, connection), None

        try:
            if shared is not None:
                check = await hub.async_probe_in_place(connection)
                if check.ok:
                    self._held_hub = hub
            else:
                check = await _async_check_new_link(self.hass, connection)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception")
            return None, {"base": "unknown"}
        if not check.ok:
            return None, {"base": _link_error(connection, check)}

        if entry.data.get(CONF_DEVICE_KEY_SOURCE) == "qid":
            if check.serial != (entry.data.get(CONF_DEVICE_KEY) or entry.unique_id):
                self._resume_held_hub()
                key = "different_inverter" if check.serial else "cannot_read_serial_number"
                return None, {"base": key}
        elif entry.version >= 2 and (
            current is None
            or await _async_on_link(self.hass, connection, current) != current
        ):
            # Without a serial number, only the user knows which inverter this is.
            self._tested = connection
            return await self.async_step_reconfigure_confirm(), None
        return self._save(entry, connection), None

    async def async_step_reconfigure_confirm(self, user_input=None):
        if user_input is not None:
            return self._save(self._reconfigured_entry(), self._tested)
        return self.async_show_form(
            step_id="reconfigure_confirm", data_schema=vol.Schema({})
        )

    def _save(
        self, entry: config_entries.ConfigEntry, connection: ConnectionConfig
    ):
        # The reload opens the released port again.
        self._held_hub = None
        return self.async_update_reload_and_abort(
            entry, data=entry_data_with_connection(entry.data, connection)
        )

    def _resume_held_hub(self) -> None:
        hub, self._held_hub = self._held_hub, None
        if hub is not None:
            hub.async_resume()

    @callback
    def async_remove(self) -> None:
        """The dialog was closed, so give the released port back to its hub."""
        self._resume_held_hub()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "OptionsFlowHandler":
        """Get the options flow for this handler."""
        return OptionsFlowHandler()


# --- Battery profile form -----------------------------------------------
#
# Storage shape and CRUD helpers now live in battery_profile_storage.py -
# select.py needs the same reads and this module already imports select.py
# for CURRENT_SETTINGS, so the storage helpers can't live here without a
# circular import the other way.

_VOLTAGE_SETTING_BY_PARAM = {s.param_name: s for s in VOLTAGE_SETTINGS}
_VOLTAGE_SETTING_BY_FIELD = {
    field_name: _VOLTAGE_SETTING_BY_PARAM[param]
    for field_name, param in PROFILE_FIELD_TO_QPIRI_PARAM.items()
    if param in _VOLTAGE_SETTING_BY_PARAM
}
_VOLTAGE_FIELD_BY_PARAM = {
    param: field_name
    for field_name, param in PROFILE_FIELD_TO_QPIRI_PARAM.items()
    if param in _VOLTAGE_SETTING_BY_PARAM
}
# Profile field names in ascending physical chain order (VOLTAGE_SETTINGS'
# own order) - not PROFILE_FIELD_ORDER, which is only the form's
# presentation order and puts bulk_voltage ahead of float_voltage.
_VOLTAGE_CHAIN_FIELD_ORDER = tuple(_VOLTAGE_FIELD_BY_PARAM[s.param_name] for s in VOLTAGE_SETTINGS)

# Which of the two independent ordered groups (D047) each field belongs
# to, derived from VOLTAGE_SETTINGS' own neighbour links - not a second
# copy of the grouping, just this form's field names attached to it.
_VOLTAGE_CHAIN_GROUP_BY_PARAM = chain_groups(VOLTAGE_SETTINGS)

_CURRENT_SETTING_BY_PARAM = {s.param_name: s for s in CURRENT_SETTINGS}
_CURRENT_SETTING_BY_FIELD = {
    field_name: _CURRENT_SETTING_BY_PARAM[param]
    for field_name, param in PROFILE_FIELD_TO_QPIRI_PARAM.items()
    if param in _CURRENT_SETTING_BY_PARAM
}


def _get_hub(hass: HomeAssistant, entry: config_entries.ConfigEntry) -> Hub | None:
    domain_data = hass.data.get(DOMAIN)
    if not domain_data:
        return None
    return domain_data.get(entry.entry_id)


async def _live_current_options(hass: HomeAssistant, entry: config_entries.ConfigEntry, field: str) -> list[str]:
    """Display strings for one current field's live allow-list, or [] if
    the device can't be asked right now. Never a hardcoded fallback."""
    hub = _get_hub(hass, entry)
    if hub is None or not hub.online:
        return []
    setting = _CURRENT_SETTING_BY_FIELD[field]
    try:
        raw_options = await hub.async_read_amp_list(setting.list_command)
    except Exception:  # noqa: BLE001 - any transport failure just means "no list"
        _LOGGER.debug("Could not read %s for the profile form", setting.list_command)
        return []
    seen: set[str] = set()
    display: list[str] = []
    for raw in raw_options:
        try:
            text = str(int(raw))
        except ValueError:
            continue
        if text not in seen:
            seen.add(text)
            display.append(text)
    return display


def _voltage_selector(setting) -> selector.NumberSelector:
    lo, hi = setting.doc_range
    if setting.allow_zero_sentinel:
        lo = 0.0
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=lo,
            max=hi,
            step=0.1,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement="V",
        )
    )


def _current_selector(options: list[str], *, stale_value: str | None = None) -> selector.SelectSelector:
    """Options for one current field: Do not change, plus the device's
    live allow-list.

    `stale_value` is the profile's own currently saved explicit value
    when editing, added to the list even if the device no longer
    offers it. That is not "let it validate" - `_validate_profile_form`
    only ever accepts a value that is still in the live list, so a
    stale one resubmitted unchanged is still rejected with a visible
    error. It only makes sure the value the form pre-selects is always
    one of the selector's own options, so there is never a suggested
    value outside the option list whose handling depends on frontend
    behaviour this integration cannot control.
    """
    values = [DO_NOT_CHANGE, *options]
    if stale_value is not None and stale_value not in values:
        values.append(stale_value)
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=values,
            translation_key="battery_profile_current",
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _profile_form_schema(
    live_currents: dict[str, list[str]], stale_currents: dict[str, str] | None = None
) -> vol.Schema:
    stale_currents = stale_currents or {}
    fields: dict[Any, Any] = {vol.Required(_PROFILE_NAME): str}
    for field in PROFILE_FIELD_ORDER:
        if field in _VOLTAGE_SETTING_BY_FIELD:
            # No default: an empty box must stay empty (Do not change),
            # not fall back to some other value.
            fields[vol.Optional(field)] = _voltage_selector(_VOLTAGE_SETTING_BY_FIELD[field])
        else:
            fields[vol.Required(field, default=DO_NOT_CHANGE)] = _current_selector(
                live_currents.get(field, []), stale_value=stale_currents.get(field)
            )
    return vol.Schema(fields)


def _record_to_suggested(record: dict[str, Any]) -> dict[str, Any]:
    suggested: dict[str, Any] = {_PROFILE_NAME: record.get(_PROFILE_NAME, "")}
    for field in PROFILE_FIELD_ORDER:
        value = record.get(field)
        if field in _VOLTAGE_SETTING_BY_FIELD:
            if value is not None:
                suggested[field] = value
        else:
            suggested[field] = DO_NOT_CHANGE if value is None else str(int(value))
    return suggested


def _pair_identical(fields: dict[str, Any], other: dict[str, Any]) -> bool:
    """True when both records pin the same set of fields to the same
    values.

    Such a pair is functionally one profile under two names: no device
    state can tell them apart and applying either does the same thing.
    Two profiles that merely *can* match the same state at once are a
    different matter and are allowed - a profile setting only currents
    and a profile setting only voltages have no field explicit on both
    sides at all, so refusing that pair would make the currents-only
    profile impossible to save next to any voltage-only one. When
    several profiles do match at once, the profile select reports no
    selection and logs which ones overlapped.
    """
    return all(fields.get(field) == other.get(field) for field in PROFILE_FIELD_ORDER)


def _validate_profile_form(
    user_input: dict[str, Any],
    *,
    other_profiles: list[dict[str, Any]],
    editing_id: str | None,
    live_currents: dict[str, list[str]],
) -> tuple[dict[str, Any] | None, dict[str, str], dict[str, str]]:
    """Validate one Add/Edit submission.

    Chain ordering between two "do not change" fields, or between a
    do-not-change and an explicit field, is not checked here - either
    side can still resolve to any live value at Apply time, which this
    stage does not implement. But two *explicit* voltage values are both
    fixed by the profile itself, so their relative order is already
    knowable now; deferring that particular pair to Apply only serves
    the user a refusal after they think they already saved a valid
    profile. Otherwise this only checks what a profile record can decide
    on its own: name, each field's own documented range, live current
    membership, non-emptiness and duplication of another stored profile.
    """
    errors: dict[str, str] = {}
    placeholders: dict[str, str] = {}

    name = str(user_input.get(_PROFILE_NAME, "")).strip()
    if not name:
        errors[_PROFILE_NAME] = "profile_name_required"
    elif len(name) > PROFILE_NAME_MAX_LENGTH:
        errors[_PROFILE_NAME] = "profile_name_too_long"
        placeholders["max_length"] = str(PROFILE_NAME_MAX_LENGTH)
    elif any(p[_PROFILE_NAME].casefold() == name.casefold() for p in other_profiles):
        errors[_PROFILE_NAME] = "profile_name_duplicate"

    fields: dict[str, float | int | None] = {}
    for field in PROFILE_FIELD_ORDER:
        if field in _VOLTAGE_SETTING_BY_FIELD:
            raw_value = user_input.get(field)
            if raw_value is None:
                fields[field] = None
                continue
            value = round(float(raw_value), 1)
            setting = _VOLTAGE_SETTING_BY_FIELD[field]
            lo, hi = setting.doc_range
            is_sentinel = setting.allow_zero_sentinel and value == 0.0
            if is_sentinel or lo <= value <= hi:
                fields[field] = value
            else:
                errors[field] = f"profile_{field}_range"
                placeholders[f"{field}_min"] = f"{lo:.1f}"
                placeholders[f"{field}_max"] = f"{hi:.1f}"
                fields[field] = None
        else:
            raw_value = user_input.get(field, DO_NOT_CHANGE)
            if raw_value == DO_NOT_CHANGE:
                fields[field] = None
            elif raw_value in live_currents.get(field, []):
                fields[field] = int(raw_value)
            else:
                errors[field] = "profile_current_unsupported"
                fields[field] = None

    if not errors:
        ordered_values = [
            (
                field,
                fields[field],
                _VOLTAGE_SETTING_BY_FIELD[field].allow_zero_sentinel,
                _VOLTAGE_CHAIN_GROUP_BY_PARAM[_VOLTAGE_SETTING_BY_FIELD[field].param_name],
            )
            for field in _VOLTAGE_CHAIN_FIELD_ORDER
        ]
        conflict = first_out_of_order_pair(ordered_values)
        if conflict is not None:
            lower_field, lower_value, upper_field, upper_value = conflict
            # The message carries the two values only - it renders under
            # both offending boxes at once, and those boxes already show
            # their own localized labels.
            errors[lower_field] = "profile_voltage_order_conflict"
            errors[upper_field] = "profile_voltage_order_conflict"
            placeholders["lower_value"] = f"{lower_value:.1f}"
            placeholders["upper_value"] = f"{upper_value:.1f}"

    if not errors and all(fields[f] is None for f in PROFILE_FIELD_ORDER):
        errors["base"] = "profile_all_do_not_change"

    if not errors:
        for other in other_profiles:
            if _pair_identical(fields, other):
                errors["base"] = "profile_identical_to_existing"
                placeholders["other_profile"] = other[_PROFILE_NAME]
                break

    if errors:
        return None, errors, placeholders

    record: dict[str, Any] = {_PROFILE_ID: editing_id or uuid.uuid4().hex, _PROFILE_NAME: name}
    record.update(fields)
    return record, {}, {}


class OptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Advanced-settings gate plus battery profile management.

    Every step merges into entry.options rather than replacing it: the
    advanced flag and the profile list are independent halves of the
    same options dict, so neither step can wipe the other's data. Uses
    OptionsFlowWithReload because saving either half must reload the
    entry - the select/number platforms only exist while advanced
    settings are on, and a later Apply (not in this stage) needs the
    settings coordinator to have the current profile list.
    """

    async def async_step_init(self, user_input: dict | None = None):
        container = _profile_container(self.config_entry.options)
        usable = _usable_profiles(container)
        menu_options = ["advanced_settings", "add_profile"]
        if usable:
            menu_options += ["edit_profile", "delete_profile"]
        return self.async_show_menu(step_id="init", menu_options=menu_options)

    def _save(self, **overrides: Any):
        options = dict(self.config_entry.options)
        options.update(overrides)
        return self.async_create_entry(data=options)

    async def async_step_advanced_settings(self, user_input: dict | None = None):
        if user_input is not None:
            return self._save(**{CONF_ADVANCED_SETTINGS: user_input[CONF_ADVANCED_SETTINGS]})

        return self.async_show_form(
            step_id="advanced_settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ADVANCED_SETTINGS,
                        default=self.config_entry.options.get(
                            CONF_ADVANCED_SETTINGS, DEFAULT_ADVANCED_SETTINGS
                        ),
                    ): bool
                }
            ),
        )

    async def async_step_add_profile(self, user_input: dict | None = None):
        return await self._show_profile_form("add_profile", editing_id=None, user_input=user_input)

    async def async_step_edit_profile(self, user_input: dict | None = None):
        container = _profile_container(self.config_entry.options)
        if not _is_current_schema(container):
            return self.async_abort(reason="battery_profile_storage_unrecognized")
        usable = _usable_profiles(container)

        if user_input is not None:
            self._pending_profile_id = user_input["profile_id"]
            return await self.async_step_edit_profile_form()

        return self.async_show_form(
            step_id="edit_profile",
            data_schema=vol.Schema(
                {
                    vol.Required("profile_id"): vol.In(
                        {p[_PROFILE_ID]: p[_PROFILE_NAME] for p in _profiles_sorted_by_name(usable)}
                    )
                }
            ),
        )

    async def async_step_edit_profile_form(self, user_input: dict | None = None):
        editing_id = getattr(self, "_pending_profile_id", None)
        if editing_id is None:
            return await self.async_step_init()
        return await self._show_profile_form("edit_profile_form", editing_id=editing_id, user_input=user_input)

    async def async_step_delete_profile(self, user_input: dict | None = None):
        container = _profile_container(self.config_entry.options)
        if not _is_current_schema(container):
            return self.async_abort(reason="battery_profile_storage_unrecognized")
        usable = _usable_profiles(container)

        if user_input is not None:
            self._pending_profile_id = user_input["profile_id"]
            return await self.async_step_delete_profile_confirm()

        return self.async_show_form(
            step_id="delete_profile",
            data_schema=vol.Schema(
                {
                    vol.Required("profile_id"): vol.In(
                        {p[_PROFILE_ID]: p[_PROFILE_NAME] for p in _profiles_sorted_by_name(usable)}
                    )
                }
            ),
        )

    async def async_step_delete_profile_confirm(self, user_input: dict | None = None):
        editing_id = getattr(self, "_pending_profile_id", None)
        container = _profile_container(self.config_entry.options)
        profile = next(
            (p for p in _usable_profiles(container) if p[_PROFILE_ID] == editing_id), None
        )
        if profile is None:
            return await self.async_step_init()

        if user_input is not None:
            self._pending_profile_id = None
            if user_input.get("confirm"):
                return self._save(**{CONF_BATTERY_PROFILES: _remove_profile(container, profile[_PROFILE_ID])})
            return await self.async_step_init()

        return self.async_show_form(
            step_id="delete_profile_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"name": profile[_PROFILE_NAME]},
        )

    async def _show_profile_form(self, step_id: str, *, editing_id: str | None, user_input: dict | None):
        container = _profile_container(self.config_entry.options)
        if not _is_current_schema(container):
            return self.async_abort(reason="battery_profile_storage_unrecognized")

        usable = _usable_profiles(container)
        others = [p for p in usable if p[_PROFILE_ID] != editing_id]
        current = next((p for p in usable if p[_PROFILE_ID] == editing_id), None) if editing_id else None

        live_currents = {
            field: await _live_current_options(self.hass, self.config_entry, field)
            for field in _CURRENT_SETTING_BY_FIELD
        }

        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            record, errors, placeholders = _validate_profile_form(
                user_input, other_profiles=others, editing_id=editing_id, live_currents=live_currents
            )
            if record is not None:
                self._pending_profile_id = None
                new_container = _replace_profile(container, record, editing_id)
                return self._save(**{CONF_BATTERY_PROFILES: new_container})

        stale_currents = {
            field: str(int(current[field]))
            for field in _CURRENT_SETTING_BY_FIELD
            if current is not None and current.get(field) is not None
        }
        schema = _profile_form_schema(live_currents, stale_currents)
        if user_input is not None:
            suggested = user_input
        elif current is not None:
            suggested = _record_to_suggested(current)
        else:
            suggested = {}
        schema = self.add_suggested_values_to_schema(schema, suggested)

        return self.async_show_form(
            step_id=step_id, data_schema=schema, errors=errors, description_placeholders=placeholders
        )
