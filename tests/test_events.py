"""protocol.events: GetEventInformation pages, unsupported answers,
timestamps."""

from __future__ import annotations

from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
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
    TO_OFFNORMAL,
    EventInformationUnsupported,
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
