"""Transports that the protocol client sends bytes over.

Deadlines are absolute `time.monotonic()` values for a whole operation, however many
system calls it needs.
"""
from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

CONNECT_TIMEOUT_S = 10

# Real frames are well under 200 bytes. More than this without a terminator means the
# stream is out of sync, not just slow.
MAX_FRAME_BYTES = 512

# Longest wait for a serial reply or a late reply.
SERIAL_WAIT_CEILING_S = 10.0
# Time the device may take to start replying, on top of the transfer time.
DEVICE_MARGIN_S = 0.8
# The line counts as quiet after this long without data.
QUIET_S = 0.1
# Longest time one read may block. Deadlines are checked between reads.
READ_SLICE_S = 0.05
# Well above the length of the longest request.
MAX_REQUEST_BYTES = 64
WRITE_MARGIN_S = 0.5


@dataclass(frozen=True)
class LineTiming:
    """Timing of a serial line with the given settings."""

    char_s: float

    def wire_s(self, byte_count: int) -> float:
        return byte_count * self.char_s

    def response_timeout_s(self, request_bytes: int) -> float:
        """Time allowed to send a request and receive the reply."""
        longest = self.wire_s(request_bytes) + self.wire_s(MAX_FRAME_BYTES) + DEVICE_MARGIN_S
        return min(SERIAL_WAIT_CEILING_S, longest)

    @property
    def guard_s(self) -> float:
        """How long a late reply may still arrive after a timeout."""
        return min(SERIAL_WAIT_CEILING_S, self.wire_s(MAX_FRAME_BYTES) + DEVICE_MARGIN_S)

    @property
    def quiet_s(self) -> float:
        return QUIET_S

    @property
    def hard_s(self) -> float:
        """Longest wait for the line to go quiet."""
        return self.guard_s + self.wire_s(MAX_FRAME_BYTES) + QUIET_S


def line_timing(connection) -> LineTiming:
    """Timing for the speed and framing of a serial connection."""
    parity_bits = 0 if connection.parity == "none" else 1
    # One start bit comes before the data bits.
    bits = 1 + connection.bytesize + parity_bits + float(connection.stopbits)
    return LineTiming(char_s=bits / connection.baudrate)


class WriteDisposition(Enum):
    """How much of a request may have been sent."""

    NOT_SENT = "not_sent"
    SENT = "sent"
    MAY_HAVE_REACHED = "may_have_reached"


class TransportError(Exception):
    """Base class for transport errors."""


class TransportOpenError(TransportError):
    """The link could not be opened.

    `reason` is one of: missing, busy, permission, refused, dns, timeout,
    invalid, unsupported, other.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class TransportTimeout(TransportError):
    """No more data arrived before the deadline."""


class TransportDisconnected(TransportError):
    """The connection was lost."""


class TransportWriteError(TransportError):
    """A request could not be written completely."""

    def __init__(self, disposition: WriteDisposition, detail: str = "") -> None:
        super().__init__(detail or disposition.value)
        self.disposition = disposition


class Transport(Protocol):
    """Interface the protocol client needs."""

    target: str
    # True if the link stays open after a timeout, so late input has to be discarded
    # before the next request. Otherwise the link is closed and opened again.
    resynchronises: bool
    # Line speed figures. None if the link has no line speed of its own.
    timing: LineTiming | None

    @property
    def is_open(self) -> bool:
        """True while the link is usable."""

    def open(self, deadline: float | None = None) -> None:
        """Open the link or raise TransportOpenError. Does nothing if already open."""

    def close(self) -> None:
        """Close the link. Safe to call more than once."""

    def write_all(self, data: bytes, deadline: float) -> WriteDisposition:
        """Write every byte, or raise TransportWriteError."""

    def read(self, max_bytes: int, deadline: float) -> bytes:
        """Return at least one byte or raise. Never returns b''."""

    def recover_after_timeout(self, guard_s: float, quiet_s: float, hard_s: float) -> bool:
        """Discard a late reply after a timeout. False if that is not possible."""


def _open_failure_reason(exc: OSError) -> str:
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, PermissionError):
        return "permission"
    return "other"


class TcpTransport:
    """TCP connection to an RS232 gateway."""

    resynchronises = False
    timing = None

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.target = f"{host}:{port}"
        self._sock = None

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    def open(self, deadline: float | None = None) -> None:
        if self._sock is not None:
            return
        timeout = CONNECT_TIMEOUT_S
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TransportOpenError("timeout", "no time left to connect")

        sock = None
        try:
            sock = socket.socket()
            sock.settimeout(timeout)
            sock.connect((self.host, self.port))
        except OSError as exc:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            raise TransportOpenError(_open_failure_reason(exc), str(exc)) from exc
        self._sock = sock

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def write_all(self, data: bytes, deadline: float) -> WriteDisposition:
        remaining = deadline - time.monotonic()
        if self._sock is None or remaining <= 0:
            raise TransportWriteError(WriteDisposition.NOT_SENT)
        try:
            self._sock.settimeout(remaining)
            self._sock.sendall(data)
        except OSError as exc:
            # sendall does not report how much was sent before it failed.
            raise TransportWriteError(WriteDisposition.MAY_HAVE_REACHED, str(exc)) from exc
        return WriteDisposition.SENT

    def read(self, max_bytes: int, deadline: float) -> bytes:
        if self._sock is None:
            raise TransportDisconnected("not connected")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportTimeout("no reply before the deadline")
        try:
            self._sock.settimeout(remaining)
            data = self._sock.recv(max_bytes)
        except TimeoutError as exc:
            raise TransportTimeout(str(exc)) from exc
        except OSError as exc:
            raise TransportDisconnected(str(exc)) from exc
        if not data:
            raise TransportDisconnected("connection closed by peer")
        return data

    def recover_after_timeout(self, guard_s: float, quiet_s: float, hard_s: float) -> bool:
        # The connection is closed instead, which discards any late reply.
        return True


class SerialTransport:

    resynchronises = True

    def __init__(self, connection) -> None:
        self.connection = connection
        self.timing = line_timing(connection)
        self.target = f"serial:{connection.port}"
        self._port = None

    @property
    def is_open(self) -> bool:
        return self._port is not None

    def open(self, deadline: float | None = None) -> None:
        if self._port is not None:
            return
        if deadline is not None and time.monotonic() >= deadline:
            raise TransportOpenError("timeout", "no time left to open the port")
        # Imported here so that network connections never load it.
        from . import serial_port

        port = serial_port.open_port(
            self.connection,
            read_timeout_s=READ_SLICE_S,
            write_timeout_s=self.timing.wire_s(MAX_REQUEST_BYTES) + WRITE_MARGIN_S,
        )
        try:
            port.discard_input()
        except BaseException as exc:
            port.close()
            if not isinstance(exc, Exception):
                raise
            raise TransportOpenError("other", str(exc)) from exc
        self._port = port

    def close(self) -> None:
        port, self._port = self._port, None
        if port is not None:
            port.close()

    def write_all(self, data: bytes, deadline: float) -> WriteDisposition:
        if self._port is None or time.monotonic() >= deadline:
            raise TransportWriteError(WriteDisposition.NOT_SENT)
        sent = 0
        failure = "not all bytes were accepted before the deadline"
        while sent < len(data) and time.monotonic() < deadline:
            try:
                written = self._port.write(data[sent:])
            except (TransportTimeout, TransportDisconnected) as exc:
                failure = str(exc)
                break
            if written:
                sent += written
            else:
                time.sleep(READ_SLICE_S)
        if sent < len(data):
            # Data still in the output buffer must not be sent later.
            self.close()
            raise TransportWriteError(WriteDisposition.MAY_HAVE_REACHED, failure)
        return WriteDisposition.SENT

    def _read_slice(self, max_bytes: int) -> bytes:
        try:
            data = self._port.read(max_bytes)
            if not data:
                # An unplugged port can keep returning nothing without an error.
                self._port.unread()
        except TransportDisconnected:
            self.close()
            raise
        return data

    def read(self, max_bytes: int, deadline: float) -> bytes:
        if self._port is None:
            raise TransportDisconnected("port is not open")
        while time.monotonic() < deadline:
            data = self._read_slice(max_bytes)
            if data:
                return data
        raise TransportTimeout("no reply before the deadline")

    def recover_after_timeout(self, guard_s: float, quiet_s: float, hard_s: float) -> bool:
        """Discard input until the line is quiet, so it is not read as the next reply.

        Waits at least `guard_s` and until nothing has arrived for `quiet_s`. If that
        does not happen within `hard_s`, or the previous request has not been sent
        yet, closes the port and returns False.
        """
        if self._port is None:
            return False
        try:
            self._port.discard_input()
            start = last_input = time.monotonic()
            while True:
                now = time.monotonic()
                if now >= start + guard_s and now - last_input >= quiet_s:
                    if not self._port.unwritten():
                        return True
                    break
                if now >= start + hard_s:
                    break
                if self._read_slice(256):
                    last_input = time.monotonic()
        except TransportDisconnected:
            pass
        self.close()
        return False
