"""Hub connecting Home Assistant to the inverter client."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .battery_apply import ApplyResult, apply_battery_profile
from .connection import ConnectionConfig, SerialConnection, display_target
from .const import (
    CONNECTION_TYPE_NETWORK,
    CONNECTION_TYPE_SERIAL,
    DOMAIN,
    POLL_BUDGET_S,
    TIME_SYNC_TOLERANCE_SECONDS,
)
from .entity_naming import slug_part
from .inverter.inverterclient import CommFailure, InverterClient
from .inverter.qflag import WRITABLE_LETTERS, decode_flag_status, letter_to_key
from .inverter.transport import WriteDisposition

_LOGGER = logging.getLogger(__name__)

_TIME_SYNC_TOLERANCE = timedelta(seconds=TIME_SYNC_TOLERANCE_SECONDS)

# Accepted length band for a QID reply used as device identity. Not tied to
# our own unit's serial format - other models in this protocol family may
# use a different length or character set.
MIN_SERIAL_LEN = 4
MAX_SERIAL_LEN = 32

# The link cannot be opened, so the rest of the poll group cannot be sent.
_LINK_UNAVAILABLE = frozenset({
    CommFailure.NOT_CONNECTED,
    CommFailure.OPEN_FAILED,
})

# No reply was received at all.
_SILENT_FAILURES = _LINK_UNAVAILABLE | {CommFailure.TIMEOUT, CommFailure.DISCONNECTED}

# How long a port stays released after a successful test if the expected reload never
# happens.
PORT_RELEASE_TIMEOUT_S = 60

# The inverter is not considered silent after fewer unanswered requests than this.
MIN_UNANSWERED_REQUESTS = 2

# How often to log again that a serial port still does not work.
LINK_REMINDER_INTERVAL_S = 600

_LINK_REPORTS_KEY = f"{DOMAIN}_serial_links"

_LINK_PROBLEMS = {
    "missing": "is not present",
    "busy": "is in use by another program",
    "permission": "cannot be opened: permission denied",
    "unsupported": "does not support the configured settings",
    "disconnected": "was disconnected",
    "silent": "is open, but the inverter does not answer",
}


def normalize_serial(raw: str | None) -> str | None:
    """Return a usable device identity from a QID reply, or None.

    Rejects anything that isn't a plausible serial: empty, a NAK/ACK
    token, unprintable characters, or outside the expected length band.
    """
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate or candidate in ("NAK", "ACK"):
        return None
    if not candidate.isprintable():
        return None
    if not (MIN_SERIAL_LEN <= len(candidate) <= MAX_SERIAL_LEN):
        return None
    return candidate


def generate_device_key() -> str:
    """One-time fallback identity when the serial can't be read."""
    return f"gen_{uuid.uuid4().hex}"


def find_entry_device(
    registry: dr.DeviceRegistry, entry_id: str | None, inverter_id: str
) -> dr.DeviceEntry | None:
    """Return the device `inverter_id` of one entry of this integration."""
    if entry_id is None:
        return None
    identifier = (DOMAIN, inverter_id)
    for device in dr.async_entries_for_config_entry(registry, entry_id):
        if identifier in device.identifiers:
            return device
    return None


def _poll_by_command(
    inverter_client: InverterClient,
    command_type: str,
    query_date: date | None = None,
    deadline: float | None = None,
    failures: list | None = None,
):
    """Poll every command in a group individually, off the event loop.

    Returns the group's slice of the command table (which fields each
    command is expected to answer) alongside a per-command outcome, so a
    caller can tell a genuinely parsed reply - however few fields it
    contains - from a failed one (timeout, NAK, bad frame, bad CRC). Those
    failures say nothing about whether a field is actually supported. Nor
    does a field that arrived but failed to convert - it's carried
    separately from parsed so it isn't mistaken for one that never came
    back at all.

    A NAK is carried as its own flag rather than folded into "failed": a
    device refusing a command outright is a different kind of signal from
    a timeout or a corrupt frame, even though neither counts as a
    successful poll.

    `QLD` is the one command that takes a parameter: the calendar day it
    reports on. `query_date` must be supplied by the caller (captured from
    the HA clock before this ever reaches the executor) - polling `QLD`
    without one is a caller bug, not a runtime condition, so it raises
    instead of falling back to a wall clock. The same date is attached to
    the parsed `QLD` item so the entity's `last_reset` always matches the
    day actually asked for, even if the reply arrives after midnight.

    A dropped or timed-out link is opened again for the next command. A group
    stops early if the link cannot be opened, if a late reply cannot be cleared
    from a port that stays open, or if `deadline` passes. Commands not sent are
    reported as neither answered nor refused.

    `failures` collects the reason for each request that got no usable reply.
    """
    command_defs = inverter_client.GetCommandByType(command_type)
    results = []
    group_over = False
    for command in command_defs:
        args = (command,)
        if command == 'QLD':
            if query_date is None:
                raise ValueError("QLD poll requires an explicit query_date")
            args = (command, query_date.strftime('%Y%m%d'))
        if group_over or (deadline is not None and time.monotonic() >= deadline):
            results.append((command, False, [], set(), False))
            continue
        raw = inverter_client.get_data(*args, deadline=deadline)
        if failures is not None and (
            getattr(inverter_client, "last_write_disposition", None)
            is not WriteDisposition.NOT_SENT
        ):
            failures.append(getattr(inverter_client, "last_failure", None))
        group_over = (
            getattr(inverter_client, "last_failure", None) in _LINK_UNAVAILABLE
            or getattr(inverter_client, "line_unsettled", False)
        )
        naked = raw == ["NAK"]
        ok = bool(raw) and not naked
        if ok:
            parsed = inverter_client.process_data(command, raw)
            if command == 'QLD':
                for item in parsed:
                    item['query_date'] = query_date
            failed_fields = set(inverter_client.last_field_failures)
        else:
            parsed, failed_fields = [], set()
        results.append((command, ok, parsed, failed_fields, naked))
    return command_defs, results


def poll_got_any_reply(results) -> bool:
    """True when the device answered at least one command in this poll.

    A successfully parsed reply and a NAK both count - the device spoke.
    An empty outcome (timeout, closed link, bad frame) does not.
    """
    return any(ok or naked for _, ok, _, _, naked in results)


def _apply_overlapped_the_poll_timeout(hub: "Hub", epoch_before: int, exc: BaseException) -> bool:
    """True only for a **timeout** that happened while an Apply transaction
    was live at some point since `epoch_before` was captured.

    `async_poll` does all of its work under the same connection lock an
    Apply transaction holds for its whole duration (`Hub.async_run`) - while
    Apply holds it, a queued poll performs no I/O of its own at all, it is
    simply parked waiting for the lock. So a *timeout* there proves nothing
    about the transport and must not be treated as one; any *other*
    exception type means the poll actually acquired the lock (Apply had
    already released it, or was never involved) and then genuinely failed
    on the wire - that is a real failure and must still reconnect, no
    matter what `apply_epoch` says. Suppressing it would defer recovery
    from an actual fault indefinitely instead of by one interval at worst.

    Checking `apply_pending` alone at the moment of failure is not enough
    for the timeout case either: an Apply that both starts and finishes
    inside a coordinator's 30s wait leaves the gate back at zero by the
    time the wait times out. `apply_epoch` only ever increases, so any
    change since `epoch_before` means an Apply started somewhere in
    between, whether or not it has finished yet.
    """
    if not isinstance(exc, TimeoutError):
        return False
    return hub.apply_pending or hub.apply_epoch != epoch_before


@dataclass
class FlagWriteResult:
    """Outcome of one PE/PD write, confirmed against a fresh QFLAG read.

    `ok` is the only field callers should act on for success/failure -
    it is True only when the device accepted the frame (or the letter
    was already at the requested value) *and* QFLAG agrees afterwards.
    The rest exists for building an error message.
    """

    ok: bool
    accepted: bool
    read_back: bool | None
    sent: bool


def _write_flag(inverter_client: InverterClient, letter: str, enabled: bool) -> FlagWriteResult:
    """Set one QFLAG letter and confirm it from a fresh QFLAG read.

    Rejects anything outside `WRITABLE_LETTERS` before touching the
    socket at all - this is the one place every PE/PD write goes
    through, so it is also the one place that has to refuse a letter we
    deliberately never expose, no matter who calls it or why.

    Reads QFLAG first rather than trusting whatever the entity last
    cached: that's what lets a value already changed from the front
    panel be detected instead of relying on stale in-memory state, and
    it's what makes the "don't resend an unchanged value" rule accurate
    instead of a guess. When the letter's current state already matches,
    PE/PD is never sent at all.
    """
    if letter not in WRITABLE_LETTERS:
        raise ValueError(f"{letter!r} is not an approved writable QFLAG letter")

    key = letter_to_key(letter)

    raw = inverter_client.get_data('QFLAG')
    if not raw or raw == ['NAK']:
        return FlagWriteResult(ok=False, accepted=False, read_back=None, sent=False)

    current = decode_flag_status(raw[0]).flags.get(key) if key else None
    if current == enabled:
        return FlagWriteResult(ok=True, accepted=True, read_back=current, sent=False)

    command = 'PE' if enabled else 'PD'
    reply = inverter_client.get_data(command, letter)
    accepted = reply == ['ACK']

    raw_after = inverter_client.get_data('QFLAG')
    if not raw_after or raw_after == ['NAK']:
        return FlagWriteResult(ok=False, accepted=accepted, read_back=None, sent=True)

    read_back = decode_flag_status(raw_after[0]).flags.get(key) if key else None
    ok = accepted and read_back == enabled
    return FlagWriteResult(ok=ok, accepted=accepted, read_back=read_back, sent=True)


@dataclass
class TimeSyncResult:
    """Outcome of one time-sync attempt, confirmed against a fresh QT read.

    `sent` tells apart "already in sync, nothing was written" from
    "DAT was actually sent" - both count as `ok` when the clock ends up
    within tolerance. `device_time`/`target_time` are only for building
    an error message - `ok` already accounts for the allowed tolerance
    between them.
    """

    ok: bool
    accepted: bool
    device_time: datetime | None
    target_time: datetime
    sent: bool


def _read_device_time(inverter_client: InverterClient) -> datetime | None:
    """QT reports a four-digit year where DAT takes a two-digit one - a
    documented width mismatch, not a bug - so this always returns a real
    datetime rather than a string, and any failure to get one is None."""
    raw = inverter_client.get_data('QT')
    if not raw or raw == ['NAK']:
        return None
    try:
        return datetime.strptime(raw[0], '%Y%m%d%H%M%S')
    except ValueError:
        return None


def _sync_time(inverter_client: InverterClient, target: datetime) -> TimeSyncResult:
    """Sync the device clock to local time, only writing when it has drifted.

    `target` is a naive local wall-clock value supplied by the caller
    (`Hub.async_sync_time` takes it from the HA clock) - `QT` reports the
    device's own clock with no zone, so this stays a naive-vs-naive
    comparison throughout; an aware datetime here would raise on the
    first subtraction.

    Reads QT first: if the device is already within tolerance, DAT is
    never sent at all - the same redundant-write suppression the flag
    writes use. Otherwise DAT is sent and QT is read again, and only a
    read-back within tolerance counts as success. A few seconds of
    difference either way is expected (the round trip between requests,
    plus whatever the device's own clock does in that gap) and is not
    treated as drift.
    """
    current_time = _read_device_time(inverter_client)
    if current_time is not None and abs(current_time - target) <= _TIME_SYNC_TOLERANCE:
        return TimeSyncResult(ok=True, accepted=True, device_time=current_time, target_time=target, sent=False)

    reply = inverter_client.get_data('DAT', target.strftime('%y%m%d%H%M%S'))
    accepted = reply == ['ACK']

    device_time = _read_device_time(inverter_client)
    ok = accepted and device_time is not None and abs(device_time - target) <= _TIME_SYNC_TOLERANCE
    return TimeSyncResult(ok=ok, accepted=accepted, device_time=device_time, target_time=target, sent=True)


@dataclass
class SettingWriteResult:
    """Outcome of one QPIRI-backed setting write, confirmed against a fresh
    QPIRI read.

    `read_back` is whatever the device now actually reports for that
    field, decoded the same way the sensor platform decodes it (label
    text for an enum, a float for a voltage, an int for a current) - never
    the value that was asked for. `ok` is the only field callers should
    act on for success/failure; the rest exists for building an error
    message, the same shape as `FlagWriteResult`.

    `ok` is the read-back matching `target_value` on its own (D048) -
    an `accepted=False` does not veto it, since a set command is only
    ever sent for a field that is genuinely changing and a matching
    read-back afterward cannot be a coincidence. `accepted` is kept for
    the error message, not as a second gate.

    `snapshot`/`snapshot_parsed` carry the fresh QPIRI read taken to
    confirm this write (the full param->value map, and the same parsed
    list shape the settings coordinator's own poll produces) - present
    whenever that read succeeded, regardless of whether the write itself
    was confirmed, so a caller can merge current device state into the
    coordinator even after a NAK or mismatch.

    `before` is the field's value from the QPIRI read taken *before* the
    write attempt - the last value this call can vouch for. It matters
    specifically when `read_back` is None: that means the confirming
    read failed, not that the field is actually unset, and a caller
    needs a real "last known" value to report instead of the target it
    can no longer confirm.
    """

    ok: bool
    accepted: bool
    read_back: object
    sent: bool
    snapshot: dict[str, object] | None = None
    snapshot_parsed: list | None = None
    before: object = None


def _read_qpiri_snapshot(inverter_client: InverterClient) -> tuple[dict[str, object] | None, list | None]:
    """Fresh decoded QPIRI, as both a param->value map and the parsed list.

    None, None if the read failed or was refused. Shares the same
    decoding sensor.py's own QPIRI poll uses, so a value compared here
    always means the same thing it would mean on a sensor - no separate
    raw-index table to keep in step with the JSON.
    """
    raw = inverter_client.get_data('QPIRI')
    if not raw or raw == ['NAK']:
        return None, None
    parsed = inverter_client.process_data('QPIRI', raw)
    return {item['param']: item['value'] for item in parsed}, parsed


def _write_qpiri_setting(
    inverter_client: InverterClient,
    command: str,
    param: str,
    field_name: str,
    target_value: object,
) -> SettingWriteResult:
    """Set one QPIRI-backed field and confirm it from a fresh QPIRI read.

    Reads QPIRI first, exactly like `_write_flag` reads QFLAG first: lets a
    value already changed from the front panel be detected instead of
    trusting stale in-memory state, and makes the "don't resend an
    unchanged value" rule accurate. When the field already matches, the
    set command is never sent at all.
    """
    before, before_parsed = _read_qpiri_snapshot(inverter_client)
    if before is None or field_name not in before:
        return SettingWriteResult(ok=False, accepted=False, read_back=None, sent=False)

    if before[field_name] == target_value:
        return SettingWriteResult(
            ok=True, accepted=True, read_back=before[field_name], sent=False,
            snapshot=before, snapshot_parsed=before_parsed, before=before[field_name],
        )

    reply = inverter_client.get_data(command, param)
    accepted = reply == ['ACK']

    after, after_parsed = _read_qpiri_snapshot(inverter_client)
    if after is None or field_name not in after:
        return SettingWriteResult(
            ok=False, accepted=accepted, read_back=None, sent=True, before=before[field_name],
        )

    read_back = after[field_name]
    ok = read_back == target_value
    return SettingWriteResult(
        ok=ok, accepted=accepted, read_back=read_back, sent=True,
        snapshot=after, snapshot_parsed=after_parsed, before=before[field_name],
    )


def _read_amp_list(inverter_client: InverterClient, command: str) -> list[str]:
    """Raw space-separated allow-list from QMCHGCR/QMUCHGCR, or [] if the
    device didn't answer with anything usable. Never a hardcoded list -
    an empty result here means the corresponding select must not exist."""
    raw = inverter_client.get_data(command)
    if not raw or raw == ['NAK']:
        return []
    return [item for item in raw if item]


class LinkCheckFailure(Enum):
    """Why a link check did not find an inverter."""

    OPEN_FAILED = "open_failed"
    NO_ANSWER = "no_answer"
    INVALID_ANSWER = "invalid_answer"


@dataclass(frozen=True)
class LinkCheck:
    """Result of checking whether an inverter answers on a connection.

    `open_reason` is set only for OPEN_FAILED. It is a `TransportOpenError` reason, or
    "closed" if the hub is already shut down. `serial` is None if the device gave no
    usable serial number.
    """

    failure: LinkCheckFailure | None = None
    open_reason: str | None = None
    serial: str | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None


def _is_mode_reply(client: InverterClient, reply: list[str]) -> bool:
    modes = client.GetCommandList()['QMOD']['0']['complex_params']['params'][0]['value']
    return len(reply) == 1 and reply[0] in modes


def answers_mode_query(client: InverterClient, deadline: float | None = None) -> bool:
    """True if a well-formed QMOD reply comes back. Blocking."""
    return _is_mode_reply(client, client.get_data('QMOD', deadline=deadline))


def check_inverter(client: InverterClient, deadline: float | None = None) -> LinkCheck:
    """Require a valid QMOD reply, then read the serial number.

    Blocking. The caller has to close the link.
    """
    if not client.open(deadline):
        return LinkCheck(LinkCheckFailure.OPEN_FAILED, client.last_open_error or "other")

    reply = client.get_data('QMOD', allow_open=False, deadline=deadline)
    if client.last_failure in _SILENT_FAILURES:
        return LinkCheck(LinkCheckFailure.NO_ANSWER)
    if not _is_mode_reply(client, reply):
        return LinkCheck(LinkCheckFailure.INVALID_ANSWER)

    reply = client.get_data('QID', allow_open=False, deadline=deadline)
    return LinkCheck(serial=normalize_serial(reply[0] if reply else None))


class _LinkReport:
    """Log a serial port problem once, then only from time to time."""

    def __init__(self, target: str) -> None:
        self._target = target
        self._problem: str | None = None
        self._logged_at = 0.0

    def update(
        self, problem: tuple[str, str] | None, connected: bool, answered: bool
    ) -> None:
        if problem is None:
            # An open port does not mean the inverter answers again.
            recovered = answered if self._problem == "silent" else connected
            if recovered and self._problem is not None:
                _LOGGER.info("Serial port %s is working again", self._target)
                self._problem = None
            return

        reason, detail = problem
        # An unplugged port is reported as missing on the next attempt. Keep it as the
        # same problem so it is not logged twice.
        if reason == "missing" and self._problem == "disconnected":
            reason = "disconnected"
        now = time.monotonic()
        if reason == self._problem and now - self._logged_at < LINK_REMINDER_INTERVAL_S:
            return
        self._problem = reason
        self._logged_at = now
        _LOGGER.warning(
            "Serial port %s %s (%s)",
            self._target, _LINK_PROBLEMS.get(reason, "cannot be opened"), detail,
        )


class InverterSettingsCoordinator(DataUpdateCoordinator):
    """Polls the 'conf' command group (QPIRI, plus identity commands) on a
    shared 600-second interval.

    Created once in __init__.py, before any platform is set up, and handed
    out from there as hub.settings_coordinator - the sensor, select and
    number platforms all read from this same coordinator instead of
    polling QPIRI again on their own.
    """

    def __init__(self, hass, hub, inverter):
        super().__init__(
            hass,
            _LOGGER,
            name="Inverter Settings Coordinator",
            update_interval=timedelta(seconds=600),
        )
        self.hub = hub
        self.inverter = inverter
        self.absence_tracker = None
        self._polled_once = False
        # The most recent successful poll's raw (command_defs, results), so
        # a consumer that attaches after the first refresh already ran
        # (sensor.py's own FieldAbsenceTracker) can still observe it.
        self.last_command_defs: dict = {}
        self.last_results: list = []

    async def _async_update_data(self):
        # A battery-profile Apply is running against the same connection
        # lock; joining that queue here would tie up this poll for as
        # long as the whole transaction takes, then fail the moment it's
        # done as the lock gets pulled out from under a completed cycle.
        # Republishing the last known data is a no-op update, not a miss.
        if self.hub.apply_pending:
            return self.data
        apply_epoch = self.hub.apply_epoch

        # Set before waiting for the connection lock, so the wait counts too.
        deadline = time.monotonic() + POLL_BUDGET_S

        try:
            async with asyncio.timeout(30):
                command_defs, results = await self.hub.async_poll('conf', deadline=deadline)
                # Setup has already tried once before the first cycle.
                if self._polled_once and getattr(self.hub, "metadata_pending", False):
                    # If the last command got no reply, the link is closed. Reopen it
                    # only if the device answered something in this poll.
                    if poll_got_any_reply(results):
                        await self.hub.async_connect(deadline)
                    if self.hub.needs_metadata:
                        await self.hub.async_hydrate_metadata(deadline)
                        if not self.hub.metadata_pending:
                            self.hub.async_update_device_registry()
        except Exception as exc:
            if _apply_overlapped_the_poll_timeout(self.hub, apply_epoch, exc):
                # This was a timeout while an Apply started - and, on this
                # path, may already have finished - while this poll was
                # queued behind the connection lock. Same no-op-update
                # handling as the up-front skip above, not a transport
                # failure: reconnecting here would tear down a socket the
                # Apply itself is done with, or still needs.
                return self.data
            _LOGGER.error("Inverter settings update failed: %s", exc)
            await self.inverter.reconnect()
            raise UpdateFailed(str(exc)) from exc

        self._polled_once = True
        self.last_command_defs, self.last_results = command_defs, results
        if self.absence_tracker is not None:
            self.absence_tracker.observe(command_defs, results)

        return [item for _, _ok, parsed, *_ in results for item in parsed]


class InverterDataCoordinator(DataUpdateCoordinator):
    """Polls the 'data' command group (QPIGS, QMOD, QPIWS, QFLAG, QET, QLT,
    QLD, QPIGS2) on a shared 7-second interval.

    Created once in __init__.py, before any platform is set up, and handed
    out from there as hub.data_coordinator - every platform that needs one
    of these fields reads from this same coordinator instead of polling
    again. QFLAG is why that matters here specifically: the toggle
    switches discover themselves from the exact same reply the flag_status
    sensor already gets, rather than running a second independent poller
    of the same command over the 2400-baud link.
    """

    def __init__(
        self,
        hass,
        hub,
        inverter,
        *,
        require_reply_at_setup: bool = False,
        setup_deadline: float | None = None,
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Name of the data. For logging purposes.
            name="Inverter Data Coordinator",
            # Polling interval. Will only be polled if there are subscribers.
            update_interval=timedelta(seconds=7),
        )
        self.hub = hub
        self.inverter = inverter
        self.absence_tracker = None
        # The most recent successful poll's raw (command_defs, results), so
        # a consumer that attaches after the first refresh already ran
        # (e.g. sensor.py's own FieldAbsenceTracker) can still observe it.
        self.last_command_defs: dict = {}
        self.last_results: list = []
        # Setup asks for at least one real reply before the entry is
        # considered ready. Cleared after that first useful poll so a
        # later empty cycle stays a soft failure (reconnect next time)
        # instead of taking the integration down.
        self._require_reply_at_setup = require_reply_at_setup
        # Limits the first poll to the time left for this setup attempt.
        self._setup_deadline = setup_deadline

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """
        # Captured here, before anything reaches the executor, so QLD's
        # query date and its entity's last_reset always agree with the HA
        # calendar day this poll actually started on - not the process
        # timezone, and not whatever day it happens to be by the time the
        # reply comes back.
        query_date = dt_util.now().date()

        # Same reasoning as InverterSettingsCoordinator: a pending Apply
        # holds the connection lock for the length of a whole verified
        # transaction, not one command - waiting it out here would delay
        # this cycle by 10-25s and then still fail on a stale lock wait.
        if self.hub.apply_pending:
            return self.data
        apply_epoch = self.hub.apply_epoch
        was_online = self.hub.online

        # Set before waiting for the connection lock, so the wait counts too.
        deadline = time.monotonic() + POLL_BUDGET_S
        if self._setup_deadline is not None:
            deadline = min(deadline, self._setup_deadline)
            self._setup_deadline = None

        try:
            async with asyncio.timeout(30):
                command_defs, results = await self.hub.async_poll(
                    'data', query_date, deadline=deadline
                )

        except Exception as exc:
            if _apply_overlapped_the_poll_timeout(self.hub, apply_epoch, exc):
                return self.data
            _LOGGER.error("Inverter data update failed: %s", exc)
            await self.inverter.reconnect()
            raise UpdateFailed(str(exc)) from exc

        # This 7s cycle is what actually reconnects the socket - get_data()
        # dials again on its own the moment it finds itself disconnected,
        # well before this settings-bound entities' own 600s coordinator
        # would notice. Availability for number/select entities follows
        # that same socket flag directly, not this coordinator's data, so
        # without a nudge here they would keep showing stale unavailability
        # for up to the rest of that 600s window even though the
        # connection is already back. One request, only on the edge where
        # this poll is the one that brought it back - never a periodic
        # addition to the link.
        if not was_online and self.hub.online:
            settings_coordinator = getattr(self.hub, "settings_coordinator", None)
            if settings_coordinator is not None:
                self.hass.async_create_task(settings_coordinator.async_request_refresh())
        elif (
            was_online
            and not self.hub.online
            and getattr(self.hub, "connection_type", None) == CONNECTION_TYPE_SERIAL
        ):
            # Otherwise entities of the settings coordinator would look available
            # until its next update.
            settings_coordinator = getattr(self.hub, "settings_coordinator", None)
            if settings_coordinator is not None:
                settings_coordinator.async_update_listeners()

        self.last_command_defs, self.last_results = command_defs, results
        if self.absence_tracker is not None:
            self.absence_tracker.observe(command_defs, results)

        if self._require_reply_at_setup and not poll_got_any_reply(results):
            raise UpdateFailed("Inverter did not answer any poll command")

        self._require_reply_at_setup = False
        return [item for _, _ok, parsed, *_ in results for item in parsed]


class Hub:
    """Owns the inverter socket and serializes access to it.

    Construction is cheap and does no I/O; call `async_connect` to open
    the connection. Every client call goes through `async_run`, which
    holds a single lock for the whole call so two coordinators (or a
    coordinator and a switch) never touch the socket at the same time.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        connection: ConnectionConfig,
        device_key: str | None = None,
        device_key_source: str | None = None,
        *,
        entry_id: str | None = None,
    ) -> None:
        """Init hub."""
        self._connection = connection
        self._hass = hass
        # None for a hub that only tests a connection.
        self._entry_id = entry_id
        self._lock = asyncio.Lock()
        self.inverter_client = InverterClient.for_connection(connection)
        self._device_key_source = device_key_source
        # A counter, not a flag: when several transactions need the connection to
        # themselves, the first one to finish must not allow polling while another is
        # still running.
        self._exclusive_gate = 0
        # Goes up once for each such transaction and never down. The counter above may
        # be zero again by the time a coordinator checks it; see
        # `_apply_overlapped_the_poll_timeout`.
        self._exclusive_epoch = 0
        # Set while the port is released for a reload with new settings.
        self._release_timer = None
        self._closed = False
        # Set while the serial port works but the inverter does not answer.
        self._unanswered = False
        self._link_report: _LinkReport | None = None
        if isinstance(connection, SerialConnection):
            # Stored outside the hub so setup retries do not log it again.
            reports = hass.data.setdefault(_LINK_REPORTS_KEY, {})
            target = connection.port
            self._link_report = reports.setdefault(target, _LinkReport(target))
        self.inverters = [
            # Without a stored identity the hub is only testing a connection.
            Inverter(device_key or slug_part(self.display_target), "Inverter", self),
        ]
        # Set by __init__.py right after construction, before any platform
        # is set up - see InverterDataCoordinator's docstring for why it is
        # created once here rather than per-platform.
        self.data_coordinator: InverterDataCoordinator | None = None
        # Same idea, for the 'conf' group.
        self.settings_coordinator: InverterSettingsCoordinator | None = None

    @property
    def hub_id(self) -> str:
        """ID for hub."""
        return self.inverters[0].inverter_id

    @property
    def connection(self) -> ConnectionConfig:
        return self._connection

    @property
    def connection_type(self) -> str:
        if isinstance(self._connection, SerialConnection):
            return CONNECTION_TYPE_SERIAL
        return CONNECTION_TYPE_NETWORK

    @property
    def display_target(self) -> str:
        """Endpoint as shown to the user."""
        return display_target(self._connection)

    @property
    def device_key_source(self) -> str | None:
        """How the current device identity was obtained ('qid' or 'generated')."""
        return self._device_key_source

    @property
    def online(self) -> bool:
        """True while the link is open and the inverter is not known to be silent."""
        return self.inverter_client.connected and not self._unanswered

    @property
    def apply_pending(self) -> bool:
        """True while a transaction needs the connection to itself.

        That is a battery-profile Apply or a probe of new settings, queued
        or in flight, and the wait for the reload after a successful probe.
        Both coordinators check this before waiting on the connection
        lock, not after, so a poll never queues behind a transaction that
        can realistically take 10-25s on this link and then fail on a
        lock it no longer needs.
        """
        return self._exclusive_gate > 0 or self.port_released

    @property
    def apply_epoch(self) -> int:
        """Count of such transactions started so far, never decreasing.

        A coordinator captures this before waiting on the connection lock;
        if it has changed by the time a failure is handled, a transaction
        overlapped the wait even if `apply_pending` is already back to
        False.
        """
        return self._exclusive_epoch

    @property
    def port_released(self) -> bool:
        """True while the port is kept closed for a reload."""
        return self._release_timer is not None

    async def async_run(self, func, *args):
        """Run one client call under the connection lock, off the event loop.

        The executor thread behind `func` cannot be interrupted once it has
        started, so a cancellation reaching this coroutine must not let the
        lock go before that thread actually returns - otherwise the next
        waiter starts a second job against the same socket while the first
        one is still using it. `asyncio.shield` keeps a cancellation from
        touching the job itself; once the job has genuinely finished, the
        original cancellation is re-raised.
        """
        async with self._lock:
            job = self._hass.async_add_executor_job(func, *args)
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                while not job.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait([job])
                with contextlib.suppress(BaseException):
                    job.exception()
                raise

    async def _async_run_watched(self, func, *args, answered=None):
        """Run `async_run`, then log the state of the serial port."""
        if self._link_report is None:
            return await self.async_run(func, *args)
        client = self.inverter_client

        def _job():
            client.link_problem = None
            result = func(*args)
            return result, client.link_problem, client.connected

        result, problem, connected = await self.async_run(_job)
        self._link_report.update(
            problem, connected, answered is not None and answered(result)
        )
        return result

    async def async_connect(self, deadline: float | None = None) -> None:
        """Open the connection. No-op when the socket is already live."""
        await self._async_run_watched(self.inverter_client.open, deadline)

    @property
    def metadata_pending(self) -> bool:
        """True while some model or firmware field has not been requested yet."""
        return getattr(self.inverter_client, "metadata_pending", False)

    @property
    def needs_metadata(self) -> bool:
        """True if connected and some fields have not been requested yet."""
        return self.online and self.metadata_pending

    async def async_hydrate_metadata(self, deadline: float | None = None) -> None:
        """Read model and firmware over the open connection. Never raises."""
        if deadline is None:
            deadline = time.monotonic() + POLL_BUDGET_S
        await self.async_run(self.inverter_client.hydrate_metadata, deadline)

    async def async_resume_metadata(self, deadline: float) -> None:
        """Continue an interrupted metadata read if there is time before `deadline`."""
        if not self.metadata_pending or time.monotonic() >= deadline:
            return
        await self.async_connect(deadline)
        await self.async_hydrate_metadata(deadline)

    @callback
    def registered_name(self, inverter_id: str) -> str | None:
        """Name of this inverter in the device registry."""
        device = find_entry_device(
            dr.async_get(self._hass), self._entry_id, inverter_id
        )
        return device.name if device else None

    @callback
    def async_update_device_registry(self) -> None:
        """Update the registry with model and firmware data read late.

        Home Assistant keeps a name set by the user separately, and entity ids do not
        change.
        """
        registry = dr.async_get(self._hass)
        device = find_entry_device(registry, self._entry_id, self.hub_id)
        if device is None:
            return
        info = self.inverters[0].device_info
        registry.async_update_device(
            device.id,
            **{
                key: info[key]
                for key in ("name", "model", "hw_version", "sw_version")
                if key in info
            },
        )

    async def async_close(self) -> None:
        """Close the connection for good after the running call ends.

        Later calls cannot reopen it, so the port is free for the next user.
        """
        self._closed = True
        client = self.inverter_client

        def _shut():
            client.open_forbidden = True
            client.disconnect()

        try:
            await self.async_run(_shut)
        finally:
            self._cancel_release_timer()

    async def async_reconnect(self) -> None:
        """Reconnect under the same lock. Never raises."""
        await self._async_run_watched(self.inverter_client.reconnect)

    async def async_check_inverter(self) -> LinkCheck:
        """Run `check_inverter` on this hub's own link."""

        def _check():
            return check_inverter(self.inverter_client, time.monotonic() + POLL_BUDGET_S)

        return await self.async_run(_check)

    async def async_probe_in_place(self, candidate: ConnectionConfig) -> LinkCheck:
        """Test new settings on the port or address this hub is using.

        If the test succeeds, the link stays closed until a reload closes the hub,
        `async_resume` is called or PORT_RELEASE_TIMEOUT_S passes. If it fails, the
        current settings are restored before returning.
        """
        client = self.inverter_client
        replacement = InverterClient.for_connection(candidate)
        started = []

        def _probe():
            started.append(True)
            if self._closed:
                return LinkCheck(LinkCheckFailure.OPEN_FAILED, "closed")
            client.open_forbidden = False
            client.disconnect()
            result = None
            try:
                result = check_inverter(replacement, time.monotonic() + POLL_BUDGET_S)
            finally:
                # The link cannot be opened twice, so close it first.
                replacement.disconnect()
                if result is None or not result.ok:
                    client.open()
            return result

        result = None
        self._exclusive_gate += 1
        self._exclusive_epoch += 1
        try:
            result = await self.async_run(_probe)
        finally:
            self._exclusive_gate -= 1
            # Cancelled while waiting for the lock, so nothing was changed.
            if started:
                if result is not None and result.ok:
                    self._release_port()
                else:
                    self.async_resume()
        return result

    @callback
    def async_resume(self) -> None:
        """Reopen the port after a successful test that is not followed by a reload."""
        self._cancel_release_timer()
        self.inverter_client.open_forbidden = self._closed

    def _release_port(self) -> None:
        if self._closed:
            return
        self._cancel_release_timer()
        self.inverter_client.open_forbidden = True
        self._release_timer = async_call_later(
            self._hass, PORT_RELEASE_TIMEOUT_S, self._async_release_expired
        )

    @callback
    def _async_release_expired(self, _now) -> None:
        _LOGGER.debug("No reload followed; resuming on %s", self.display_target)
        self.async_resume()

    def _cancel_release_timer(self) -> None:
        timer, self._release_timer = self._release_timer, None
        if timer is not None:
            timer()

    async def async_poll(
        self,
        command_type: str,
        query_date: date | None = None,
        *,
        deadline: float | None = None,
    ):
        """Poll a command group, returning per-command success and parsed fields.

        `query_date` is only meaningful for the `data` group's `QLD`
        command; every other command ignores it.
        """
        if self._link_report is None:
            return await self.async_run(
                _poll_by_command, self.inverter_client, command_type, query_date, deadline
            )
        return await self._async_run_watched(
            self._poll_serial,
            command_type,
            query_date,
            deadline,
            answered=lambda result: poll_got_any_reply(result[1]),
        )

    def _poll_serial(
        self, command_type: str, query_date: date | None, deadline: float | None
    ):
        """Poll a group and detect an inverter that does not answer at all.

        Blocking. A serial port stays open even if nothing comes from it, so it is
        closed after a group with no reply. The client still handles late replies
        after that.
        """
        client = self.inverter_client
        failures: list = []
        command_defs, results = _poll_by_command(
            client, command_type, query_date, deadline, failures
        )
        # A damaged reply still shows that something is answering.
        if poll_got_any_reply(results) or CommFailure.PROTOCOL in failures:
            self._unanswered = False
        elif failures.count(CommFailure.TIMEOUT) >= MIN_UNANSWERED_REQUESTS:
            self._unanswered = True
            client.note_link_problem("silent", "no reply to any request")
            client.disconnect()
        return command_defs, results

    async def async_write_flag(self, letter: str, enabled: bool) -> FlagWriteResult:
        """Set one QFLAG letter and confirm it, under the same lock as polling."""
        return await self.async_run(_write_flag, self.inverter_client, letter, enabled)

    async def async_sync_time(self) -> TimeSyncResult:
        """Sync the device clock to local time; sends DAT only if it drifted.

        The target is a naive HA-local wall clock, captured here on the
        async side rather than inside the executor job - `QT` has no zone
        of its own, so this is deliberately not `dt_util.now()`'s aware
        value.
        """
        target = dt_util.now().replace(tzinfo=None, microsecond=0)
        return await self.async_run(_sync_time, self.inverter_client, target)

    async def async_write_qpiri_setting(
        self, command: str, param: str, field_name: str, target_value: object
    ) -> SettingWriteResult:
        """Set one QPIRI-backed field and confirm it, under the same lock as polling."""
        result = await self.async_run(
            _write_qpiri_setting, self.inverter_client, command, param, field_name, target_value
        )
        if result.snapshot_parsed:
            self._merge_settings_snapshot(result.snapshot_parsed)
        return result

    def _merge_settings_snapshot(self, parsed: list) -> None:
        """Publish a QPIRI snapshot already read (by a T18 write or an
        Apply transaction) into the settings coordinator without a new
        wire poll, so other entities - especially the profile select -
        see current state immediately instead of waiting up to 600s for
        the next scheduled 'conf' refresh.

        Fields the snapshot doesn't cover (none, in practice - QPIRI is
        read whole) are kept from whatever the coordinator already had.
        """
        coordinator = self.settings_coordinator
        if coordinator is None or not parsed:
            return
        fresh_params = {item.get('param') for item in parsed}
        kept = [item for item in (coordinator.data or ()) if item.get('param') not in fresh_params]
        coordinator.async_set_updated_data([*kept, *parsed])

    async def async_apply_battery_profile(self, profile: dict) -> ApplyResult:
        """Apply a battery profile as one serialized, best-effort-rollback
        transaction (see `battery_apply.apply_battery_profile`).

        The gate is raised before the connection lock is even requested,
        and lowered in `finally` regardless of outcome - success, NAK,
        timeout, exception, or cancellation. The final confirmed QPIRI
        snapshot (if any was obtained) is merged into the settings
        coordinator the same way an individual T18 write's is.
        """
        self._exclusive_gate += 1
        self._exclusive_epoch += 1
        try:
            result = await self.async_run(apply_battery_profile, self.inverter_client, profile)
        finally:
            self._exclusive_gate -= 1
        if result.final_snapshot_parsed:
            self._merge_settings_snapshot(result.final_snapshot_parsed)
        return result

    async def async_read_amp_list(self, command: str) -> list[str]:
        """Read a QMCHGCR/QMUCHGCR allow-list, under the same lock as polling."""
        return await self.async_run(_read_amp_list, self.inverter_client, command)

    async def test_connection(self) -> bool:
        """Test connectivity with inverter."""
        await self.async_connect()
        if not self.inverter_client.connected:
            return False
        return bool(await self.async_run(self.inverter_client.get_mode))


class Inverter:
    """Inverter device wrapper used by HA entities."""

    def __init__(self, inverterid: str, name: str, hub: Hub) -> None:
        """Init inverter."""
        self._id = inverterid
        self.hub = hub
        self.name = name

    @property
    def inverter_id(self) -> str:
        """Return ID for inverter."""
        return self._id

    async def reconnect(self) -> None:
        """Reconnect via the hub, used by coordinators after a failed poll."""
        await self.hub.async_reconnect()

    @property
    def online(self) -> bool:
        """Return True if the inverter connection is up."""
        return self.hub.inverter_client.connected

    @property
    def device_info(self) -> DeviceInfo:
        """HA device registry entry, shared by every entity of this inverter.

        Only fields we actually have a value for are set - a field the
        device hasn't answered yet (or never will, on this model) must
        show up as absent, not as an empty string or "Unknown".

        manufacturer is the one exception: it is set to None rather than
        left out. The device registry only overwrites a field when the
        key is present; an absent key leaves whatever was written on a
        previous version untouched. Explicitly passing None is how a
        field gets cleared, which matters here because older releases of
        this integration used to write a hardcoded brand string that no
        longer applies - the protocol has no vendor/brand command, and
        QGMN is a model-family code shared across different retail
        brands on the same hardware, not proof of who built this unit.
        """
        client = self.hub.inverter_client
        info: DeviceInfo = {
            "identifiers": {(DOMAIN, self._id)},
            "manufacturer": None,
        }

        # QMN is the model string; QGMN falls back to it when QMN is blank.
        model = client.model or client.model_general
        info["name"] = model or self.name
        # Until the model is known, keep a better name that is already registered.
        known = None
        registered_name = getattr(self.hub, "registered_name", None)
        if registered_name and not client.model:
            if not model or client.identity_pending("model"):
                known = registered_name(self._id)
        if known and known != self.name:
            info["name"] = known
        elif model:
            info["model"] = model

        # QGMN's decoded text describes the hardware family (e.g. "AXPERT
        # KING"), so it belongs in hw_version, not among the firmware
        # values below.
        if client.model_general:
            info["hw_version"] = client.model_general

        # Labels match the WatchPower app on KING: QVFW2/QVFW3 are the two
        # SCC firmware versions (PDF wording differs). Bluetooth CPU comes
        # from VERFW:, not from QVFW2. Attribute names for QVFW2/QVFW3 stay
        # put so entity unique_ids are unchanged.
        sw_parts = []
        if client.cpu_firmware:
            sw_parts.append(f"CPU {client.cpu_firmware}")
        if client.bt_firmware:
            sw_parts.append(f"SCC1 {client.bt_firmware}")
        if client.panel_firmware:
            sw_parts.append(f"SCC2 {client.panel_firmware}")
        if getattr(client, "ble_firmware", ""):
            sw_parts.append(f"BT {client.ble_firmware}")
        if sw_parts:
            info["sw_version"] = " / ".join(sw_parts)

        if self.hub.device_key_source == "qid":
            info["serial_number"] = self._id

        return info
