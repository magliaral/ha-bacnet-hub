"""BACnet engineering units as Home Assistant units, device and state classes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from bacpypes3.basetypes import EngineeringUnits
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)

import custom_components.bacnet_hub.units as units_module
from custom_components.bacnet_hub.client_point_entities import (
    BacnetClientPointNumber,
    BacnetClientPointSensor,
)
from custom_components.bacnet_hub.const import DOMAIN
from custom_components.bacnet_hub.units import (
    PointUnit,
    number_device_class,
    point_unit,
    sensor_state_class,
)


def test_every_table_entry_is_a_bacnet_unit_and_valid_in_home_assistant() -> None:
    assert len(units_module._UNITS) >= 50
    for name, (unit, device_class) in units_module._UNITS.items():
        assert str(EngineeringUnits(name)) == name
        if device_class is not None:
            assert unit in DEVICE_CLASS_UNITS[device_class], name
            assert point_unit(name).device_class is device_class, name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (EngineeringUnits("kilowattHours"), PointUnit("kWh", SensorDeviceClass.ENERGY)),
        ("kilowatt-hours", PointUnit("kWh", SensorDeviceClass.ENERGY)),
        ("kilowattHours", PointUnit("kWh", SensorDeviceClass.ENERGY)),
        ("kWh", PointUnit("kWh", SensorDeviceClass.ENERGY)),
        (EngineeringUnits("degreesCelsius"), PointUnit("°C", SensorDeviceClass.TEMPERATURE)),
        ("°C", PointUnit("°C", SensorDeviceClass.TEMPERATURE)),
        ("degc", PointUnit("°C", SensorDeviceClass.TEMPERATURE)),
        ("F", PointUnit("°F", SensorDeviceClass.TEMPERATURE)),
        ("percent", PointUnit("%", None)),
        ("%", PointUnit("%", None)),
        ("percent-relative-humidity", PointUnit("%", SensorDeviceClass.HUMIDITY)),
        ("cubic-meters-per-hour", PointUnit("m³/h", SensorDeviceClass.VOLUME_FLOW_RATE)),
        ("micrograms-per-cubic-meter", PointUnit("μg/m³", None)),
        ("power-factor", PointUnit(None, SensorDeviceClass.POWER_FACTOR)),
        ("no-units", PointUnit(None, None)),
        ("square-meters", PointUnit("square-meters", None)),
        ("", PointUnit(None, None)),
        (None, PointUnit(None, None)),
    ],
)
def test_point_unit(raw, expected: PointUnit) -> None:
    assert point_unit(raw) == expected


def test_a_device_class_home_assistant_does_not_allow_is_dropped(monkeypatch) -> None:
    allowed = dict(DEVICE_CLASS_UNITS)
    allowed[SensorDeviceClass.TEMPERATURE] = {"K"}
    monkeypatch.setattr(units_module, "DEVICE_CLASS_UNITS", allowed)
    assert point_unit("degrees-celsius") == PointUnit("°C", None)
    assert point_unit("kelvin") == PointUnit("K", SensorDeviceClass.TEMPERATURE)


@pytest.mark.parametrize(
    ("device_class", "expected"),
    [
        (SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
        (SensorDeviceClass.REACTIVE_ENERGY, SensorStateClass.TOTAL_INCREASING),
        (SensorDeviceClass.VOLUME, SensorStateClass.TOTAL_INCREASING),
        (SensorDeviceClass.WEIGHT, SensorStateClass.MEASUREMENT),
        (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
        (SensorDeviceClass.VOLUME_FLOW_RATE, SensorStateClass.MEASUREMENT),
        (SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT),
        (None, SensorStateClass.MEASUREMENT),
    ],
)
def test_sensor_state_class(device_class, expected) -> None:
    assert sensor_state_class(device_class) is expected


def test_every_table_device_class_gets_an_allowed_state_class() -> None:
    for name, (_, device_class) in units_module._UNITS.items():
        state_class = sensor_state_class(device_class)
        assert state_class is not None, name
        if device_class is not None:
            assert state_class in DEVICE_CLASS_STATE_CLASSES.get(device_class, {state_class}), name


def test_number_device_class() -> None:
    assert number_device_class(point_unit("degrees-celsius")) is NumberDeviceClass.TEMPERATURE
    assert number_device_class(point_unit("kilowatt-hours")) is NumberDeviceClass.ENERGY
    assert number_device_class(point_unit("percent")) is None
    assert number_device_class(point_unit("square-meters")) is None


def _hass(points: dict) -> SimpleNamespace:
    return SimpleNamespace(data={DOMAIN: {"client_point_cache": {"entry1": {"client_5": points}}}})


def _analog(slug: str, instance: int, unit: str, value: float = 1.5) -> dict:
    types = {"ai": "analog-input", "av": "analog-value"}
    return {
        "point_key": f"{slug}_{instance}",
        "type_slug": slug,
        "object_type": types[slug],
        "object_instance": instance,
        "present_value": value,
        "unit": unit,
    }


@pytest.mark.parametrize(
    ("unit", "expected"),
    [
        ("kilowatt-hours", ("kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING)),
        ("cubic-meters", ("m³", SensorDeviceClass.VOLUME, SensorStateClass.TOTAL_INCREASING)),
        ("degrees-celsius", ("°C", SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT)),
        ("percent-relative-humidity", ("%", SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT)),
        ("square-meters", ("square-meters", None, SensorStateClass.MEASUREMENT)),
        ("no-units", (None, None, SensorStateClass.MEASUREMENT)),
    ],
)
def test_sensor_entity_takes_unit_device_and_state_class(unit: str, expected) -> None:
    hass = _hass({"ai_1": _analog("ai", 1, unit)})
    sensor = BacnetClientPointSensor(hass, "entry1", "client_5", 5, "ai_1")
    sensor._apply_point_state(sensor._get_point())
    assert (
        sensor.native_unit_of_measurement,
        sensor.device_class,
        sensor.state_class,
    ) == expected


def test_sensor_entity_without_a_number_has_no_state_class() -> None:
    point = {**_analog("ai", 1, "kilowatt-hours"), "present_value": None}
    sensor = BacnetClientPointSensor(_hass({"ai_1": point}), "entry1", "client_5", 5, "ai_1")
    sensor._apply_point_state(sensor._get_point())
    assert sensor.state_class is None
    assert sensor.device_class is SensorDeviceClass.ENERGY


def test_number_entity_gets_a_number_device_class() -> None:
    hass = _hass({"av_3": _analog("av", 3, "degrees-celsius", 21.0)})
    number = BacnetClientPointNumber(hass, "entry1", "client_5", 5, "av_3")
    number._apply_point_state(number._get_point())
    assert number.native_unit_of_measurement == "°C"
    assert number.device_class is NumberDeviceClass.TEMPERATURE
