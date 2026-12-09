"""Tests for the hub's COV subscription contexts and notification dispatch."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    ConfirmedCOVNotificationRequest,
    ErrorRejectAbortNack,
    SimpleAckPDU,
    SubscribeCOVRequest,
    UnconfirmedCOVNotificationRequest,
)
from bacpypes3.basetypes import PropertyIdentifier, PropertyReference, PropertyValue
from bacpypes3.constructeddata import Any as BacAny
from bacpypes3.errors import ServicesError
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier, Real

from custom_components.bacnet_hub.client_runtime import (
    DEFAULT_COV_PROCESS_IDENTIFIER,
    CovObjectSubscription,
    _async_refresh_cov_subscription,
    _cov_process_identifier,
    _open_cov_subscription_context,
)
from custom_components.bacnet_hub.protocol.errors import FailureKind, classify
from custom_components.bacnet_hub.server import HubApp

ADDRESS = "192.168.1.10"
OID = "analog-input,0"


class _Rejected(ErrorRejectAbortNack):
    """Stand-in for an Error/Reject/Abort response."""

    reason = "optionalFunctionalityNotSupported"


class FakeApp:
    """Records requests and answers them from a queue (None = SimpleAck);
    error answers are raised, as bacpypes3 0.1.1 does."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self._hub_cov_contexts: dict[Any, Any] = {}
        self.requests: list[Any] = []
        self.responses = list(responses or [])

    async def request(self, apdu: Any) -> Any:
        self.requests.append(apdu)
        response = self.responses.pop(0) if self.responses else None
        if isinstance(response, BaseException):
            raise response
        return response


def _key(pid: int = 8123, oid: str = OID) -> tuple[Any, int, Any]:
    return (Address(ADDRESS), pid, ObjectIdentifier(oid))


def _subscribe_requests(app: FakeApp) -> list[SubscribeCOVRequest]:
    return [r for r in app.requests if isinstance(r, SubscribeCOVRequest)]


# --- process identifier -----------------------------------------------------


@pytest.mark.parametrize(
    ("hub_instance", "expected"),
    [(8123, 8123), ("4711", 4711), (1, 1), (4194303, 4194303)],
)
def test_process_identifier_is_hub_instance(hub_instance: Any, expected: int) -> None:
    assert _cov_process_identifier(hub_instance) == expected


@pytest.mark.parametrize("hub_instance", [None, 0, -5, 4194304, "abc"])
def test_process_identifier_falls_back_when_out_of_range(hub_instance: Any) -> None:
    assert _cov_process_identifier(hub_instance) == DEFAULT_COV_PROCESS_IDENTIFIER == 8123


# --- subscribe / cancel ------------------------------------------------------


async def test_open_subscribes_confirmed_and_registers_by_object() -> None:
    app = FakeApp()

    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert err is None and context is not None
    requests = _subscribe_requests(app)
    assert len(requests) == 1
    req = requests[0]
    assert req.subscriberProcessIdentifier == 8123
    assert req.monitoredObjectIdentifier == ObjectIdentifier(OID)
    assert bool(req.issueConfirmedNotifications) is True  # bacpypes3 Boolean coerces to 1
    assert req.lifetime == 600
    assert app._hub_cov_contexts[_key()] is context
    assert context.issue_confirmed_notifications is True
    # the hub owns the renewal schedule; bacpypes3's timer is never armed
    assert context.refresh_subscription_handle is None


async def test_two_objects_share_the_process_id() -> None:
    app = FakeApp()

    ctx_a, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier="analog-input,0", process_id=8123, lifetime=600
    )
    ctx_b, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier="binary-output,3", process_id=8123, lifetime=600
    )

    assert ctx_a is not None and ctx_b is not None
    assert set(app._hub_cov_contexts) == {_key(oid="analog-input,0"), _key(oid="binary-output,3")}


async def test_open_falls_back_to_unconfirmed_when_rejected() -> None:
    app = FakeApp(responses=[_Rejected(), None])

    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert err is None and context is not None
    requests = _subscribe_requests(app)
    assert [r.issueConfirmedNotifications for r in requests] == [True, False]
    assert {r.subscriberProcessIdentifier for r in requests} == {8123}
    assert context.issue_confirmed_notifications is False
    assert app._hub_cov_contexts[_key()] is context


async def test_open_reports_error_when_both_modes_rejected() -> None:
    app = FakeApp(responses=[_Rejected(), _Rejected()])

    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert context is None
    assert isinstance(err, ErrorRejectAbortNack)
    assert app._hub_cov_contexts == {}


async def test_open_without_registry_is_unsupported() -> None:
    context, err = await _open_cov_subscription_context(
        SimpleNamespace(), address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is None
    assert isinstance(err, RuntimeError) and str(err) == "cov_not_supported"


async def test_aexit_sends_cancel_form_and_deregisters() -> None:
    app = FakeApp()
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None

    outcome = await context.__aexit__(None, None, None)

    assert outcome is None
    cancel = _subscribe_requests(app)[-1]
    assert cancel.subscriberProcessIdentifier == 8123
    assert cancel.monitoredObjectIdentifier == ObjectIdentifier(OID)
    assert cancel.issueConfirmedNotifications is None
    assert cancel.lifetime is None
    assert app._hub_cov_contexts == {}
    assert context.refresh_subscription_handle is None


async def test_aexit_returns_device_error_instead_of_raising() -> None:
    app = FakeApp(responses=[None, _Rejected()])
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None

    outcome = await context.__aexit__(None, None, None)

    assert isinstance(outcome, ErrorRejectAbortNack)
    assert app._hub_cov_contexts == {}


async def test_reopening_same_object_closes_stale_context() -> None:
    app = FakeApp()
    stale, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert stale is not None

    fresh, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert err is None and fresh is not None and fresh is not stale
    assert app._hub_cov_contexts[_key()] is fresh
    kinds = [
        (r.lifetime is None and r.issueConfirmedNotifications is None)
        for r in _subscribe_requests(app)
    ]
    # subscribe, cancel(stale), subscribe
    assert kinds == [False, True, False]
    assert stale.refresh_subscription_handle is None


# --- renewal -----------------------------------------------------------------


async def test_refresh_renews_in_place_and_owns_the_timer() -> None:
    app = FakeApp()
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None
    # The hub owns the renewal schedule: no bacpypes3 timer is armed.
    assert context.refresh_subscription_handle is None

    await _async_refresh_cov_subscription(context)

    assert context.refresh_subscription_handle is None
    requests = _subscribe_requests(app)
    assert len(requests) == 2
    renew = requests[-1]
    assert renew.subscriberProcessIdentifier == 8123
    assert renew.monitoredObjectIdentifier == ObjectIdentifier(OID)
    assert bool(renew.issueConfirmedNotifications) is True
    assert renew.lifetime == 600
    # still registered, no cancel was sent
    assert app._hub_cov_contexts[_key()] is context


async def test_refresh_propagates_rejection() -> None:
    app = FakeApp(responses=[None, _Rejected()])
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None

    with pytest.raises(ErrorRejectAbortNack):
        await _async_refresh_cov_subscription(context)
    assert context.refresh_subscription_handle is None


# --- notification dispatch in HubApp ---------------------------------------


def _notification(cls: type, pid: int = 8123, oid: str = OID, value: float = 21.5) -> Any:
    apdu = cls(
        subscriberProcessIdentifier=pid,
        initiatingDeviceIdentifier=ObjectIdentifier("device,1031010"),
        monitoredObjectIdentifier=ObjectIdentifier(oid),
        timeRemaining=500,
        listOfValues=[
            PropertyValue(
                propertyIdentifier=PropertyIdentifier.presentValue,
                propertyValue=BacAny(Real(value)),
            )
        ],
    )
    apdu.pduSource = Address(ADDRESS)
    return apdu


def _hub_app() -> Any:
    """A HubApp shell without the network stack, enough for the dispatch."""
    app = HubApp.__new__(HubApp)
    app._hub_cov_contexts = {}
    app._cov_contexts = {}
    app.responses: list[Any] = []

    async def _response(pdu: Any) -> None:
        app.responses.append(pdu)

    app.response = _response
    return app


async def test_confirmed_notification_is_routed_by_object_and_acked() -> None:
    app = _hub_app()
    ctx_a = CovObjectSubscription(app, Address(ADDRESS), ObjectIdentifier(OID), 8123, True, 600)
    ctx_b = CovObjectSubscription(
        app, Address(ADDRESS), ObjectIdentifier("binary-output,3"), 8123, True, 600
    )
    app._hub_cov_contexts[ctx_a.registry_key] = ctx_a
    app._hub_cov_contexts[ctx_b.registry_key] = ctx_b

    await app.do_ConfirmedCOVNotificationRequest(
        _notification(ConfirmedCOVNotificationRequest, oid="binary-output,3", value=1.0)
    )

    assert ctx_a.queue.qsize() == 0
    assert ctx_b.queue.qsize() == 1
    assert len(app.responses) == 1 and isinstance(app.responses[0], SimpleAckPDU)


async def test_notification_before_the_subscribe_ack_reaches_the_context() -> None:
    """F4: a device may send the first notification before it acknowledges
    the SubscribeCOV; it must find the context instead of being refused."""
    app = _hub_app()

    async def _request(apdu: Any) -> None:
        await app.do_ConfirmedCOVNotificationRequest(
            _notification(ConfirmedCOVNotificationRequest)
        )

    app.request = _request

    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert err is None and context is not None
    assert context.queue.qsize() == 1
    assert len(app.responses) == 1 and isinstance(app.responses[0], SimpleAckPDU)


async def test_unconfirmed_notification_is_routed_without_ack() -> None:
    app = _hub_app()
    ctx = CovObjectSubscription(app, Address(ADDRESS), ObjectIdentifier(OID), 8123, False, 600)
    app._hub_cov_contexts[ctx.registry_key] = ctx

    await app.do_UnconfirmedCOVNotificationRequest(
        _notification(UnconfirmedCOVNotificationRequest)
    )

    assert ctx.queue.qsize() == 1
    assert app.responses == []


async def test_unknown_subscription_falls_back_to_bacpypes3_error() -> None:
    app = _hub_app()

    with pytest.raises(ServicesError):
        await app.do_ConfirmedCOVNotificationRequest(
            _notification(ConfirmedCOVNotificationRequest, pid=999)
        )
    # unconfirmed: bacpypes3 silently drops unknown subscriptions
    await app.do_UnconfirmedCOVNotificationRequest(
        _notification(UnconfirmedCOVNotificationRequest, pid=999)
    )
    assert app.responses == []


async def test_queued_value_decodes_to_present_value() -> None:
    """get_value() is inherited; make sure our context still resolves values."""
    app = _hub_app()
    app.device_info_cache = SimpleNamespace(get_device_info=_no_device_info)
    ctx = CovObjectSubscription(app, Address(ADDRESS), ObjectIdentifier(OID), 8123, True, 600)
    app._hub_cov_contexts[ctx.registry_key] = ctx

    await app.do_UnconfirmedCOVNotificationRequest(
        _notification(UnconfirmedCOVNotificationRequest, value=21.5)
    )
    prop, value = await asyncio.wait_for(ctx.get_value(), timeout=1.0)

    assert prop == PropertyIdentifier.presentValue
    assert float(value) == pytest.approx(21.5)


async def _no_device_info(_address: Any) -> None:
    return None


# --- SubscribeCOVProperty (Phase B) ------------------------------------------

from bacpypes3.apdu import SubscribeCOVPropertyRequest  # noqa: E402

from custom_components.bacnet_hub.client_runtime import (  # noqa: E402
    _open_cov_property_subscription,
)


def _property_requests(app: FakeApp) -> list[SubscribeCOVPropertyRequest]:
    return [r for r in app.requests if isinstance(r, SubscribeCOVPropertyRequest)]


async def _object_context(app: FakeApp) -> CovObjectSubscription:
    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier="binary-output,3", process_id=8123, lifetime=600
    )
    assert err is None and context is not None
    return context


async def test_property_subscription_shares_pid_and_object() -> None:
    app = FakeApp()
    context = await _object_context(app)

    err = await _open_cov_property_subscription(context, "priorityArray")

    assert err is None
    assert len(context.property_subscriptions) == 1
    req = _property_requests(app)[0]
    assert req.subscriberProcessIdentifier == 8123
    assert req.monitoredObjectIdentifier == ObjectIdentifier("binary-output,3")
    assert req.monitoredPropertyIdentifier.propertyIdentifier == PropertyIdentifier.priorityArray
    assert req.monitoredPropertyIdentifier.propertyArrayIndex is None
    assert bool(req.issueConfirmedNotifications) is True
    assert req.lifetime == 600
    assert req.covIncrement is None
    # not registered on its own: notifications go to the object context
    assert list(app._hub_cov_contexts.values()) == [context]


async def test_property_subscription_inherits_unconfirmed_mode() -> None:
    app = FakeApp(responses=[_Rejected(), None])
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None and context.issue_confirmed_notifications is False

    assert await _open_cov_property_subscription(context, "outOfService") is None
    assert bool(_property_requests(app)[0].issueConfirmedNotifications) is False


async def test_declined_property_subscription_is_reported_not_kept() -> None:
    app = FakeApp()
    context = await _object_context(app)
    app.responses = [_Rejected()]

    err = await _open_cov_property_subscription(context, "relinquishDefault")

    assert isinstance(err, ErrorRejectAbortNack)
    assert context.property_subscriptions == []


async def test_object_aexit_cancels_property_subscriptions_first() -> None:
    app = FakeApp()
    context = await _object_context(app)
    assert await _open_cov_property_subscription(context, "priorityArray") is None
    assert await _open_cov_property_subscription(context, "relinquishDefault") is None
    app.requests.clear()

    outcome = await context.__aexit__(None, None, None)

    assert outcome is None
    assert context.property_subscriptions == []
    assert app._hub_cov_contexts == {}
    kinds = [type(r).__name__ for r in app.requests]
    assert kinds == [
        "SubscribeCOVPropertyRequest",
        "SubscribeCOVPropertyRequest",
        "SubscribeCOVRequest",
    ]
    for req in app.requests[:2]:
        assert req.lifetime is None and req.issueConfirmedNotifications is None
        assert req.monitoredPropertyIdentifier is not None


async def test_object_is_cancelled_when_a_property_cancel_is_not_answered(monkeypatch) -> None:
    app = FakeApp()
    context = await _object_context(app)
    assert await _open_cov_property_subscription(context, "priorityArray") is None
    app.requests.clear()
    answer = app.request

    async def _property_cancel_unanswered(apdu: Any) -> Any:
        if type(apdu).__name__ == "SubscribeCOVPropertyRequest":
            app.requests.append(apdu)
            raise _no_response()
        return await answer(apdu)

    monkeypatch.setattr(app, "request", _property_cancel_unanswered)

    outcome = await context.__aexit__(None, None, None)

    assert classify(outcome) is FailureKind.NO_ANSWER
    assert [type(r).__name__ for r in app.requests] == [
        "SubscribeCOVPropertyRequest",
        "SubscribeCOVRequest",
    ]
    assert app._hub_cov_contexts == {}


async def test_aexit_returns_raised_cancel_error() -> None:
    # A device that dropped the object answers the cancel with unknown-object;
    # bacpypes3 raises it, which must not escape the entity teardown.
    app = FakeApp()
    context = await _object_context(app)
    assert await _open_cov_property_subscription(context, "priorityArray") is None
    app.responses = [_Rejected(), _Rejected()]

    outcome = await context.__aexit__(None, None, None)

    assert isinstance(outcome, ErrorRejectAbortNack)
    assert context.property_subscriptions == []
    assert app._hub_cov_contexts == {}


async def test_refresh_renews_property_subscriptions_too() -> None:
    app = FakeApp()
    context = await _object_context(app)
    assert await _open_cov_property_subscription(context, "outOfService") is None
    app.requests.clear()

    await _async_refresh_cov_subscription(context)

    kinds = [type(r).__name__ for r in app.requests]
    assert kinds == ["SubscribeCOVRequest", "SubscribeCOVPropertyRequest"]
    assert all(r.lifetime == 600 for r in app.requests)


def test_set_bacpypes_debug_toggles_module_flags() -> None:
    import logging

    import bacpypes3.service.cov as cov_module
    from bacpypes3.debugging import module_loggers

    from custom_components.bacnet_hub.server import set_bacpypes_debug

    logger = logging.getLogger("bacpypes3.service.cov")
    assert module_loggers[logger] is vars(cov_module)
    before = cov_module._debug
    try:
        assert "bacpypes3.service.cov" in set_bacpypes_debug(True)
        assert cov_module._debug == 1
        assert logger.level == logging.DEBUG
        assert "bacpypes3.service.cov" in set_bacpypes_debug(False)
        assert cov_module._debug == 0
        assert logger.level == logging.NOTSET
        # Unknown modules are skipped, not created.
        assert set_bacpypes_debug(True, ["bacpypes3.does_not_exist"]) == []
    finally:
        cov_module._debug = before
        logger.setLevel(logging.NOTSET)


async def test_debug_option_shows_which_property_a_read_asks_for(caplog) -> None:
    """With the debug option on, a client read names the property and array
    index (bacpypes3.service.object); this is how the log shows whether a
    device's object list was read in one request or element by element."""
    import logging

    import bacpypes3.service.object as object_module
    from bacpypes3.apdu import ReadPropertyACK, ReadPropertyRequest
    from bacpypes3.app import Application
    from bacpypes3.constructeddata import ArrayOf
    from bacpypes3.vendor import get_vendor_info

    from custom_components.bacnet_hub.server import BACPYPES_DEBUG_MODULES, set_bacpypes_debug

    assert "bacpypes3.service.object" in BACPYPES_DEBUG_MODULES

    objects = [ObjectIdentifier("device,1031010"), ObjectIdentifier(OID)]
    app = Application.__new__(Application)
    sent: list[Any] = []

    async def _get_vendor_info(device_address: Any = None) -> Any:
        return get_vendor_info(0)

    async def _request(apdu: Any) -> Any:
        sent.append(apdu)
        assert isinstance(apdu, ReadPropertyRequest)
        return ReadPropertyACK(
            objectIdentifier=apdu.objectIdentifier,
            propertyIdentifier=apdu.propertyIdentifier,
            propertyValue=BacAny(ArrayOf(ObjectIdentifier)(objects)),
        )

    app.get_vendor_info = _get_vendor_info
    app.request = _request

    logger = logging.getLogger("bacpypes3.service.object")
    before = object_module._debug
    try:
        assert "bacpypes3.service.object" in set_bacpypes_debug(True)
        with caplog.at_level(logging.DEBUG, logger="bacpypes3.service.object"):
            result = await app.read_object_list(ADDRESS, "device,1031010")
    finally:
        set_bacpypes_debug(False, ["bacpypes3.service.object"])
        object_module._debug = before
        logger.setLevel(logging.NOTSET)

    assert list(result) == objects
    assert len(sent) == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("read_object_list ") for message in messages)
    reads = [message for message in messages if message.startswith("read_property ")]
    assert len(reads) == 1 and "object-list" in reads[0] and reads[0].endswith(" None")


# --- silent devices ---------------------------------------------------------


def _no_response() -> AbortPDU:
    """What bacpypes3 raises once it gives up on an unanswered request."""
    return AbortPDU(False, 1, AbortReason.noResponse)


class SilentApp(FakeApp):
    """Never answers: models a device that drops SubscribeCOVProperty."""

    async def request(self, apdu: Any) -> Any:
        self.requests.append(apdu)
        raise _no_response()


@pytest.mark.parametrize("missing_answer", [_no_response(), TimeoutError()])
async def test_object_subscribe_fails_on_silent_device(missing_answer: BaseException) -> None:
    app = SilentApp()

    async def _unanswered(apdu: Any) -> Any:
        app.requests.append(apdu)
        raise missing_answer

    app.request = _unanswered
    context, err = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )

    assert context is None
    assert err is missing_answer
    assert app._hub_cov_contexts == {}
    # confirmed attempt only: no answer is not a rejection, so no unconfirmed retry
    assert len(app.requests) == 1


async def test_property_subscribe_fails_and_is_not_kept(monkeypatch) -> None:
    app = FakeApp()
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None

    async def _silent(apdu: Any) -> Any:
        app.requests.append(apdu)
        raise _no_response()

    monkeypatch.setattr(app, "request", _silent)

    err = await _open_cov_property_subscription(context, "priorityArray")

    assert classify(err) is FailureKind.NO_ANSWER
    assert context.property_subscriptions == []


def test_unsupported_cov_property_cache_is_per_client_and_object_type() -> None:
    from custom_components.bacnet_hub.client_runtime import (
        _client_cov_unsupported,
        _cov_unsupported_key,
    )

    hass = SimpleNamespace(data={})
    cache = _client_cov_unsupported(hass, "entry", "client_1")
    cache.add(_cov_unsupported_key("binary-output,3", "priorityArray"))

    assert _cov_unsupported_key("binary-output,0", "priorityArray") in cache
    assert _cov_unsupported_key("analog-output,0", "priorityArray") not in cache
    assert _client_cov_unsupported(hass, "entry", "client_2") == set()
    assert _client_cov_unsupported(hass, "entry", "client_1") is cache


# --- device Error answers (JoelBender/BACpypes3#134) ---------------------------

# Error-PDU as a controller sends it for SubscribeCOVProperty (service 28):
# invoke id 7, error class property (2), error code not-cov-property (44).
NOT_COV_PROPERTY_ERROR = bytes([0x50, 0x07, 28, 0x91, 0x02, 0x91, 0x2C])


def test_bacpypes3_registers_the_error_types_itself() -> None:
    """Since bacpypes3 0.1.0 the Error types of these confirmed services come
    from bacpypes3 (JoelBender/BACpypes3#134); importing the hub must not
    register or replace any, least of all the dedicated
    SubscribeCOVPropertyMultiple-Error of service 30. Checked in a fresh
    interpreter, because the test process imported the hub long ago."""
    script = textwrap.dedent(
        """
        import importlib, json
        importlib.import_module("homeassistant")
        from bacpypes3.apdu import error_types
        before = dict(error_types)
        importlib.import_module("custom_components.bacnet_hub.client_runtime")
        importlib.import_module("custom_components.bacnet_hub.server")
        print(json.dumps({
            "from_bacpypes3": sorted(k for k in range(27, 33) if k in before),
            "changed_by_hub": sorted(
                k for k in error_types if before.get(k) is not error_types[k]
            ),
            "service_30": getattr(error_types.get(30), "__name__", None),
        }))
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(completed.stdout.strip().splitlines()[-1])

    assert result["from_bacpypes3"] == [27, 28, 29, 30, 31, 32]
    assert result["changed_by_hub"] == []
    assert result["service_30"] == "SubscribeCOVPropertyMultipleError"


def test_subscribe_cov_property_error_answer_decodes() -> None:
    from bacpypes3.apdu import APCISequence, APDU
    from bacpypes3.basetypes import ErrorClass, ErrorCode
    from bacpypes3.pdu import PDU

    error = APCISequence.decode(APDU.decode(PDU(NOT_COV_PROPERTY_ERROR)))

    assert isinstance(error, ErrorRejectAbortNack)
    assert error.apduInvokeID == 7
    assert error.errorClass == ErrorClass.property
    assert error.errorCode == ErrorCode.notCovProperty
    assert "not-cov-property" in str(error)


async def test_undecodable_error_answer_resolves_the_pending_request() -> None:
    """An answer bacpypes3 cannot decode still reaches the waiting request as
    an error (bacpypes3 0.1.0, commit 605e8d0) instead of leaving it open."""
    from unittest.mock import AsyncMock, patch

    from bacpypes3.apdu import APDU, Error
    from bacpypes3.app import Application
    from bacpypes3.appservice import ApplicationServiceAccessPoint
    from bacpypes3.comm import ServiceAccessPoint
    from bacpypes3.pdu import PDU

    # the same Error-PDU, cut off after the error class
    answer = APDU.decode(PDU(NOT_COV_PROPERTY_ERROR[:5]))
    answer.pduSource = Address(ADDRESS)
    answer.pduDestination = Address("192.168.1.2")

    asap = ApplicationServiceAccessPoint.__new__(ApplicationServiceAccessPoint)
    with patch.object(ServiceAccessPoint, "sap_response", new_callable=AsyncMock) as passed_on:
        await asap.sap_response(answer)
    error = passed_on.call_args[0][1]

    assert isinstance(error, Error)
    assert error.apduInvokeID == 7
    assert error.pduSource == Address(ADDRESS)
    assert "invalid-tag" in str(error)

    request = SubscribeCOVPropertyRequest(
        subscriberProcessIdentifier=8123,
        monitoredObjectIdentifier=ObjectIdentifier(OID),
        issueConfirmedNotifications=True,
        lifetime=600,
        monitoredPropertyIdentifier=PropertyReference(propertyIdentifier="priorityArray"),
        destination=Address(ADDRESS),
    )
    request.apduInvokeID = 7
    future = asyncio.get_running_loop().create_future()
    app = Application.__new__(Application)
    app._requests = {Address(ADDRESS): [(request, future)]}

    await app.confirmation(error)

    assert future.done()
    assert future.exception() is error


async def test_property_subscription_reports_decoded_device_error() -> None:
    from bacpypes3.apdu import APCISequence, APDU
    from bacpypes3.pdu import PDU

    raw = bytes([0x50, 0x07, 28, 0x91, 0x02, 0x91, 0x2C])
    device_error = APCISequence.decode(APDU.decode(PDU(raw)))

    app = FakeApp(responses=[None, device_error])
    context, _ = await _open_cov_subscription_context(
        app, address=ADDRESS, object_identifier=OID, process_id=8123, lifetime=600
    )
    assert context is not None

    err = await _open_cov_property_subscription(context, "priorityArray")

    assert isinstance(err, ErrorRejectAbortNack)
    assert "not-cov-property" in str(err)
    assert context.property_subscriptions == []
