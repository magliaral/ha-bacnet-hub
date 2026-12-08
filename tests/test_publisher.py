"""Units of the objects the hub publishes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.bacnet_hub.publisher import BacnetPublisher, _resolve_units


@pytest.mark.parametrize(
    ("unit", "engineering_unit"),
    [
        ("°C", 62),  # degrees-celsius
        ("%", 98),  # percent
        ("K", 63),  # kelvin
    ],
)
def test_home_assistant_units_resolve_to_bacnet_engineering_units(
    unit: str, engineering_unit: int
) -> None:
    assert _resolve_units(unit) == engineering_unit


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
