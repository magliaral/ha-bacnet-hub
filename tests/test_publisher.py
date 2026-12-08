"""Units of the objects the hub publishes."""

from __future__ import annotations

import pytest

from custom_components.bacnet_hub.publisher import _resolve_units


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
