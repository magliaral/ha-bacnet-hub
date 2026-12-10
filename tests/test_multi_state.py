"""Multi-state inputs and outputs of BACnet clients."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.primitivedata import Null
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.exceptions import ServiceValidationError

import custom_components.bacnet_hub.client_point_entities as entities_module
from custom_components.bacnet_hub.client_point_entities import (
    BacnetClientPointSelect,
    BacnetClientPointSensor,
)
from custom_components.bacnet_hub.client_runtime import (
    CLIENT_POINT_PROPERTIES,
    _coerce_present_value,
    _multi_state_options,
    _supported_point_type,
)
from custom_components.bacnet_hub.const import DOMAIN

_STATES = ["Aus", "Stufe 1", "Stufe 2"]


def _point(type_slug: str, object_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "point_key": f"{type_slug}_1",
        "type_slug": type_slug,
        "object_type": object_type,
        "object_instance": 1,
        "client_address": "192.0.2.10",
        "state_text": list(_STATES),
        "present_value": 2,
        "status_flags": [],
        **extra,
    }


class FakeApp:
    def __init__(self) -> None:
        self.writes: list[tuple[Any, ...]] = []

    async def write_property(
        self, address: Any, objid: Any, prop: Any, value: Any, array_index: Any = None, priority: Any = None
    ) -> None:
        self.writes.append((objid, prop, value, priority))

    async def read_property_multiple(self, address: Any, parameters: list[Any]) -> list[Any]:
        return []


def _hass(point: dict[str, Any], app: Any = None) -> SimpleNamespace:
    hass = SimpleNamespace(data={})
    hass.data[DOMAIN] = {
        "client_point_cache": {"entry1": {"client_5": {point["point_key"]: dict(point)}}},
        "servers": {"entry1": SimpleNamespace(app=app or FakeApp())},
    }
    return hass


@pytest.mark.parametrize(
    ("object_type", "slug"),
    [("multi-state-input", "mi"), ("multi-state-output", "mo"), ("multi-state-value", "mv")],
)
def test_multi_state_objects_are_imported(object_type: str, slug: str) -> None:
    assert _supported_point_type(object_type) == (slug, object_type)
    assert {"stateText", "numberOfStates"} <= set(CLIENT_POINT_PROPERTIES[slug])


def test_only_outputs_and_values_read_their_priority_array() -> None:
    assert "priorityArray" not in CLIENT_POINT_PROPERTIES["mi"]
    assert "priorityArray" in CLIENT_POINT_PROPERTIES["mo"]


def test_multi_state_input_is_an_enum_sensor_of_its_state_texts() -> None:
    hass = _hass(_point("mi", "multi-state-input"))
    sensor = BacnetClientPointSensor(hass, "entry1", "client_5", 5, "mi_1")
    assert sensor.entity_id == "sensor.bacnet_doi_5_mi_1"

    sensor._apply_point_state(_point("mi", "multi-state-input"))
    assert sensor.device_class is SensorDeviceClass.ENUM
    assert sensor.options == _STATES
    assert sensor.native_value == "Stufe 1"
    assert sensor.native_unit_of_measurement is None
    assert sensor.state_class is None

    # A state number the texts do not cover is no option of the sensor.
    sensor._apply_point_state(_point("mi", "multi-state-input", present_value=7))
    assert sensor.native_value is None


def test_multi_state_input_without_texts_offers_the_state_numbers() -> None:
    point = _point("mi", "multi-state-input", state_text=None, number_of_states=4, present_value=3)
    sensor = BacnetClientPointSensor(_hass(point), "entry1", "client_5", 5, "mi_1")
    sensor._apply_point_state(point)
    assert sensor.options == ["1", "2", "3", "4"]
    assert sensor.native_value == "3"

    # Neither texts nor a number of states: the plain state number.
    point = _point("mi", "multi-state-input", state_text=None, present_value=3)
    sensor._apply_point_state(point)
    assert sensor.device_class is None
    assert sensor.options is None
    assert sensor.native_value == 3


async def test_every_option_stands_for_its_own_state(monkeypatch) -> None:
    monkeypatch.setattr(entities_module, "create_logged_task", lambda hass, coro, **kw: coro.close())
    point = _point(
        "mo",
        "multi-state-output",
        state_text=["Aus", "", "Auto", "Aus"],
        present_value=3,
        has_priority_array=True,
    )
    app = FakeApp()
    select = BacnetClientPointSelect(_hass(point, app), "entry1", "client_5", 5, "mo_1")
    select._apply_point_state(point)
    assert select.options == ["Aus", "2", "Auto", "Aus (4)"]
    assert select.current_option == "Auto"

    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    monkeypatch.setattr(entities_module, "_entry_write_priority", lambda hass, entry_id: 8)
    for option in ("Auto", "Aus (4)"):
        await select.async_select_option(option)
    assert [write[2] for write in app.writes] == [3, 4]


async def test_commandable_multi_state_output_is_a_select(monkeypatch) -> None:
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    monkeypatch.setattr(entities_module, "_entry_write_priority", lambda hass, entry_id: 8)
    point = _point(
        "mo",
        "multi-state-output",
        has_priority_array=True,
        priority_array=[None] * 7 + [2] + [None] * 8,
        relinquish_default=1,
    )
    # The delayed read-back is not part of this test.
    monkeypatch.setattr(entities_module, "create_logged_task", lambda hass, coro, **kw: coro.close())
    app = FakeApp()
    select = BacnetClientPointSelect(_hass(point, app), "entry1", "client_5", 5, "mo_1")
    assert select.entity_id == "select.bacnet_doi_5_mo_1"

    select._apply_point_state(point)
    assert select.options == _STATES
    assert select.current_option == "Stufe 1"
    assert select._state_attributes(point)["priority_array"][7] == 2

    await select.async_select_option("Stufe 2")
    assert app.writes == [("multi-state-output,1", "presentValue", 3, 8)]


async def test_multi_state_output_can_be_released(monkeypatch) -> None:
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    point = _point("mo", "multi-state-output", has_priority_array=True, priority_array=[None] * 16)
    app = FakeApp()
    select = BacnetClientPointSelect(_hass(point, app), "entry1", "client_5", 5, "mo_1")
    monkeypatch.setattr(select, "_schedule_priority_array_refresh", lambda cls: None)

    await select.async_release(8)

    objid, prop, value, priority = app.writes[0]
    assert (objid, prop, priority) == ("multi-state-output,1", "presentValue", 8)
    assert isinstance(value, Null)


@pytest.mark.parametrize("slug", ["mi", "mo"])
def test_present_value_service_takes_state_texts(slug: str) -> None:
    point = {"type_slug": slug, "state_text": list(_STATES)}
    assert _coerce_present_value(point, "stufe 2") == 3
    assert _coerce_present_value(point, "1") == 1
    point["state_text"] = ["Aus", "", "Auto", "Aus"]
    assert _coerce_present_value(point, "Aus (4)") == 4
    assert _coerce_present_value(point, "aus") == 1
    assert _coerce_present_value(point, "2") == 2
    # Case only decides where it separates two states.
    point["state_text"] = ["Run", "RUN", "Stop"]
    assert _coerce_present_value(point, "RUN") == 2
    assert _coerce_present_value(point, "stop") == 3
    with pytest.raises(ServiceValidationError):
        _coerce_present_value(point, "run")


def test_generated_options_never_repeat() -> None:
    point = _point("mi", "multi-state-input", state_text=["Run (3)", "Run", "Run", "Run (2)"])
    options = _multi_state_options(point)
    assert options == ["Run (3)", "Run", "Run (3) (3)", "Run (2)"]
    assert len(set(options)) == len(options)
