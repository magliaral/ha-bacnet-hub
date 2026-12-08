"""WriteProperty requests on objects the hub publishes (BACnet -> HA)."""

from __future__ import annotations

from typing import Any

import pytest
from bacpypes3.apdu import SimpleAckPDU, WritePropertyRequest
from bacpypes3.constructeddata import Any as BacAny
from bacpypes3.errors import ExecutionError
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.primitivedata import ObjectIdentifier, Real

import custom_components.bacnet_hub.server as server_module
from custom_components.bacnet_hub.server import HubApp

OID = ObjectIdentifier("analog-value,1")


class FakePublisher:
    def __init__(self, obj: Any, *, writable: bool = True) -> None:
        self.by_oid = {OID: obj}
        self.map_by_oid = {OID: {"entity_id": "input_number.setpoint"}}
        self.writable = writable
        self.hass = None
        self.forwarded: list[float] = []

    def is_mapping_writable(self, mapping: dict[str, Any]) -> bool:
        return self.writable

    async def forward_to_ha_from_bacnet(self, mapping: dict[str, Any], value: Any) -> None:
        self.forwarded.append(float(value))


def _published_value(value: float = 1.0) -> tuple[AnalogValueObject, list[tuple[float, float]]]:
    """A published analog value with a property monitor, the hook bacpypes3's
    COV detection uses, recording every presentValue change it sees."""
    obj = AnalogValueObject(objectIdentifier=OID, objectName="setpoint", presentValue=value)
    changes: list[tuple[float, float]] = []
    obj._property_monitors["presentValue"].append(
        lambda old, new: changes.append((float(old), float(new)))
    )
    return obj, changes


def _hub_app(obj: Any, publisher: FakePublisher, monkeypatch) -> tuple[HubApp, list[Any]]:
    """A HubApp shell without the network stack, enough for the write path."""
    app = HubApp.__new__(HubApp)
    app.publisher = publisher
    app._bg_tasks = set()
    app.responses: list[Any] = []
    app.get_object_id = lambda oid: obj if oid == OID else None

    async def _response(pdu: Any) -> None:
        app.responses.append(pdu)

    app.response = _response

    scheduled: list[Any] = []
    monkeypatch.setattr(
        server_module,
        "create_logged_task",
        lambda hass, coro, **kwargs: scheduled.append(coro),
    )
    return app, scheduled


def _write_request(value: float) -> WritePropertyRequest:
    return WritePropertyRequest(
        objectIdentifier=OID,
        propertyIdentifier="presentValue",
        propertyValue=BacAny(Real(value)),
    )


async def test_write_updates_object_acks_and_forwards_once(monkeypatch) -> None:
    obj, changes = _published_value(1.0)
    publisher = FakePublisher(obj)
    app, scheduled = _hub_app(obj, publisher, monkeypatch)

    await app.do_WritePropertyRequest(_write_request(5.0))
    for coro in scheduled:
        await coro

    assert float(obj.presentValue) == pytest.approx(5.0)
    assert len(app.responses) == 1 and isinstance(app.responses[0], SimpleAckPDU)
    assert publisher.forwarded == [pytest.approx(5.0)]
    # COV subscribers end up with the written value.
    assert changes and changes[-1] == (pytest.approx(1.0), pytest.approx(5.0))


async def test_write_reports_the_change_to_cov_detection_exactly_once(monkeypatch) -> None:
    """bacpypes3 passes WriteProperty changes to the property monitors itself;
    the hub must not bounce the value back and forth on top of that."""
    obj, changes = _published_value(1.0)
    app, scheduled = _hub_app(obj, FakePublisher(obj), monkeypatch)

    await app.do_WritePropertyRequest(_write_request(5.0))
    for coro in scheduled:
        await coro

    assert changes == [(pytest.approx(1.0), pytest.approx(5.0))]


async def test_write_to_read_only_mapping_is_denied_before_the_object_changes(monkeypatch) -> None:
    obj, changes = _published_value(1.0)
    publisher = FakePublisher(obj, writable=False)
    app, scheduled = _hub_app(obj, publisher, monkeypatch)

    with pytest.raises(ExecutionError):
        await app.do_WritePropertyRequest(_write_request(5.0))

    assert float(obj.presentValue) == pytest.approx(1.0)
    assert changes == []
    assert app.responses == []
    assert scheduled == []


async def test_write_echo_from_home_assistant_is_not_forwarded(monkeypatch) -> None:
    obj, _ = _published_value(1.0)
    obj._ha_guard = True
    publisher = FakePublisher(obj)
    app, scheduled = _hub_app(obj, publisher, monkeypatch)

    await app.do_WritePropertyRequest(_write_request(5.0))

    assert float(obj.presentValue) == pytest.approx(5.0)
    assert scheduled == []
