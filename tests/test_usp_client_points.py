"""Regression suite for imported points: commandable points subscribe their
priority array, the device's poller covers devices that decline it, and Home
Assistant commands write presentValue at the configured priority."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason, Error, RejectPDU, RejectReason

import custom_components.bacnet_hub.client_point_entities as entities_module
import custom_components.bacnet_hub.client_updates as updates_module
from custom_components.bacnet_hub.client_point_entities import (
    BacnetClientPointNumber,
    BacnetClientPointSensor,
    BacnetClientPointSwitch,
)
from custom_components.bacnet_hub.client_runtime import (
    _client_cov_unsupported,
    _cov_unsupported_key,
)
from custom_components.bacnet_hub.client_updates import client_updates
from custom_components.bacnet_hub.const import DOMAIN, POINT_MISSING_KEY
from custom_components.bacnet_hub.protocol.poller import CONTROL_POLL_SECONDS, POLL_SECONDS, Stream
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError

ADDRESS = "192.168.1.10"
BO_POINT = {
    "point_key": "bo_2", "type_slug": "bo", "object_type": "binary-output", "object_instance": 2,
    "object_identifier": "binary-output,2", "client_address": ADDRESS,
    "has_priority_array": True, "present_value": 0,
}
AO_POINT = {
    "point_key": "ao_3", "type_slug": "ao", "object_type": "analog-output", "object_instance": 3,
    "object_identifier": "analog-output,3", "client_address": ADDRESS,
    "has_priority_array": True, "present_value": 20.0,
}
AI_POINT = {
    "point_key": "ai_1", "type_slug": "ai", "object_type": "analog-input", "object_instance": 1,
    "object_identifier": "analog-input,1", "client_address": ADDRESS,
    "has_priority_array": False, "present_value": 21.5,
}


class FakeApp:
    def __init__(self) -> None:
        self._hub_cov_contexts: dict[Any, Any] = {}
        self.writes: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def write_property(self, *args: Any, **kwargs: Any) -> None:
        self.writes.append((args, kwargs))


def _hass(app: FakeApp, point: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            DOMAIN: {
                "client_point_cache": {"entry1": {"client_5": {point["point_key"]: dict(point)}}},
                "servers": {"entry1": SimpleNamespace(app=app, instance=8123)},
            }
        }
    )


@pytest.fixture
def runtime(monkeypatch) -> SimpleNamespace:
    """Stub the network side of COV registration and record what the entity
    asks for; the entity logic under test stays real."""
    recorded = SimpleNamespace(properties=[], declined={}, tasks=0)

    async def _open_context(app: Any, **kwargs: Any) -> tuple[Any, None]:
        return SimpleNamespace(issue_confirmed_notifications=True), None

    async def _open_property(context: Any, property_name: str) -> BaseException | None:
        recorded.properties.append(property_name)
        return recorded.declined.get(property_name)

    def _task(hass: Any, coro: Any, **kwargs: Any) -> None:
        recorded.tasks += 1
        coro.close()

    monkeypatch.setattr(entities_module, "_open_cov_subscription_context", _open_context)
    monkeypatch.setattr(entities_module, "_open_cov_property_subscription", _open_property)
    monkeypatch.setattr(entities_module, "create_logged_task", _task)
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    monkeypatch.setattr(entities_module, "async_call_later", lambda *a, **k: lambda: None)
    monkeypatch.setattr(entities_module, "_entry_write_priority", lambda hass, entry_id: 10)
    monkeypatch.setattr(updates_module, "async_call_later", lambda *a, **k: lambda: None)
    return recorded


def _polled(entity: Any) -> Any:
    """Register the entity with its device's poller, as when it is added."""
    entity._updates = client_updates(entity.hass, "entry1", "client_5", 5)
    entity._updates.register(
        entity._point_key, entity._get_point()["object_type"], entity._async_reregister_cov
    )
    entity._sync_poll()
    return entity._updates


async def test_commandable_point_subscribes_its_priority_array(runtime) -> None:
    entity = BacnetClientPointSwitch(_hass(FakeApp(), BO_POINT), "entry1", "client_5", 5, "bo_2")

    await entity._async_register_cov()

    assert runtime.properties == ["priorityArray"]
    assert entity._cov_covers_priority_properties()


async def test_point_without_priority_array_subscribes_no_property(runtime) -> None:
    entity = BacnetClientPointSensor(_hass(FakeApp(), AI_POINT), "entry1", "client_5", 5, "ai_1")

    await entity._async_register_cov()

    assert entity._cov_registered
    assert runtime.properties == []


async def test_priority_poll_covers_a_declined_priority_array_subscription(runtime) -> None:
    runtime.declined["priorityArray"] = Error(
        service_choice=28, errorClass="property", errorCode="notCovProperty"
    )
    entity = BacnetClientPointSwitch(_hass(FakeApp(), BO_POINT), "entry1", "client_5", 5, "bo_2")
    updates = _polled(entity)

    await entity._async_register_cov()

    assert not entity._cov_covers_priority_properties()
    assert updates.poll_interval("bo_2", Stream.PRIORITY) == POLL_SECONDS
    assert updates.poll_interval("bo_2", Stream.VALUE) == CONTROL_POLL_SECONDS


@pytest.mark.parametrize(
    ("error", "remembered"),
    [
        (Error(service_choice=28, errorClass="services", errorCode="optionalFunctionalityNotSupported"), True),
        (RejectPDU(1, RejectReason.unrecognizedService), True),
        (Error(service_choice=28, errorClass="property", errorCode="notCovProperty"), True),
        (Error(service_choice=28, errorClass="resources", errorCode="noSpaceToAddListElement"), False),
        (Error(service_choice=28, errorClass="object", errorCode="unknownObject"), False),
        (AbortPDU(True, 1, AbortReason.preemptedByHigherPriorityTask), False),
        (TimeoutError(), False),
    ],
)
async def test_only_a_refusal_marks_the_property_subscription_unsupported(
    runtime, error: BaseException, remembered: bool
) -> None:
    """A full COV table, a missing object or silence is retried on the next
    registration; only a refusal is remembered for the object type."""
    runtime.declined["priorityArray"] = error
    entity = BacnetClientPointSwitch(_hass(FakeApp(), BO_POINT), "entry1", "client_5", 5, "bo_2")

    await entity._async_register_cov()

    unsupported = _client_cov_unsupported(entity.hass, "entry1", "client_5")
    assert (_cov_unsupported_key("binary-output,2", "priorityArray") in unsupported) is remembered


async def test_priority_poll_stops_while_cov_covers_the_priority_array(runtime) -> None:
    entity = BacnetClientPointSwitch(_hass(FakeApp(), BO_POINT), "entry1", "client_5", 5, "bo_2")
    updates = _polled(entity)
    assert updates.poll_interval("bo_2", Stream.PRIORITY) == POLL_SECONDS

    await entity._async_register_cov()

    assert updates.poll_interval("bo_2", Stream.PRIORITY) is None
    assert updates.poll_interval("bo_2", Stream.VALUE) == CONTROL_POLL_SECONDS


async def test_a_point_without_priority_array_gets_only_the_control_poll(runtime) -> None:
    entity = BacnetClientPointSensor(_hass(FakeApp(), AI_POINT), "entry1", "client_5", 5, "ai_1")
    updates = _polled(entity)

    await entity._async_register_cov()

    assert updates.poll_interval("ai_1", Stream.PRIORITY) is None
    assert updates.poll_interval("ai_1", Stream.VALUE) == CONTROL_POLL_SECONDS


async def test_a_point_the_device_no_longer_lists_is_not_polled(runtime) -> None:
    entity = BacnetClientPointSwitch(
        _hass(FakeApp(), {**BO_POINT, POINT_MISSING_KEY: True}), "entry1", "client_5", 5, "bo_2"
    )
    updates = _polled(entity)

    await entity._async_register_cov()

    assert updates.poll_interval("bo_2", Stream.VALUE) is None
    assert updates.poll_interval("bo_2", Stream.PRIORITY) is None


@pytest.mark.parametrize(("command", "written"), [("async_turn_on", 1), ("async_turn_off", 0)])
async def test_switch_commands_write_at_the_configured_priority(
    runtime, command: str, written: int
) -> None:
    app = FakeApp()
    entity = BacnetClientPointSwitch(_hass(app, BO_POINT), "entry1", "client_5", 5, "bo_2")

    await getattr(entity, command)()

    [(args, kwargs)] = app.writes
    assert args[:4] == (ADDRESS, "binary-output,2", "presentValue", written)
    assert kwargs.get("priority") == 10
    assert kwargs.get("array_index") is None


async def test_number_writes_at_the_configured_priority(runtime) -> None:
    app = FakeApp()
    entity = BacnetClientPointNumber(_hass(app, AO_POINT), "entry1", "client_5", 5, "ao_3")

    await entity.async_set_native_value(22.5)

    [(args, kwargs)] = app.writes
    assert args[:4] == (ADDRESS, "analog-output,3", "presentValue", 22.5)
    assert kwargs.get("priority") == 10
    assert kwargs.get("array_index") is None


@pytest.mark.parametrize(
    ("error", "retry_in", "next_delay", "rescan"),
    [
        (AbortPDU(False, 1, AbortReason.noResponse), 10.0, 20.0, True),
        (PeerSilentError(25.0), 25.0, 10.0, False),
        (PeerSilentError(3.0), 10.0, 10.0, False),
    ],
)
async def test_refusal_because_the_device_is_silent_keeps_the_backoff(
    runtime, monkeypatch, error: BaseException, retry_in: float, next_delay: float, rescan: bool
) -> None:
    """A request the throttle did not send says nothing new about the
    device: no longer backoff, no rescan, retry once it may be asked."""
    sent: list[str] = []
    delays: list[float] = []

    async def _open_context(app: Any, **kwargs: Any) -> tuple[None, BaseException]:
        return None, error

    monkeypatch.setattr(entities_module, "_open_cov_subscription_context", _open_context)
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda hass, signal, *a: sent.append(signal))
    monkeypatch.setattr(
        entities_module, "async_call_later", lambda hass, delay, action: delays.append(delay) or (lambda: None)
    )
    entity = BacnetClientPointSensor(_hass(FakeApp(), AI_POINT), "entry1", "client_5", 5, "ai_1")

    await entity._async_register_cov()

    assert not entity._cov_registered
    assert delays == [retry_in + 0.5]
    assert entity._cov_retry_delay_seconds == next_delay
    assert any("rescan" in signal for signal in sent) is rescan


@pytest.mark.parametrize(
    ("outcome", "level"),
    [
        (AbortPDU(False, 1, AbortReason.noResponse), "DEBUG"),
        (PeerSilentError(30.0), "DEBUG"),
        (Error(service_choice=5, errorClass="object", errorCode="unknownObject"), "DEBUG"),
        (Error(service_choice=5, errorClass="services", errorCode="serviceRequestDenied"), "WARNING"),
    ],
)
async def test_only_a_refused_cancel_is_a_warning_at_removal(
    runtime, caplog, outcome: BaseException, level: str
) -> None:
    entity = BacnetClientPointSensor(_hass(FakeApp(), AI_POINT), "entry1", "client_5", 5, "ai_1")

    async def _aexit(*args: Any) -> BaseException:
        return outcome

    with caplog.at_level("DEBUG", logger=entities_module.__name__):
        await entity._async_cleanup_cov_context(SimpleNamespace(__aexit__=_aexit), final=True)

    [record] = [r for r in caplog.records if "COV cancel" in r.getMessage()]
    assert record.levelname == level
