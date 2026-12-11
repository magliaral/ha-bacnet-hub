"""protocol.events: GetEventInformation pages, unsupported answers, one
AcknowledgeAlarm per transition, timestamps."""

from __future__ import annotations

from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    AcknowledgeAlarmRequest,
    Error,
    GetEventInformationACK,
    GetEventInformationRequest,
    RejectPDU,
    RejectReason,
    SimpleAckPDU,
)
from bacpypes3.basetypes import (
    DateTime,
    EventState,
    EventTransitionBits,
    GetEventInformationEventSummary,
    NotifyType,
    TimeStamp,
)
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Date, ObjectIdentifier, Time

from custom_components.bacnet_hub.protocol.events import (
    MAX_PAGES,
    TO_FAULT,
    TO_NORMAL,
    TO_OFFNORMAL,
    EventInformationUnsupported,
    EventSummary,
    acknowledge_alarm,
    read_event_information,
    timestamp_text,
    unsupported_answer,
)

ADDRESS = "192.0.2.10"


def stamp(minute: int) -> TimeStamp:
    return TimeStamp(datetime=DateTime(date=Date((126, 12, 11, 5)), time=Time((10, minute, 0, 0))))


def raw_summary(objid: str, state: str = "offnormal", acked: tuple[int, int, int] = (0, 1, 1)) -> Any:
    return GetEventInformationEventSummary(
        objectIdentifier=ObjectIdentifier(objid),
        eventState=EventState(state),
        acknowledgedTransitions=EventTransitionBits(list(acked)),
        eventTimestamps=[stamp(1), stamp(2), stamp(3)],
        notifyType=NotifyType("alarm"),
        eventEnable=EventTransitionBits([1, 1, 1]),
        eventPriorities=[100, 50, 200],
    )


class PagedApp:
    """Answers GetEventInformation with ``pages`` (lists of summaries)."""

    def __init__(self, pages: list[list[Any]], error: BaseException | None = None) -> None:
        self.pages = pages
        self.error = error
        self.requests: list[Any] = []

    async def request(self, apdu: Any) -> Any:
        self.requests.append(apdu)
        if self.error is not None:
            raise self.error
        index = min(len(self.requests) - 1, len(self.pages) - 1)
        return GetEventInformationACK(
            listOfEventSummaries=self.pages[index], moreEvents=index < len(self.pages) - 1
        )


async def test_one_page_is_read_completely() -> None:
    app = PagedApp([[raw_summary("binary-input,0"), raw_summary("analog-input,1", "high-limit")]])
    summaries, complete = await read_event_information(app, ADDRESS)
    assert complete
    assert [str(s.object_identifier) for s in summaries] == ["binary-input,0", "analog-input,1"]
    first = summaries[0]
    assert first.event_state == "offnormal"
    assert first.acknowledged == (False, True, True)
    assert first.unacknowledged == ("to-offnormal",)
    assert first.priorities == (100, 50, 200)
    assert first.transition == TO_OFFNORMAL
    assert summaries[1].event_state == "high-limit"
    [request] = app.requests
    assert isinstance(request, GetEventInformationRequest)
    assert request.pduDestination == Address(ADDRESS)
    assert request.lastReceivedObjectIdentifier is None


async def test_further_pages_start_after_the_last_object() -> None:
    app = PagedApp([[raw_summary("binary-input,0")], [raw_summary("binary-input,3")], [raw_summary("analog-input,9")]])
    summaries, complete = await read_event_information(app, ADDRESS)
    assert complete
    assert len(summaries) == 3
    assert [request.lastReceivedObjectIdentifier for request in app.requests] == [
        None,
        ObjectIdentifier("binary-input,0"),
        ObjectIdentifier("binary-input,3"),
    ]


async def test_paging_stops_after_the_page_limit() -> None:
    app = PagedApp([[raw_summary(f"binary-input,{n}")] for n in range(MAX_PAGES + 5)])
    summaries, complete = await read_event_information(app, ADDRESS)
    assert not complete
    assert len(app.requests) == MAX_PAGES
    assert len(summaries) == MAX_PAGES


@pytest.mark.parametrize("pages", [[[]], [[raw_summary("binary-input,0")], [raw_summary("binary-input,0")]]])
async def test_a_page_that_does_not_move_on_ends_the_read(pages: list[list[Any]]) -> None:
    # moreEvents with an empty page, or the same last object again.
    app = PagedApp([*pages, [raw_summary("analog-input,1")]])
    summaries, complete = await read_event_information(app, ADDRESS)
    assert not complete
    assert len(app.requests) == len(pages)


@pytest.mark.parametrize(
    ("error", "unsupported"),
    [
        (RejectPDU(reason=RejectReason.unrecognizedService), True),
        (Error(service_choice=29, errorClass="services", errorCode="serviceRequestDenied"), True),
        (Error(service_choice=29, errorClass="services", errorCode="optionalFunctionalityNotSupported"), False),
        (Error(service_choice=29, errorClass="device", errorCode="operationalProblem"), False),
        (RejectPDU(reason=RejectReason.bufferOverflow), False),
        (AbortPDU(False, 1, AbortReason.noResponse), False),
    ],
)
async def test_only_an_unrecognized_or_denied_service_is_unsupported(
    error: BaseException, unsupported: bool
) -> None:
    assert unsupported_answer(error) is unsupported
    app = PagedApp([[]], error=error)
    expected = EventInformationUnsupported if unsupported else type(error)
    with pytest.raises(expected):
        await read_event_information(app, ADDRESS)


async def test_a_timeout_passes_through() -> None:
    with pytest.raises(TimeoutError):
        await read_event_information(PagedApp([[]], error=TimeoutError()), ADDRESS)


async def test_an_answer_of_another_kind_fails() -> None:
    class OtherApp:
        async def request(self, apdu: Any) -> Any:
            return SimpleAckPDU()

    with pytest.raises(TypeError):
        await read_event_information(OtherApp(), ADDRESS)


def _summary(state: str, acked: tuple[bool, bool, bool] = (False, False, False)) -> EventSummary:
    return EventSummary(
        object_identifier=ObjectIdentifier("analog-input,1"),
        event_state=state,
        acknowledged=acked,
        timestamps=(stamp(1), stamp(2), stamp(3)),
        priorities=(100, 50, 200),
        notify_type="alarm",
    )


class AckApp:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def request(self, apdu: Any) -> Any:
        self.requests.append(apdu)
        return SimpleAckPDU()


@pytest.mark.parametrize(
    ("state", "transition", "acknowledged_state", "stamp_minute"),
    [
        ("high-limit", TO_OFFNORMAL, "high-limit", 1),
        ("offnormal", TO_OFFNORMAL, "offnormal", 1),
        # Back to normal: the off-normal state is no longer known.
        ("normal", TO_OFFNORMAL, "offnormal", 1),
        ("fault", TO_OFFNORMAL, "offnormal", 1),
        ("high-limit", TO_FAULT, "fault", 2),
        ("high-limit", TO_NORMAL, "normal", 3),
    ],
)
async def test_acknowledge_names_the_transition_by_state_and_timestamp(
    state: str, transition: int, acknowledged_state: str, stamp_minute: int
) -> None:
    app = AckApp()
    await acknowledge_alarm(
        app, ADDRESS, _summary(state), transition, process_identifier=8123, source="Home Assistant"
    )
    [request] = app.requests
    assert isinstance(request, AcknowledgeAlarmRequest)
    assert request.pduDestination == Address(ADDRESS)
    assert request.acknowledgingProcessIdentifier == 8123
    assert request.eventObjectIdentifier == ObjectIdentifier("analog-input,1")
    assert str(request.eventStateAcknowledged) == acknowledged_state
    assert timestamp_text(request.timestamp) == f"2026-12-11T10:{stamp_minute:02d}:00"
    assert str(request.acknowledgmentSource) == "Home Assistant"
    assert request.timeOfAcknowledgment.datetime is not None
    # The request encodes as bacpypes3 would send it.
    request.encode()


async def test_after_a_return_to_normal_the_given_off_normal_state_is_named() -> None:
    app = AckApp()
    await acknowledge_alarm(
        app, ADDRESS, _summary("normal"), TO_OFFNORMAL, process_identifier=1, source="x",
        offnormal_state="low-limit",
    )
    [request] = app.requests
    assert str(request.eventStateAcknowledged) == "low-limit"


async def test_a_transition_without_timestamp_is_not_sent() -> None:
    app = AckApp()
    summary = EventSummary(
        ObjectIdentifier("analog-input,1"), "offnormal", (False, True, True), (None, None, None), (None,) * 3, "alarm"
    )
    with pytest.raises(ValueError):
        await acknowledge_alarm(app, ADDRESS, summary, TO_OFFNORMAL, process_identifier=1, source="x")
    assert app.requests == []


def test_a_paged_request_encodes() -> None:
    request = GetEventInformationRequest(destination=Address(ADDRESS))
    request.lastReceivedObjectIdentifier = ObjectIdentifier("binary-input,0")
    request.encode()


def test_timestamps_as_text() -> None:
    assert timestamp_text(stamp(5)) == "2026-12-11T10:05:00"
    assert timestamp_text(TimeStamp(time=Time((7, 8, 9, 0)))) == "07:08:09"
    assert timestamp_text(TimeStamp(sequenceNumber=42)) == 42
    assert timestamp_text(None) is None
    unspecified = DateTime(date=Date((255, 255, 255, 255)), time=Time((255, 255, 255, 255)))
    assert timestamp_text(TimeStamp(datetime=unspecified)) is None
    assert timestamp_text(TimeStamp(time=Time((255, 255, 255, 255)))) is None


async def test_summary_without_priorities_or_timestamps() -> None:
    raw = raw_summary("binary-input,0")
    raw.eventPriorities = []
    raw.eventTimestamps = []
    [summary], _ = await read_event_information(PagedApp([[raw]]), ADDRESS)
    assert summary.priorities == (None, None, None)
    assert summary.timestamps == (None, None, None)
