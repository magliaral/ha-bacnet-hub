"""BACnet engineering units as Home Assistant units and device classes."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass


def ha_unit(value: Any) -> str | None:
    raw_text = str(value or "").strip()
    if not raw_text:
        return None

    norm = re.sub(r"[^a-z0-9]+", "", raw_text.lower())
    mapping = {
        "degreescelsius": "\u00b0C",
        "degreecelsius": "\u00b0C",
        "degreesfahrenheit": "\u00b0F",
        "degreefahrenheit": "\u00b0F",
        "percent": "%",
        "partspermillion": "ppm",
        "pascals": "Pa",
        "kilopascals": "kPa",
        "watts": "W",
        "kilowatts": "kW",
        "wattshour": "Wh",
        "watthours": "Wh",
        "kilowatthours": "kWh",
        "volts": "V",
        "amperes": "A",
        "hertz": "Hz",
    }
    if norm in mapping:
        return mapping[norm]
    if norm in {"c", "degc"}:
        return "\u00b0C"
    if norm in {"f", "degf"}:
        return "\u00b0F"
    return raw_text


def sensor_device_class(unit: str | None) -> SensorDeviceClass | None:
    normalized = ha_unit(unit)
    u = str(normalized or "").strip().lower()
    if u in {"\u00b0c", "\u00b0f"}:
        return SensorDeviceClass.TEMPERATURE
    if u in {"w", "kw"}:
        return SensorDeviceClass.POWER
    if u in {"wh", "kwh"}:
        return SensorDeviceClass.ENERGY
    if u == "v":
        return SensorDeviceClass.VOLTAGE
    if u == "a":
        return SensorDeviceClass.CURRENT
    if u == "hz":
        return SensorDeviceClass.FREQUENCY
    return None
