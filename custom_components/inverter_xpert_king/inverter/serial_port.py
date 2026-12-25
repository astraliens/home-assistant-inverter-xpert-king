"""Access to the serial library. No other module imports it.

The calls block, so run them in an executor job. The library is imported inside the
functions because only serial connections need it and not every Home Assistant release
includes it. Callers only see our own exceptions.
"""
from __future__ import annotations

import contextlib
import errno
import logging
from dataclasses import dataclass

from .transport import TransportDisconnected, TransportOpenError, TransportTimeout

_LOGGER = logging.getLogger(__name__)

_PARITY = {"none": "NONE", "even": "EVEN", "odd": "ODD", "mark": "MARK", "space": "SPACE"}
_STOPBITS = {"1": "ONE", "1.5": "ONE_POINT_FIVE", "2": "TWO"}


@dataclass(frozen=True)
class PortInfo:
    """A serial port on this machine."""

    device: str
    manufacturer: str | None = None
    product: str | None = None
    serial_number: str | None = None
    vid: int | None = None
    pid: int | None = None


def _load():
    try:
        import serialx
    except ImportError as exc:
        raise TransportOpenError("unsupported", f"serial support is not installed: {exc}") from exc
    return serialx


def is_available() -> bool:
    """True if the serial library can be imported."""
    try:
        _load()
    except Exception as exc:  # noqa: BLE001 - a broken install counts as absent
        _LOGGER.debug("Serial support is unavailable: %s", exc)
        return False
    return True


def _errors(serialx) -> tuple[type[BaseException], ...]:
    """Exceptions that a port operation can raise."""
    errors = (OSError, serialx.SerialException)
    try:
        import termios
    except ImportError:
        return errors
    # Some releases let this exception through, and it is not an OSError.
    return (*errors, termios.error)


def classify(exc: BaseException, serialx) -> str:
    """Return the reason a port could not be opened."""
    if isinstance(exc, serialx.UnsupportedSetting):
        return "unsupported"
    if isinstance(exc, FileNotFoundError):
        return "missing"
    if isinstance(exc, PermissionError):
        return "permission"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError) and exc.errno in (errno.EBUSY, errno.EAGAIN):
        return "busy"
    if isinstance(exc, ValueError):
        return "invalid"
    return "other"


class SerialPort:

    def __init__(self, port, errors: tuple[type[BaseException], ...]) -> None:
        self._port = port
        self._errors = errors

    def _call(self, func, *args):
        try:
            return func(*args)
        except self._errors as exc:
            raise TransportDisconnected(str(exc)) from exc

    def read(self, max_bytes: int) -> bytes:
        """Return the data received within one read interval, which may be nothing.

        An empty result does not show that the port still exists. Use `unread` for
        that.
        """
        try:
            return self._port.read(max_bytes)
        except TimeoutError:
            return b""
        except self._errors as exc:
            raise TransportDisconnected(str(exc)) from exc

    def write(self, data: bytes) -> int:
        """Return the number of bytes accepted."""
        try:
            return self._port.write(data) or 0
        except TimeoutError as exc:
            raise TransportTimeout(str(exc)) from exc
        except self._errors as exc:
            raise TransportDisconnected(str(exc)) from exc

    def unread(self) -> int:
        """Number of bytes waiting to be read. Raises if the port is gone."""
        return self._call(self._port.num_unread_bytes)

    def unwritten(self) -> int:
        """Number of bytes not sent yet."""
        return self._call(self._port.num_unwritten_bytes)

    def discard_input(self) -> None:
        self._call(self._port.reset_read_buffer)

    def close(self) -> None:
        """Close without waiting for unsent data. Never raises."""
        # Either step can fail on a port that is unplugged or stuck.
        with contextlib.suppress(Exception):
            self._port.reset_write_buffer()
        try:
            self._port.close()
        except Exception as exc:
            _LOGGER.debug("Closing the serial port failed: %s", exc)


def open_port(connection, *, read_timeout_s: float, write_timeout_s: float) -> SerialPort:
    """Open the port of a serial connection for exclusive use."""
    serialx = _load()
    errors = _errors(serialx)
    port = None
    try:
        # The library raises DTR and RTS on open by default. The keyword for this
        # differs between releases, so none is passed.
        port = serialx.serial_for_url(
            connection.port,
            baudrate=connection.baudrate,
            byte_size=connection.bytesize,
            parity=getattr(serialx.Parity, _PARITY[connection.parity]),
            stopbits=getattr(serialx.StopBits, _STOPBITS[connection.stopbits]),
            xonxoff=False,
            rtscts=connection.flow_control == "rtscts",
            dsrdtr=connection.flow_control == "dsrdtr",
            read_timeout=read_timeout_s,
            write_timeout=write_timeout_s,
            exclusive=True,
        )
        port.open()
    except BaseException as exc:
        if port is not None:
            with contextlib.suppress(Exception):
                port.close()
        if not isinstance(exc, Exception):
            raise
        raise TransportOpenError(classify(exc, serialx), str(exc)) from exc
    return SerialPort(port, errors)


def list_ports() -> list[PortInfo]:
    """List the ports on this machine. Empty if they cannot be listed."""
    serialx = _load()
    try:
        found = list(serialx.list_serial_ports())
    except _errors(serialx) as exc:
        _LOGGER.debug("Could not list serial ports: %s", exc)
        return []
    return [
        PortInfo(
            device=str(item.device),
            manufacturer=item.manufacturer,
            product=item.product,
            serial_number=item.serial_number,
            vid=item.vid,
            pid=item.pid,
        )
        for item in found
    ]
