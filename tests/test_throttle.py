"""PeerThrottle: limits, order, fairness, starvation, cancel safety, silence."""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    ComplexAckPDU,
    ConfirmedCOVNotificationRequest,
    Error,
    GetEventInformationRequest,
    ReadPropertyMultipleRequest,
    ReadPropertyRequest,
    SubscribeCOVRequest,
    WritePropertyRequest,
)
from bacpypes3.app import Application
from bacpypes3.object import ObjectType
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.vendor import get_vendor_info

from custom_components.bacnet_hub.protocol import throttle as throttle_module
from custom_components.bacnet_hub.protocol.throttle import (
    OWN_LIMIT,
    PEER_LIMIT,
    PeerSilentError,
    PeerThrottle,
    RequestDropped,
    RequestClass,
    answer_timeout,
    classify_request,
    request_class,
)

DEVICE = Address("192.0.2.10:47808")
OTHER = Address("192.0.2.11:47808")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Network:
    """Stands in for Application.request: records what is sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[Any, asyncio.Future]] = []

    def __call__(self, apdu: Any) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        self.sent.append((apdu, future))
        return future

    def apdus(self) -> list[Any]:
        return [apdu for apdu, _ in self.sent]

    def has(self, apdu: Any) -> bool:
        return any(sent is apdu for sent, _ in self.sent)

    def future(self, apdu: Any) -> asyncio.Future:
        return next(future for sent, future in self.sent if sent is apdu)

    def open(self, address: Any = DEVICE) -> int:
        return sum(1 for apdu, fut in self.sent if apdu.pduDestination == address and not fut.done())


def _read(address: Any = DEVICE, instance: int = 1) -> ReadPropertyRequest:
    return ReadPropertyRequest(
        objectIdentifier=ObjectIdentifier(f"analog-value,{instance}"),
        propertyIdentifier="presentValue",
        destination=address,
    )


def _write(address: Any = DEVICE) -> WritePropertyRequest:
    return WritePropertyRequest(
        objectIdentifier=ObjectIdentifier("analog-value,1"),
        propertyIdentifier="presentValue",
        destination=address,
    )


def _subscribe(instance: int = 1, *, cancel: bool = False) -> SubscribeCOVRequest:
    extra: dict[str, Any] = {} if cancel else {"issueConfirmedNotifications": True, "lifetime": 600}
    return SubscribeCOVRequest(
        subscriberProcessIdentifier=8123,
        monitoredObjectIdentifier=ObjectIdentifier(f"analog-value,{instance}"),
        destination=DEVICE,
        **extra,
    )


def _notification(instance: int = 1, address: Any = DEVICE) -> ConfirmedCOVNotificationRequest:
    return ConfirmedCOVNotificationRequest(
        subscriberProcessIdentifier=1,
        initiatingDeviceIdentifier=ObjectIdentifier("device,8123"),
        monitoredObjectIdentifier=ObjectIdentifier(f"analog-value,{instance}"),
        timeRemaining=60,
        listOfValues=[],
        destination=address,
    )


def _no_response() -> AbortPDU:
    return AbortPDU(False, 1, AbortReason.noResponse)


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def network() -> Network:
    return Network()


@pytest.fixture
def throttle(network: Network, clock: Clock) -> PeerThrottle:
    return PeerThrottle(network, clock=clock)


def _queue(throttle: PeerThrottle, apdu: Any, cls: RequestClass | None = None) -> asyncio.Future:
    if cls is None:
        return throttle.request(apdu)
    with request_class(cls):
        return throttle.request(apdu)


# --- classification ---------------------------------------------------------


def test_requests_are_classified_by_type_then_by_mark() -> None:
    assert classify_request(_read()) is RequestClass.BULK
    assert classify_request(_read(), RequestClass.POLL) is RequestClass.POLL
    assert classify_request(_write(), RequestClass.BULK) is RequestClass.INTERACTIVE
    assert classify_request(_notification()) is RequestClass.NOTIFY
    assert classify_request(_subscribe()) is RequestClass.SUBSCRIBE
    assert classify_request(_subscribe(), RequestClass.RENEW) is RequestClass.RENEW
    assert classify_request(_subscribe(cancel=True), RequestClass.RENEW) is RequestClass.UNSUBSCRIBE


# --- results pass through unchanged -----------------------------------------


async def test_answer_and_error_reach_the_caller_unchanged(throttle, network) -> None:
    read, failing = _read(), _read(instance=2)
    ok, bad = throttle.request(read), throttle.request(failing)
    ack = ComplexAckPDU()
    error = Error(service_choice=12, errorClass="object", errorCode="unknownObject")
    network.future(read).set_result(ack)
    network.future(failing).set_exception(error)
    assert await ok is ack
    with pytest.raises(Error) as excinfo:
        await bad
    assert excinfo.value is error


# --- limits and order ---------------------------------------------------------


async def test_background_traffic_is_limited_per_device(throttle, network) -> None:
    reads = [_read(instance=i) for i in range(OWN_LIMIT + 2)]
    for read in reads:
        throttle.request(read)
    other = throttle.request(_read(OTHER))

    assert [network.has(read) for read in reads] == [True] * OWN_LIMIT + [False, False]
    assert network.open(OTHER) == 1 and not other.done()

    network.future(reads[0]).set_result(None)
    await _settle()
    assert network.has(reads[OWN_LIMIT])
    assert not network.has(reads[OWN_LIMIT + 1])


async def test_interactive_requests_use_the_remaining_slots(throttle, network) -> None:
    for i in range(OWN_LIMIT + 1):
        throttle.request(_read(instance=i))
    writes = [_write() for _ in range(PEER_LIMIT)]
    for write in writes:
        throttle.request(write)

    assert network.open() == PEER_LIMIT
    assert sum(isinstance(apdu, WritePropertyRequest) for apdu in network.apdus()) == PEER_LIMIT - OWN_LIMIT


async def test_classes_go_by_priority_and_first_in_first_out_within(throttle, network) -> None:
    busy = [_read(instance=100 + i) for i in range(OWN_LIMIT)]
    for read in busy:
        throttle.request(read)
    poll_1, bulk, subscribe, renew, poll_2 = (
        _read(instance=1),
        _read(instance=2),
        _subscribe(3),
        _subscribe(4),
        _read(instance=5),
    )
    _queue(throttle, poll_1, RequestClass.POLL)
    _queue(throttle, bulk)
    _queue(throttle, subscribe)
    _queue(throttle, renew, RequestClass.RENEW)
    _queue(throttle, poll_2, RequestClass.POLL)

    order = []
    for done in [*busy, renew]:
        network.future(done).set_result(None)
        await _settle()
        order.append(network.apdus()[-1])
    expected = [renew, subscribe, poll_1, poll_2, bulk]
    assert len(order) == len(expected)
    assert all(got is want for got, want in zip(order, expected))


async def test_a_busy_device_does_not_hold_up_another(throttle, network) -> None:
    for i in range(PEER_LIMIT + 10):
        throttle.request(_write() if i % 2 else _read(instance=i))
    other = _read(OTHER)
    throttle.request(other)
    assert network.has(other)


async def test_waiting_background_request_moves_up_and_is_admitted(throttle, network, clock) -> None:
    """Starvation: interactive traffic keeps the device at its limit, yet a
    queued import read gets a slot once it has aged to the top class."""
    for i in range(OWN_LIMIT):
        _queue(throttle, _read(instance=100 + i))
    starving = _read(instance=1)
    _queue(throttle, starving)
    writes = [_write() for _ in range(PEER_LIMIT - OWN_LIMIT)]
    for write in writes:
        throttle.request(write)
    # the background slots free up while every other slot stays taken
    for i in range(OWN_LIMIT):
        network.future(network.apdus()[i]).set_result(None)
    for _ in range(OWN_LIMIT):
        throttle.request(_write())
    await _settle()
    assert not network.has(starving)

    for step in range(1, 10):
        clock.now = step * throttle_module.AGING_SECONDS
        throttle.request(_write())  # fresh competition each round
        oldest_open = next(fut for _, fut in network.sent if not fut.done())
        oldest_open.set_result(None)
        await _settle()
        if network.has(starving):
            break
    assert network.has(starving)
    assert step <= int(RequestClass.BULK)


# --- cancel safety ------------------------------------------------------------


async def test_cancel_while_queued_sends_nothing(throttle, network) -> None:
    for i in range(OWN_LIMIT):
        throttle.request(_read(instance=100 + i))
    queued = _read(instance=1)
    waiting = throttle.request(queued)
    waiting.cancel()
    network.future(network.apdus()[0]).set_result(None)
    await _settle()
    assert not network.has(queued)
    assert network.open() == OWN_LIMIT - 1


async def test_cancel_after_sending_keeps_the_slot_until_the_transaction_ends(throttle, network) -> None:
    sent = [_read(instance=100 + i) for i in range(OWN_LIMIT)]
    callers = [throttle.request(read) for read in sent]
    queued = _read(instance=1)
    throttle.request(queued)

    callers[0].cancel()
    await _settle()
    inner = network.future(sent[0])
    assert not inner.cancelled()  # bacpypes3 keeps the invoke id reserved
    assert not network.has(queued)

    inner.set_result(ComplexAckPDU())  # the late answer ends the transaction
    await _settle()
    assert network.has(queued)


async def test_close_cancels_queued_and_running_requests(throttle, network) -> None:
    callers = [throttle.request(_read(instance=i)) for i in range(OWN_LIMIT + 2)]
    throttle.close()
    await _settle()
    # the callers' tasks are not cancelled from here: they get an error
    assert all(isinstance(caller.exception(), RequestDropped) for caller in callers)
    assert all(future.cancelled() for _, future in network.sent)
    late = throttle.request(_read())
    assert isinstance(late.exception(), RequestDropped)
    assert len(network.sent) == OWN_LIMIT


# --- unsubscribe ----------------------------------------------------------------


async def test_unsubscribe_waits_for_a_running_renewal(throttle, network) -> None:
    renewal = _subscribe(1)
    _queue(throttle, renewal, RequestClass.RENEW)
    cancel = _subscribe(1, cancel=True)
    other_cancel = _subscribe(2, cancel=True)
    throttle.request(cancel)
    throttle.request(other_cancel)
    assert not network.has(cancel)
    assert network.has(other_cancel)

    network.future(renewal).set_result(None)
    await _settle()
    assert network.has(cancel)


async def test_unsubscribe_withdraws_queued_renewals(throttle, network) -> None:
    for i in range(OWN_LIMIT):
        throttle.request(_read(instance=100 + i))
    renewal = _subscribe(1)
    pending = _queue(throttle, renewal, RequestClass.RENEW)
    cancel = _subscribe(1, cancel=True)
    throttle.request(cancel)
    await _settle()
    assert isinstance(pending.exception(), RequestDropped)
    assert not network.has(renewal)
    assert network.has(cancel)


# --- silence --------------------------------------------------------------------


async def test_unanswered_device_fails_background_requests_at_once(throttle, network, clock) -> None:
    first = _read(instance=1)
    caller = throttle.request(first)
    queued = [throttle.request(_read(instance=10 + i)) for i in range(OWN_LIMIT)]
    network.future(first).set_exception(_no_response())
    await _settle()

    with pytest.raises(AbortPDU):
        await caller
    assert queued[-1].done() and isinstance(queued[-1].exception(), PeerSilentError)
    sent_before = len(network.sent)
    refused = throttle.request(_read(instance=2))
    assert refused.done() and isinstance(refused.exception(), PeerSilentError)
    assert isinstance(refused.exception(), TimeoutError)  # classified as no answer
    assert len(network.sent) == sent_before

    clock.now += throttle_module.SILENCE_SECONDS
    throttle.request(_read(instance=3))
    assert len(network.sent) == sent_before + 1


async def test_unanswered_write_silences_the_device_too(throttle, network) -> None:
    write = _write()
    throttle.request(write)
    network.future(write).set_exception(_no_response())
    await _settle()
    refused = throttle.request(_read())
    assert isinstance(refused.exception(), PeerSilentError)
    assert refused.exception().retry_after == throttle_module.SILENCE_SECONDS


async def test_writes_and_notifications_are_sent_to_a_silent_device(throttle, network) -> None:
    first = _read()
    throttle.request(first)
    network.future(first).set_exception(_no_response())
    await _settle()

    write, notification = _write(), _notification()
    throttle.request(write)
    throttle.request(notification)
    assert network.has(write) and network.has(notification)


async def test_any_packet_from_the_device_lifts_the_silence(throttle, network) -> None:
    first = _read()
    throttle.request(first)
    network.future(first).set_exception(_no_response())
    await _settle()
    throttle.heard_from(Address("192.0.2.10:47808"))
    second = _read(instance=2)
    throttle.request(second)
    assert network.has(second)


@pytest.mark.parametrize("request_type", [ReadPropertyMultipleRequest, GetEventInformationRequest])
async def test_unanswered_multiple_read_or_alarm_query_does_not_silence_the_device(
    throttle, network, request_type
) -> None:
    unanswered = request_type(destination=DEVICE)
    throttle.request(unanswered)
    network.future(unanswered).set_exception(_no_response())
    await _settle()
    single = _read()
    throttle.request(single)
    assert network.has(single)



async def test_contact_tracks_the_last_packet_and_the_first_unanswered_request(
    throttle, network, clock
) -> None:
    assert throttle.contact(DEVICE) is None
    first = _read()
    throttle.request(first)
    assert throttle.contact(DEVICE) == (None, None, 0)

    clock.now = 10.0
    throttle.heard_from(DEVICE)
    network.future(first).set_result("answer")
    clock.now = 20.0
    multiple = ReadPropertyMultipleRequest(destination=DEVICE)
    throttle.request(multiple)
    network.future(multiple).set_exception(_no_response())
    await _settle()
    clock.now = 50.0
    # Unanswered since 20, heard last at 10; a later timeout keeps the start.
    second = _read(instance=2)
    throttle.request(second)
    network.future(second).set_exception(_no_response())
    await _settle()
    clock.now = 80.0
    assert throttle.contact(DEVICE) == (70.0, 60.0, 2)

    throttle.heard_from(DEVICE)
    assert throttle.contact(DEVICE) == (0.0, None, 0)


@pytest.mark.parametrize("make", [_notification, lambda: GetEventInformationRequest(destination=DEVICE)])
async def test_unanswered_notifications_and_alarm_queries_say_nothing_about_reachability(
    throttle, network, make
) -> None:
    unanswered = make()
    throttle.request(unanswered)
    network.future(unanswered).set_exception(_no_response())
    await _settle()
    assert throttle.contact(DEVICE) == (None, None, 0)

# --- timeouts -------------------------------------------------------------------


async def test_answer_timeout_counts_from_sending_and_keeps_the_slot(throttle, network) -> None:
    busy = [_read(instance=100 + i) for i in range(OWN_LIMIT)]
    for read in busy:
        throttle.request(read)
    multiple = ReadPropertyMultipleRequest(destination=DEVICE)
    with answer_timeout(0.05):
        caller = throttle.request(multiple)
    await asyncio.sleep(0.1)  # queued longer than the timeout
    assert not caller.done()

    network.future(busy[0]).set_result(None)
    await _settle()
    assert network.has(multiple)
    await asyncio.sleep(0.1)
    assert caller.done() and type(caller.exception()) is TimeoutError
    assert not network.future(multiple).done()
    assert network.open() == OWN_LIMIT


async def test_watchdog_ends_a_transaction_bacpypes3_never_ends(network, clock) -> None:
    throttle = PeerThrottle(network, clock=clock, watchdog_seconds=0.05)
    read = _read()
    caller = throttle.request(read)
    await asyncio.sleep(0.1)
    assert caller.done() and isinstance(caller.exception(), RequestDropped)
    assert network.future(read).cancelled()
    assert throttle.snapshot()[DEVICE]["in_flight"] == 0


# --- notifications to the hub's subscribers --------------------------------------


async def test_queued_notifications_keep_only_the_newest_per_object(throttle, network) -> None:
    for _ in range(PEER_LIMIT):
        throttle.request(_write())
    old = throttle.request(_notification(1))
    other = throttle.request(_notification(2))
    newest_apdu = _notification(1)
    newest = throttle.request(newest_apdu)
    assert old.cancelled() and not other.done() and not newest.done()

    network.future(network.apdus()[0]).set_result(None)
    await _settle()
    assert network.apdus()[-1] is newest_apdu


async def test_notification_queue_is_bounded(throttle, network) -> None:
    for _ in range(PEER_LIMIT):
        throttle.request(_write())
    callers = [
        throttle.request(_notification(i)) for i in range(throttle_module.NOTIFY_QUEUE_LIMIT + 1)
    ]
    assert callers[0].cancelled()
    assert not any(caller.done() for caller in callers[1:])
    assert throttle.snapshot()[DEVICE]["notifications_dropped"] == 1


# --- bacpypes3 contract and HubApp end to end ---------------------------------


def test_bacpypes3_reports_notification_outcomes_to_cov_confirmation() -> None:
    """HubApp.cov_confirmation replaces bacpypes3's, which raises."""
    from bacpypes3.service.cov import ChangeOfValueServices

    from custom_components.bacnet_hub.server import HubApp

    loop = asyncio.new_event_loop()
    try:
        future = loop.create_future()
        calls: list[tuple[Any, Any]] = []
        fake = SimpleNamespace(
            request=lambda apdu: future,
            cov_confirmation=lambda cov, fut: calls.append((cov, fut)),
        )
        ChangeOfValueServices.cov_notification(fake, "subscription", _notification())
        future.set_exception(_no_response())
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
    assert calls == [("subscription", future)]
    HubApp.cov_confirmation(None, SimpleNamespace(obj_id=None, client_addr=None), future)


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _app(cls: type, instance: int, port: int, *objects: object, **device_kwargs: object) -> Any:
    vendor_info = get_vendor_info(999)
    device = vendor_info.get_object_class(ObjectType.device)(
        objectIdentifier=("device", instance),
        objectName=f"device-{instance}",
        vendorIdentifier=999,
        **device_kwargs,
    )
    network_port = vendor_info.get_object_class(ObjectType.networkPort)(
        f"127.0.0.1/32:{port}",
        objectIdentifier=("network-port", 1),
        objectName="port",
    )
    return cls.from_object_list([device, network_port, *objects])


class _CountingProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.received = 0

    def datagram_received(self, data: bytes, addr: object) -> None:
        self.received += 1


@pytest.mark.loopback
async def test_bacpypes3_keeps_a_transaction_registered_until_it_ends() -> None:
    """The throttle relies on Application.request being synchronous and on
    the invoke id staying in _requests until bacpypes3 ends the transaction,
    which it does with a local noResponse abort carrying the peer address."""
    class Recording(Application):
        confirmations: list[Any] = []

        async def confirmation(self, apdu: Any) -> None:
            self.confirmations.append(apdu)
            await super().confirmation(apdu)

    silent_port, client_port = _free_udp_ports(2)
    client = _app(Recording, 101, client_port, apduTimeout=200, numberOfApduRetries=0)
    silent = Address(f"127.0.0.1:{silent_port}")
    try:
        read = _read(silent)
        future = Application.request(client, read)
        assert isinstance(future, asyncio.Future)
        assert read.apduInvokeID is not None
        assert any(apdu is read for apdu, _ in client._requests[silent])
        with pytest.raises(AbortPDU):
            await future
    finally:
        client.close()

    [abort] = client.confirmations
    assert throttle_module.is_local_no_response(abort)
    assert abort.pduSource == silent
    assert silent not in client._requests


@pytest.mark.loopback
async def test_hub_fails_reads_to_a_silent_device_at_once_but_sends_writes() -> None:
    from custom_components.bacnet_hub.server import HubApp

    silent_port, hub_port = _free_udp_ports(2)
    loop = asyncio.get_running_loop()
    transport, listener = await loop.create_datagram_endpoint(
        _CountingProtocol, local_addr=("127.0.0.1", silent_port)
    )
    hub = _app(HubApp, 8123, hub_port, apduTimeout=200, numberOfApduRetries=0)
    silent = Address(f"127.0.0.1:{silent_port}")
    target = ObjectIdentifier("analog-value,1")
    try:
        with pytest.raises(AbortPDU):
            await hub.read_property(silent, target, "present-value")
        assert listener.received == 1

        started = loop.time()
        with pytest.raises(PeerSilentError):
            await hub.read_property(silent, target, "present-value")
        assert loop.time() - started < 0.1
        assert listener.received == 1

        with pytest.raises(AbortPDU):
            await hub.write_property(silent, target, "present-value", 1.0)
        assert listener.received == 2
    finally:
        hub.close()
        transport.close()


@pytest.mark.loopback
async def test_i_am_of_a_silent_device_lifts_the_silence() -> None:
    from bacpypes3.local.analog import AnalogValueObject

    from custom_components.bacnet_hub.server import HubApp

    device_port, hub_port = _free_udp_ports(2)
    hub = _app(HubApp, 8123, hub_port, apduTimeout=200, numberOfApduRetries=0)
    device_address = Address(f"127.0.0.1:{device_port}")
    target = ObjectIdentifier("analog-value,1")
    device = None
    try:
        with pytest.raises(AbortPDU):
            await hub.read_property(device_address, target, "present-value")
        with pytest.raises(PeerSilentError):
            await hub.read_property(device_address, target, "present-value")

        value = AnalogValueObject(objectIdentifier=target, objectName="av", presentValue=4.0)
        device = _app(Application, 100, device_port, value)
        device.i_am(address=Address(f"127.0.0.1:{hub_port}"))
        async with asyncio.timeout(3):
            while hub.throttle.snapshot()[device_address]["silent"]:
                await asyncio.sleep(0.01)

        assert await hub.read_property(device_address, target, "present-value") == 4.0
    finally:
        hub.close()
        if device is not None:
            device.close()


@pytest.mark.loopback
async def test_cancelled_read_keeps_its_invoke_id_until_bacpypes3_ends_it() -> None:
    from custom_components.bacnet_hub.server import HubApp

    silent_port, hub_port = _free_udp_ports(2)
    hub = _app(HubApp, 8123, hub_port, apduTimeout=300, numberOfApduRetries=0)
    silent = Address(f"127.0.0.1:{silent_port}")
    try:
        reading = asyncio.create_task(
            hub.read_property(silent, ObjectIdentifier("analog-value,1"), "present-value")
        )
        await asyncio.sleep(0.05)
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        assert len(hub._requests[silent]) == 1

        async with asyncio.timeout(3):
            while silent in hub._requests:
                await asyncio.sleep(0.01)
        assert hub.throttle.snapshot()[silent]["in_flight"] == 0
    finally:
        hub.close()


async def test_request_cancelled_just_before_the_device_falls_silent(throttle, network) -> None:
    """The caller's cancel and the silence land in the same loop turn; the
    queued entry is dropped without an error in a callback."""
    errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: errors.append(context))
    reads = [_read(instance=100 + i) for i in range(OWN_LIMIT)]
    first = [throttle.request(read) for read in reads][0]
    queued = _read(instance=1)
    caller = throttle.request(queued)

    network.future(reads[0]).set_exception(_no_response())
    caller.cancel()
    await _settle()

    assert throttle_module.is_local_no_response(first.exception())
    assert errors == []
    assert caller.cancelled()
    assert not network.has(queued)


async def test_request_cancelled_just_before_a_slot_frees_is_not_sent(throttle, network) -> None:
    reads = [_read(instance=100 + i) for i in range(OWN_LIMIT)]
    for read in reads:
        throttle.request(read)
    queued = _read(instance=1)
    caller = throttle.request(queued)

    network.future(reads[0]).set_result(None)
    caller.cancel()
    await _settle()

    assert not network.has(queued)
