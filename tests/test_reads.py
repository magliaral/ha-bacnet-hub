"""Batched reads (protocol.reads): block size, isolation of failing objects,
RPM switch-off, typed results.

The device below answers the APDUs bacpypes3 builds; argument parsing,
request building and answer decoding are bacpypes3's own.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    Error,
    ReadPropertyACK,
    ReadPropertyMultipleACK,
    ReadPropertyMultipleRequest,
    ReadPropertyRequest,
    RejectPDU,
    RejectReason,
)
from bacpypes3.basetypes import (
    ErrorType,
    PropertyIdentifier,
    ReadAccessResult,
    ReadAccessResultElement,
    ReadAccessResultElementChoice,
    Segmentation,
)
from bacpypes3.constructeddata import Any as BacAny
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Null, ObjectIdentifier, Real

from custom_components.bacnet_hub.protocol import reads
from custom_components.bacnet_hub.protocol.reads import (
    DEFAULT_BLOCK_OBJECTS,
    RPM_OFF_SECONDS,
    DeviceReader,
    PropertyError,
    device_reader,
)
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError

ADDRESS = Address("192.168.1.10")
POLL = ("presentValue", "statusFlags")


def _ai(instance: int) -> ObjectIdentifier:
    return ObjectIdentifier(("analog-input", instance))


class Device:
    """A device with analog inputs 0..count-1 whose presentValue is the
    instance; statusFlags is unknown to it.

    ``rpm_max_objects``: larger RPM answers are aborted as too long.
    ``rpm_refused``: how RPM requests are refused as a whole.
    ``rpm_silent``: RPM requests stay unanswered.
    ``bad_objects``: an RPM that includes one is refused with an Error.
    ``null_objects``: presentValue is Null, which an RPM answer cannot decode.
    """

    def __init__(self, count: int) -> None:
        self.count = count
        self.rpm_max_objects: int | None = None
        self.rpm_refused: BaseException | None = None
        self.rpm_silent = False
        self.read_silent = False
        self.bad_objects: set[ObjectIdentifier] = set()
        self.null_objects: set[ObjectIdentifier] = set()
        self.rpm_sizes: list[int] = []
        self.single_reads: list[tuple[ObjectIdentifier, str]] = []
        self.in_flight = 0
        self.peak_in_flight = 0

    def _value(self, objid: ObjectIdentifier, prop: Any) -> Any:
        if objid[1] >= self.count:
            raise KeyError("unknown-object")
        if PropertyIdentifier(prop) != PropertyIdentifier.presentValue:
            raise KeyError("unknown-property")
        return Null(()) if objid in self.null_objects else Real(float(objid[1]))

    def answer(self, apdu: Any) -> Any:
        if isinstance(apdu, ReadPropertyMultipleRequest):
            specs = list(apdu.listOfReadAccessSpecifications)
            self.rpm_sizes.append(len(specs))
            if self.rpm_silent:
                raise TimeoutError
            if self.rpm_refused is not None:
                raise self.rpm_refused
            if self.rpm_max_objects is not None and len(specs) > self.rpm_max_objects:
                raise AbortPDU(True, 1, AbortReason.segmentationNotSupported)
            if any(spec.objectIdentifier in self.bad_objects for spec in specs):
                raise Error(service_choice=14, errorClass="object", errorCode="unknownObject")
            results = []
            for spec in specs:
                elements = []
                for reference in spec.listOfPropertyReferences:
                    prop = reference.propertyIdentifier
                    try:
                        choice = ReadAccessResultElementChoice(
                            propertyValue=BacAny(self._value(spec.objectIdentifier, prop))
                        )
                    except KeyError as err:
                        choice = ReadAccessResultElementChoice(
                            propertyAccessError=ErrorType(
                                errorClass="property", errorCode=str(err.args[0])
                            )
                        )
                    elements.append(
                        ReadAccessResultElement(propertyIdentifier=prop, readResult=choice)
                    )
                results.append(
                    ReadAccessResult(objectIdentifier=spec.objectIdentifier, listOfResults=elements)
                )
            return ReadPropertyMultipleACK(listOfReadAccessResults=results)
        if isinstance(apdu, ReadPropertyRequest):
            self.single_reads.append(
                (apdu.objectIdentifier, PropertyIdentifier(apdu.propertyIdentifier).attr)
            )
            if self.read_silent:
                raise AbortPDU(False, 1, AbortReason.noResponse)
            try:
                value = self._value(apdu.objectIdentifier, apdu.propertyIdentifier)
            except KeyError as err:
                raise Error(service_choice=12, errorClass="property", errorCode=str(err.args[0]))
            return ReadPropertyACK(
                objectIdentifier=apdu.objectIdentifier,
                propertyIdentifier=apdu.propertyIdentifier,
                propertyValue=BacAny(value),
            )
        raise AssertionError(f"unexpected request: {apdu!r}")


def _app(device: Device, i_am: Any = None) -> Any:
    """A bacpypes3 Application without the network stack; ``device`` plays
    the device."""
    from bacpypes3.app import Application
    from bacpypes3.vendor import get_vendor_info

    app = Application.__new__(Application)

    async def _get_vendor_info(device_address: Any = None) -> Any:
        return get_vendor_info(0)

    async def _request(apdu: Any) -> Any:
        device.in_flight += 1
        device.peak_in_flight = max(device.peak_in_flight, device.in_flight)
        try:
            await asyncio.sleep(0)
            return device.answer(apdu)
        finally:
            device.in_flight -= 1

    async def _device_info(address: Any) -> Any:
        return i_am

    app.get_vendor_info = _get_vendor_info
    app.request = _request
    app.device_info_cache = SimpleNamespace(get_device_info=_device_info)
    return app


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _reader(device: Device, i_am: Any = None, clock: Clock | None = None) -> DeviceReader:
    return DeviceReader(_app(device, i_am), ADDRESS, clock=clock or Clock())


# --- typed results ------------------------------------------------------------


async def test_values_are_kept_per_object_and_errors_never_become_values() -> None:
    """The plan's blocker: an RPM answer mapped by property name alone mixes
    objects up and turns property errors into values."""
    result = await _reader(Device(3)).read([_ai(1), _ai(2)], POLL)

    assert result.values(_ai(1)) == {"presentValue": 1.0}
    assert result.values(_ai(2)) == {"presentValue": 2.0}
    assert result.get(_ai(2), "statusFlags") == PropertyError("property:unknown-property")
    assert result.get(_ai(2), "statusFlags", 3) is None


async def test_many_objects_go_in_few_requests() -> None:
    device = Device(50)

    result = await _reader(device).read([_ai(index) for index in range(50)], POLL)

    assert device.rpm_sizes == [DEFAULT_BLOCK_OBJECTS] * 2 + [10]
    assert device.single_reads == []
    assert all(result.values(_ai(index)) == {"presentValue": float(index)} for index in range(50))


async def test_one_property_of_one_object_is_a_read_property() -> None:
    device = Device(3)

    result = await _reader(device).read([_ai(2)], ["presentValue"])

    assert device.rpm_sizes == []
    assert result.values(_ai(2)) == {"presentValue": 2.0}


# --- block size ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("max_apdu", "segmentation", "objects"),
    [
        (480, Segmentation.noSegmentation, 8),
        (1476, Segmentation.noSegmentation, 26),
        (1476, Segmentation.segmentedBoth, 105),
        (1476, Segmentation.segmentedReceive, 26),
    ],
)
async def test_first_block_size_follows_the_i_am(
    max_apdu: int, segmentation: int, objects: int
) -> None:
    device = Device(200)
    i_am = SimpleNamespace(max_apdu_length_accepted=max_apdu, segmentation_supported=segmentation)

    await _reader(device, i_am).read([_ai(index) for index in range(200)], POLL)

    assert device.rpm_sizes[0] == objects


async def test_answer_too_large_halves_the_block_and_remembers_it() -> None:
    device = Device(40)
    device.rpm_max_objects = 5
    reader = _reader(device)

    result = await reader.read([_ai(index) for index in range(40)], POLL)

    assert all(result.values(_ai(index)) == {"presentValue": float(index)} for index in range(40))
    assert device.single_reads == []
    assert reader.snapshot()["objects_per_request"] == {"2": 5}

    device.rpm_sizes.clear()
    await reader.read([_ai(index) for index in range(40)], POLL)
    assert device.rpm_sizes == [5] * 8


async def test_single_object_too_large_has_its_properties_split() -> None:
    device = Device(3)
    device.rpm_max_objects = 0  # not even one object fits

    result = await _reader(device).read([_ai(1)], POLL)

    assert result.values(_ai(1)) == {"presentValue": 1.0}
    assert sorted(prop for _, prop in device.single_reads) == ["presentValue", "statusFlags"]


# --- isolating failures -------------------------------------------------------


async def test_object_failing_a_whole_request_is_isolated_and_read_singly() -> None:
    device = Device(8)
    device.bad_objects = {_ai(5)}
    reader = _reader(device)
    objects = [_ai(index) for index in range(8)]

    result = await reader.read(objects, POLL)

    assert all(result.values(_ai(index)) == {"presentValue": float(index)} for index in range(8))
    assert {objid for objid, _ in device.single_reads} == {_ai(5)}
    assert reader.snapshot()["quarantined_objects"] == 1

    # until the next import, it is read singly right away
    device.rpm_sizes.clear()
    device.single_reads.clear()
    await reader.read(objects, POLL)
    assert device.rpm_sizes == [7]
    assert {objid for objid, _ in device.single_reads} == {_ai(5)}

    reader.reset_quarantine()
    device.bad_objects.clear()
    device.rpm_sizes.clear()
    await reader.read(objects, POLL)
    assert device.rpm_sizes == [8]


async def test_undecodable_answer_is_isolated_and_read_singly() -> None:
    """An RPM answer with a Null for a Real cannot be decoded as a whole;
    ReadProperty accepts the Null."""
    device = Device(4)
    device.null_objects = {_ai(2)}

    result = await _reader(device).read([_ai(index) for index in range(4)], POLL)

    assert isinstance(result.values(_ai(2))["presentValue"], Null)
    assert result.values(_ai(3)) == {"presentValue": 3.0}
    assert {objid for objid, _ in device.single_reads} == {_ai(2)}


# --- switching RPM off --------------------------------------------------------


@pytest.mark.parametrize(
    "refusal",
    [
        RejectPDU(1, RejectReason.unrecognizedService),
        Error(service_choice=14, errorClass="services", errorCode="optionalFunctionalityNotSupported"),
    ],
    ids=["unrecognized-service", "optional-functionality-not-supported"],
)
async def test_device_without_rpm_is_read_singly_and_asked_again_after_an_hour(
    refusal: BaseException,
) -> None:
    device = Device(4)
    device.rpm_refused = refusal
    clock = Clock()
    reader = _reader(device, clock=clock)
    objects = [_ai(index) for index in range(4)]

    result = await reader.read(objects, POLL)
    assert result.values(_ai(3)) == {"presentValue": 3.0}
    assert device.rpm_sizes == [4]

    await reader.read(objects, POLL)
    assert device.rpm_sizes == [4]
    assert reader.snapshot()["rpm"] is False

    clock.now += RPM_OFF_SECONDS
    device.rpm_refused = None
    await reader.read(objects, POLL)
    assert device.rpm_sizes == [4, 4]


async def test_rpm_is_switched_off_after_two_timeouts_while_read_property_answers() -> None:
    device = Device(4)
    device.rpm_silent = True
    reader = _reader(device)
    objects = [_ai(index) for index in range(4)]

    for _ in range(2):
        result = await reader.read(objects, POLL)
        assert result.values(_ai(1)) == {"presentValue": 1.0}
    assert reader.snapshot()["rpm"] is False

    await reader.read(objects, POLL)
    assert device.rpm_sizes == [4, 4]


async def test_silent_device_does_not_count_as_an_rpm_timeout() -> None:
    device = Device(4)
    device.rpm_silent = True
    device.read_silent = True
    reader = _reader(device)

    for _ in range(3):
        result = await reader.read([_ai(index) for index in range(4)], POLL)
        assert result.values(_ai(1)) == {}
    assert reader.snapshot()["rpm"] is True


async def test_device_the_throttle_holds_back_ends_the_read() -> None:
    device = Device(4)
    device.rpm_refused = PeerSilentError(30.0)

    with pytest.raises(PeerSilentError):
        await _reader(device).read([_ai(index) for index in range(4)], POLL)


# --- concurrency and state ----------------------------------------------------


async def test_at_most_four_requests_are_in_flight() -> None:
    device = Device(400)
    device.rpm_max_objects = 3
    device.bad_objects = {_ai(7), _ai(99)}

    result = await _reader(device).read([_ai(index) for index in range(400)], POLL)

    assert all(result.values(_ai(index)) == {"presentValue": float(index)} for index in range(400))
    assert device.peak_in_flight == reads.WORKERS


def test_hub_app_keeps_one_reader_per_device() -> None:
    app = SimpleNamespace(device_readers={})

    first = device_reader(app, "192.168.1.10")

    assert device_reader(app, Address("192.168.1.10")) is first
    assert device_reader(app, "192.168.1.11") is not first
    assert device_reader(SimpleNamespace(), "192.168.1.10") is not device_reader(
        SimpleNamespace(), "192.168.1.10"
    )


async def test_import_reads_points_in_batches_and_skips_unanswered_objects() -> None:
    from custom_components.bacnet_hub.client_runtime import _read_client_point_payloads

    device = Device(30)
    app = _app(device)

    payloads = await _read_client_point_payloads(
        app, "192.168.1.10", 7, [("analog-input", index) for index in range(32)]
    )

    assert sorted(payloads) == sorted(f"ai_{index}" for index in range(30))
    assert payloads["ai_4"]["present_value"] == 4.0
    assert payloads["ai_4"]["object_identifier"] == "analog-input,4"
    assert payloads["ai_4"]["has_priority_array"] is False
    assert len(device.rpm_sizes) < 32


async def test_errors_bacpypes3_returns_are_handled_like_raised_ones() -> None:
    """bacpypes3 returns instead of raising an error answer in some paths."""
    device = Device(4)
    app = _app(device)

    async def _returned_reject(address: Any, parameters: Any) -> Any:
        return RejectPDU(1, RejectReason.unrecognizedService)

    async def _returned_error(address: Any, objid: Any, prop: Any, **kwargs: Any) -> Any:
        if objid == _ai(2):
            return Error(service_choice=12, errorClass="object", errorCode="unknownObject")
        return Real(float(objid[1]))

    app.read_property_multiple = _returned_reject
    app.read_property = _returned_error
    reader = DeviceReader(app, ADDRESS, clock=Clock())

    result = await reader.read([_ai(1), _ai(2)], ("presentValue",))

    assert reader.snapshot()["rpm"] is False  # classified as not supported
    assert result.values(_ai(1)) == {"presentValue": 1.0}
    assert result.get(_ai(2), "presentValue") == PropertyError("object:unknown-object")


async def test_import_keeps_the_points_read_before_the_device_stops_answering() -> None:
    from custom_components.bacnet_hub.client_runtime import (
        IMPORT_READ_BATCH,
        PartialPointRead,
        _read_client_point_payloads,
    )

    device = Device(IMPORT_READ_BATCH + 50)
    app = _app(device)
    answer = device.answer

    def _silent_after_first_batch(apdu: Any) -> Any:
        if sum(device.rpm_sizes) >= IMPORT_READ_BATCH:
            raise PeerSilentError(30.0)
        return answer(apdu)

    device.answer = _silent_after_first_batch

    with pytest.raises(PartialPointRead) as caught:
        await _read_client_point_payloads(
            app, "192.168.1.10", 7, [("analog-input", index) for index in range(IMPORT_READ_BATCH + 50)]
        )

    assert sorted(caught.value.payloads) == sorted(f"ai_{index}" for index in range(IMPORT_READ_BATCH))
