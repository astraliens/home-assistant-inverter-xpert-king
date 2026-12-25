"""Connection settings: how they are stored and how the code uses them.

Data handling only, with no I/O and no serial library.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.const import CONF_HOST, CONF_PORT

from .const import (
    CONF_CONNECTION_TYPE,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_FLOW_CONTROL,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_STOPBITS,
    CONNECTION_TYPE_NETWORK,
    CONNECTION_TYPE_SERIAL,
    DEFAULT_SERIAL_BYTESIZE,
    SERIAL_FLOW_CONTROL_OPTIONS,
    SERIAL_PARITY_OPTIONS,
    SERIAL_STOPBITS_OPTIONS,
)

_CONNECTION_KEYS = frozenset(
    {
        CONF_CONNECTION_TYPE,
        CONF_HOST,
        CONF_PORT,
        CONF_SERIAL_PORT,
        CONF_SERIAL_BAUDRATE,
        CONF_SERIAL_BYTESIZE,
        CONF_SERIAL_PARITY,
        CONF_SERIAL_STOPBITS,
        CONF_SERIAL_FLOW_CONTROL,
    }
)


class ConnectionConfigError(ValueError):
    """Invalid connection settings. `field` is the key at fault."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field


@dataclass(frozen=True)
class NetworkConnection:
    host: str
    port: int


@dataclass(frozen=True)
class SerialConnection:
    port: str
    baudrate: int
    bytesize: int
    parity: str
    stopbits: str
    flow_control: str


ConnectionConfig = NetworkConnection | SerialConnection


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _required(raw: Mapping[str, Any], key: str) -> Any:
    if key not in raw:
        raise ConnectionConfigError(key, "missing")
    return raw[key]


def _serial_port(raw: Mapping[str, Any]) -> str:
    value = _required(raw, CONF_SERIAL_PORT)
    if not isinstance(value, str) or not value.strip():
        raise ConnectionConfigError(CONF_SERIAL_PORT, "empty")
    value = value.strip()
    if any(char in value for char in "\x00\r\n"):
        raise ConnectionConfigError(CONF_SERIAL_PORT, "control character")
    # Only local ports. A URL would turn this into a network connection.
    if "://" in value:
        raise ConnectionConfigError(CONF_SERIAL_PORT, "URL is not supported")
    return value


def _baudrate(raw: Mapping[str, Any]) -> int:
    value = _required(raw, CONF_SERIAL_BAUDRATE)
    # A selector that accepts custom values returns the number as text.
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            value = int(text)
    if not _is_int(value) or value <= 0:
        raise ConnectionConfigError(CONF_SERIAL_BAUDRATE, "not a positive integer")
    return value


def _choice(raw: Mapping[str, Any], key: str, options: tuple[str, ...]) -> str:
    value = _required(raw, key)
    if not isinstance(value, str) or value not in options:
        raise ConnectionConfigError(key, "unsupported value")
    return value


def normalize_serial_settings(raw: Mapping[str, Any]) -> SerialConnection:
    """Check a complete set of serial settings. No defaults are added."""
    port = _serial_port(raw)
    baudrate = _baudrate(raw)
    bytesize = _required(raw, CONF_SERIAL_BYTESIZE)
    # The CRC bytes are binary, so 8 data bits are required.
    if not _is_int(bytesize) or bytesize != DEFAULT_SERIAL_BYTESIZE:
        raise ConnectionConfigError(CONF_SERIAL_BYTESIZE, "only 8 data bits work")
    return SerialConnection(
        port=port,
        baudrate=baudrate,
        bytesize=bytesize,
        parity=_choice(raw, CONF_SERIAL_PARITY, SERIAL_PARITY_OPTIONS),
        stopbits=_choice(raw, CONF_SERIAL_STOPBITS, SERIAL_STOPBITS_OPTIONS),
        flow_control=_choice(raw, CONF_SERIAL_FLOW_CONTROL, SERIAL_FLOW_CONTROL_OPTIONS),
    )


def connection_from_entry_data(data: Mapping[str, Any]) -> ConnectionConfig:
    """Read the connection from config entry data.

    Entries written before the connection type was stored are network ones.
    """
    connection_type = data.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_NETWORK)
    if connection_type == CONNECTION_TYPE_SERIAL:
        return normalize_serial_settings(data)
    if connection_type != CONNECTION_TYPE_NETWORK:
        raise ConnectionConfigError(CONF_CONNECTION_TYPE, f"unknown type {connection_type!r}")

    # The host is used as stored because entity names are built from it.
    host = data.get(CONF_HOST)
    if not isinstance(host, str) or not host.strip():
        raise ConnectionConfigError(CONF_HOST, "missing or empty")
    port = data.get(CONF_PORT)
    if not _is_int(port) or not 1 <= port <= 65535:
        raise ConnectionConfigError(CONF_PORT, "missing or out of range")
    return NetworkConnection(host, port)


def entry_data_with_connection(
    data: Mapping[str, Any], connection: ConnectionConfig
) -> dict[str, Any]:
    """Return a copy of entry data that points at `connection`.

    Keys of the other connection type are removed.
    """
    result = {key: value for key, value in data.items() if key not in _CONNECTION_KEYS}
    if isinstance(connection, NetworkConnection):
        result.update(
            {
                CONF_CONNECTION_TYPE: CONNECTION_TYPE_NETWORK,
                CONF_HOST: connection.host,
                CONF_PORT: connection.port,
            }
        )
    else:
        result.update(
            {
                CONF_CONNECTION_TYPE: CONNECTION_TYPE_SERIAL,
                CONF_SERIAL_PORT: connection.port,
                CONF_SERIAL_BAUDRATE: connection.baudrate,
                CONF_SERIAL_BYTESIZE: connection.bytesize,
                CONF_SERIAL_PARITY: connection.parity,
                CONF_SERIAL_STOPBITS: connection.stopbits,
                CONF_SERIAL_FLOW_CONTROL: connection.flow_control,
            }
        )
    return result


def display_target(connection: ConnectionConfig) -> str:
    """Endpoint as shown to the user."""
    if isinstance(connection, NetworkConnection):
        return f"{connection.host}:{connection.port}"
    return f"serial:{connection.port}"


def identity_slug_source(connection: ConnectionConfig) -> str:
    """Text to build names from when they come from the connection."""
    if isinstance(connection, NetworkConnection):
        return f"{connection.host}_{connection.port}"
    return connection.port
