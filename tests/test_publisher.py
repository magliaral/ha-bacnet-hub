"""Units of the objects the hub publishes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.bacnet_hub.publisher import BacnetPublisher, _determine_cov_increment
from custom_components.bacnet_hub.units import _HA_UNITS, bacnet_units


@pytest.mark.parametrize(
    ("unit", "engineering_unit"),
    [
        ("°C", "degrees-celsius"),
        ("%", "percent"),
        ("K", "kelvin"),
        ("m³/h", "cubic-meters-per-hour"),
        ("m³", "cubic-meters"),
        ("L", "liters"),
        ("μg/m³", "micrograms-per-cubic-meter"),
        ("mV", "millivolts"),
        ("MV", "megavolts"),
        ("mW", "milliwatts"),
        ("MW", "megawatts"),
        ("MWh", "megawatt-hours"),
        # BACnet names and the spellings older versions accepted
        ("cubicMetersPerHour", "cubic-meters-per-hour"),
        ("degrees-celsius", "degrees-celsius"),
        ("m3/h", "cubic-meters-per-hour"),
        ("KWH", "kilowatt-hours"),
        ("° C", "degrees-celsius"),
    ],
)
def test_home_assistant_units_resolve_to_bacnet_engineering_units(
    unit: str, engineering_unit: str
) -> None:
    assert str(bacnet_units(unit)) == engineering_unit


@pytest.mark.parametrize("unit", [None, "", "62", "furlongs"])
def test_unknown_units_publish_without_units(unit) -> None:
    assert bacnet_units(unit) is None


def test_every_home_assistant_unit_has_a_bacnet_unit() -> None:
    for unit, name in _HA_UNITS.items():
        assert str(bacnet_units(unit)) == name


@pytest.mark.parametrize(
    ("unit", "increment"),
    [("°C", 0.2), ("%", 2.0), ("W", 5.0), ("kWh", 0.1), ("MV", 0.5), ("m³/h", 0.5), (None, 0.5)],
)
def test_cov_increment_follows_the_bacnet_unit(unit, increment: float) -> None:
    assert _determine_cov_increment(bacnet_units(unit)) == increment


def _publisher_with_one_object(state: object | None) -> tuple[BacnetPublisher, SimpleNamespace]:
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: state))
    publisher = BacnetPublisher(hass, app=None, mappings=[])
    obj = SimpleNamespace(description="Kitchen lamp")
    publisher.by_source["light.kitchen|__state__"] = obj
    publisher.map_by_source["light.kitchen|__state__"] = {
        "entity_id": "light.kitchen",
        "friendly_name": "Kitchen lamp",
    }
    return publisher, obj


async def test_description_keeps_the_name_while_the_entity_has_no_state() -> None:
    publisher, obj = _publisher_with_one_object(None)

    await publisher.update_descriptions()

    assert obj.description == "Kitchen lamp"


async def test_description_follows_a_renamed_entity() -> None:
    publisher, obj = _publisher_with_one_object(SimpleNamespace(name="Dining lamp", attributes={}))

    await publisher.update_descriptions()

    assert obj.description == "Dining lamp"
