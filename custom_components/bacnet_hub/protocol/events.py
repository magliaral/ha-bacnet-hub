"""Alarms and events of a device: GetEventInformation and AcknowledgeAlarm
(ASHRAE 135, clauses 13.5 and 13.12).

``read_event_information`` asks a device for the objects whose event state
is not normal or that wait for an acknowledgment. The device answers in
pages; each further page starts after the last object of the one before, at
most ``MAX_PAGES`` pages. ``acknowledge_alarm`` acknowledges one transition
of one object with exactly one request; the hub never repeats it.

Requests are admitted with the caller's request class (see
protocol.throttle).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bacpypes3.apdu import (
    AcknowledgeAlarmRequest,
    ErrorPDU,
    GetEventInformationACK,
    GetEventInformationRequest,
    RejectPDU,
    RejectReason,
)
from bacpypes3.basetypes import DateTime, ErrorCode, EventState, TimeStamp
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import CharacterString, ObjectIdentifier

from .errors import _error_class_and_code

MAX_PAGES = 50

# Positions in acknowledgedTransitions, eventTimestamps and eventPriorities.
TRANSITIONS = ("to-offnormal", "to-fault", "to-normal")
TO_OFFNORMAL, TO_FAULT, TO_NORMAL = range(3)

NORMAL = "normal"
FAULT = "fault"
LIFE_SAFETY_ALARM = "life-safety-alarm"


class EventInformationUnsupported(Exception):
    """The device does not implement GetEventInformation: it rejected the
    service as unrecognized or denied the request."""


def unsupported_answer(err: BaseException) -> bool:
    """The answer says the device does not offer the service at all; any
    other failure (timeout, abort, other errors) may pass."""
    if isinstance(err, RejectPDU):
        return err.apduAbortRejectReason == RejectReason.unrecognizedService
    if isinstance(err, ErrorPDU):
        return _error_class_and_code(err)[1] == ErrorCode.serviceRequestDenied
    return False


@dataclass(frozen=True)
class EventSummary:
    """One object of a GetEventInformation answer."""

    object_identifier: ObjectIdentifier
    event_state: str
    # Per transition (TRANSITIONS order): acknowledged, its timestamp as the
    # device sent it (needed to acknowledge it) and its priority.
    acknowledged: tuple[bool, bool, bool]
    timestamps: tuple[TimeStamp | None, TimeStamp | None, TimeStamp | None]
    priorities: tuple[int | None, int | None, int | None]
    notify_type: str

    @property
    def unacknowledged(self) -> tuple[str, ...]:
        return tuple(name for name, acked in zip(TRANSITIONS, self.acknowledged) if not acked)

    @property
    def transition(self) -> int:
        """The transition that led into the current event state."""
        return transition_into(self.event_state)


def transition_into(event_state: str) -> int:
    if event_state == NORMAL:
        return TO_NORMAL
    if event_state == FAULT:
        return TO_FAULT
    return TO_OFFNORMAL


def _three(values: Any, convert: Any) -> tuple[Any, Any, Any]:
    items = list(values or [])[:3]
    items += [None] * (3 - len(items))
    return tuple(None if item is None else convert(item) for item in items)  # type: ignore[return-value]


def _summary(raw: Any) -> EventSummary:
    acked = list(raw.acknowledgedTransitions or [])
    acked += [1] * (3 - len(acked))
    return EventSummary(
        object_identifier=ObjectIdentifier(raw.objectIdentifier),
        event_state=str(EventState(raw.eventState)),
        acknowledged=tuple(bool(bit) for bit in acked[:3]),  # type: ignore[arg-type]
        timestamps=_three(raw.eventTimestamps, lambda stamp: stamp),
        priorities=_three(raw.eventPriorities, int),
        notify_type=str(raw.notifyType),
    )


async def read_event_information(
    app: Any, address: str, *, max_pages: int = MAX_PAGES
) -> tuple[list[EventSummary], bool]:
    """The device's event summaries and whether they are complete (False
    when the device had more than ``max_pages`` pages or a page did not move
    on). Raises EventInformationUnsupported, and any other failure of a
    request as bacpypes3 or the throttle raise it."""
    summaries: list[EventSummary] = []
    last: ObjectIdentifier | None = None
    for _ in range(max_pages):
        request = GetEventInformationRequest(destination=Address(address))
        if last is not None:
            request.lastReceivedObjectIdentifier = last
        try:
            answer = await app.request(request)
        except (ErrorPDU, RejectPDU) as err:
            if unsupported_answer(err):
                raise EventInformationUnsupported from err
            raise
        if not isinstance(answer, GetEventInformationACK):
            raise TypeError(f"unexpected answer {type(answer).__name__}")
        page = [_summary(raw) for raw in (answer.listOfEventSummaries or [])]
        summaries.extend(page)
        if not answer.moreEvents:
            return summaries, True
        if not page or page[-1].object_identifier == last:
            return summaries, False
        last = page[-1].object_identifier
    return summaries, False


async def acknowledge_alarm(
    app: Any,
    address: str,
    summary: EventSummary,
    transition: int,
    *,
    process_identifier: int,
    source: str,
    offnormal_state: str | None = None,
) -> None:
    """Acknowledge one transition of an object with exactly one request.

    The device identifies the transition by the acknowledged event state
    and checks the timestamp against its own. For to-offnormal the current
    event state is sent while the object is still off normal (it may be
    high-limit, low-limit or life-safety-alarm); after a return to normal
    the device no longer tells which off-normal state it was:
    ``offnormal_state``, the one the caller saw last, or else offnormal.
    """
    if transition == TO_NORMAL:
        state = NORMAL
    elif transition == TO_FAULT:
        state = FAULT
    elif summary.event_state not in (NORMAL, FAULT):
        state = summary.event_state
    else:
        state = offnormal_state or "offnormal"
    stamp = summary.timestamps[transition]
    if stamp is None:
        raise ValueError(f"{summary.object_identifier}: no timestamp for {TRANSITIONS[transition]}")
    request = AcknowledgeAlarmRequest(
        acknowledgingProcessIdentifier=int(process_identifier),
        eventObjectIdentifier=summary.object_identifier,
        eventStateAcknowledged=EventState(state),
        timestamp=stamp,
        acknowledgmentSource=CharacterString(source),
        timeOfAcknowledgment=TimeStamp(datetime=DateTime.now()),
        destination=Address(address),
    )
    await app.request(request)


def timestamp_text(stamp: TimeStamp | None) -> str | int | None:
    """A timestamp for attributes and events: date and time in the device's
    local time, a time of day, or a sequence number; None if unspecified."""
    if stamp is None:
        return None
    # Special values (wildcards) raise ValueError.
    if stamp.datetime is not None:
        try:
            return stamp.datetime.datetime.isoformat(timespec="seconds")
        except (TypeError, ValueError):
            return None
    if stamp.time is not None:
        try:
            return stamp.time.time.isoformat(timespec="seconds")
        except (TypeError, ValueError):
            return None
    if stamp.sequenceNumber is not None:
        return int(stamp.sequenceNumber)
    return None
