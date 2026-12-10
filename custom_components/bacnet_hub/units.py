"""BACnet engineering units as Home Assistant units and device classes, and back."""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from bacpypes3.basetypes import EngineeringUnits
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.number.const import DEVICE_CLASS_UNITS as NUMBER_DEVICE_CLASS_UNITS
from homeassistant.components.sensor import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import (
    DEGREE,
    LIGHT_LUX,
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    UnitOfApparentPower,
    UnitOfConductivity,
    UnitOfDataRate,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfIrradiance,
    UnitOfLength,
    UnitOfMass,
    UnitOfPower,
    UnitOfPressure,
    UnitOfReactiveEnergy,
    UnitOfReactivePower,
    UnitOfSoundPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)

from .point_overrides import STATE_CLASS_NONE

_D = SensorDeviceClass

# Concentrations as text: Home Assistant deprecated its CONCENTRATION_*
# constants (removed in 2027.8) for UnitOfRatio/UnitOfDensity, which 2026.3
# does not have yet.
_PPM = "ppm"
_PPB = "ppb"
_UG_PER_M3 = "μg/m³"
_MG_PER_M3 = "mg/m³"

# BACnet engineering unit, as bacpypes3 prints it, -> Home Assistant unit and
# sensor device class. Units missing here keep their BACnet text and get no
# device class.
_UNITS: dict[str, tuple[str | None, SensorDeviceClass | None]] = {
    "no-units": (None, None),
    # Temperature
    "degrees-celsius": (UnitOfTemperature.CELSIUS, _D.TEMPERATURE),
    "degrees-fahrenheit": (UnitOfTemperature.FAHRENHEIT, _D.TEMPERATURE),
    "kelvin": (UnitOfTemperature.KELVIN, _D.TEMPERATURE),
    "delta-degrees-celsius": (UnitOfTemperature.CELSIUS, _D.TEMPERATURE_DELTA),
    "delta-degrees-fahrenheit": (UnitOfTemperature.FAHRENHEIT, _D.TEMPERATURE_DELTA),
    "delta-kelvin": (UnitOfTemperature.KELVIN, _D.TEMPERATURE_DELTA),
    # Ratios
    "percent": (PERCENTAGE, None),
    "percent-relative-humidity": (PERCENTAGE, _D.HUMIDITY),
    "power-factor": (None, _D.POWER_FACTOR),
    "ph": (None, _D.PH),
    "parts-per-million": (_PPM, None),
    "parts-per-billion": (_PPB, None),
    "micrograms-per-cubic-meter": (_UG_PER_M3, None),
    "milligrams-per-cubic-meter": (_MG_PER_M3, None),
    # Electrical
    "millivolts": (UnitOfElectricPotential.MILLIVOLT, _D.VOLTAGE),
    "volts": (UnitOfElectricPotential.VOLT, _D.VOLTAGE),
    "kilovolts": (UnitOfElectricPotential.KILOVOLT, _D.VOLTAGE),
    "megavolts": (UnitOfElectricPotential.MEGAVOLT, _D.VOLTAGE),
    "milliamperes": (UnitOfElectricCurrent.MILLIAMPERE, _D.CURRENT),
    "amperes": (UnitOfElectricCurrent.AMPERE, _D.CURRENT),
    "milliwatts": (UnitOfPower.MILLIWATT, _D.POWER),
    "watts": (UnitOfPower.WATT, _D.POWER),
    "kilowatts": (UnitOfPower.KILO_WATT, _D.POWER),
    "megawatts": (UnitOfPower.MEGA_WATT, _D.POWER),
    "gigawatts": (UnitOfPower.GIGA_WATT, _D.POWER),
    "btus-per-hour": (UnitOfPower.BTU_PER_HOUR, None),
    "volt-amperes": (UnitOfApparentPower.VOLT_AMPERE, _D.APPARENT_POWER),
    "kilovolt-amperes": (UnitOfApparentPower.KILO_VOLT_AMPERE, _D.APPARENT_POWER),
    "volt-amperes-reactive": (UnitOfReactivePower.VOLT_AMPERE_REACTIVE, _D.REACTIVE_POWER),
    "kilovolt-amperes-reactive": (UnitOfReactivePower.KILO_VOLT_AMPERE_REACTIVE, _D.REACTIVE_POWER),
    "hertz": (UnitOfFrequency.HERTZ, _D.FREQUENCY),
    "kilohertz": (UnitOfFrequency.KILOHERTZ, _D.FREQUENCY),
    "megahertz": (UnitOfFrequency.MEGAHERTZ, _D.FREQUENCY),
    # Energy
    "watt-hours": (UnitOfEnergy.WATT_HOUR, _D.ENERGY),
    "kilowatt-hours": (UnitOfEnergy.KILO_WATT_HOUR, _D.ENERGY),
    "megawatt-hours": (UnitOfEnergy.MEGA_WATT_HOUR, _D.ENERGY),
    "joules": (UnitOfEnergy.JOULE, _D.ENERGY),
    "kilojoules": (UnitOfEnergy.KILO_JOULE, _D.ENERGY),
    "megajoules": (UnitOfEnergy.MEGA_JOULE, _D.ENERGY),
    "watt-hours-reactive": (UnitOfReactiveEnergy.VOLT_AMPERE_REACTIVE_HOUR, _D.REACTIVE_ENERGY),
    "volt-ampere-hours-reactive": (UnitOfReactiveEnergy.VOLT_AMPERE_REACTIVE_HOUR, _D.REACTIVE_ENERGY),
    "kilowatt-hours-reactive": (UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR, _D.REACTIVE_ENERGY),
    "kilovolt-ampere-hours-reactive": (
        UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
        _D.REACTIVE_ENERGY,
    ),
    # Pressure
    "pascals": (UnitOfPressure.PA, _D.PRESSURE),
    "hectopascals": (UnitOfPressure.HPA, _D.PRESSURE),
    "kilopascals": (UnitOfPressure.KPA, _D.PRESSURE),
    "millibars": (UnitOfPressure.MBAR, _D.PRESSURE),
    "bars": (UnitOfPressure.BAR, _D.PRESSURE),
    "pounds-force-per-square-inch": (UnitOfPressure.PSI, _D.PRESSURE),
    "inches-of-mercury": (UnitOfPressure.INHG, _D.PRESSURE),
    "millimeters-of-mercury": (UnitOfPressure.MMHG, _D.PRESSURE),
    "inches-of-water": (UnitOfPressure.INH2O, _D.PRESSURE),
    # Volume flow
    "cubic-meters-per-hour": (UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR, _D.VOLUME_FLOW_RATE),
    "cubic-meters-per-minute": (UnitOfVolumeFlowRate.CUBIC_METERS_PER_MINUTE, _D.VOLUME_FLOW_RATE),
    "cubic-meters-per-second": (UnitOfVolumeFlowRate.CUBIC_METERS_PER_SECOND, _D.VOLUME_FLOW_RATE),
    "liters-per-hour": (UnitOfVolumeFlowRate.LITERS_PER_HOUR, _D.VOLUME_FLOW_RATE),
    "liters-per-minute": (UnitOfVolumeFlowRate.LITERS_PER_MINUTE, _D.VOLUME_FLOW_RATE),
    "liters-per-second": (UnitOfVolumeFlowRate.LITERS_PER_SECOND, _D.VOLUME_FLOW_RATE),
    "milliliters-per-second": (UnitOfVolumeFlowRate.MILLILITERS_PER_SECOND, _D.VOLUME_FLOW_RATE),
    "cubic-feet-per-minute": (UnitOfVolumeFlowRate.CUBIC_FEET_PER_MINUTE, _D.VOLUME_FLOW_RATE),
    "us-gallons-per-minute": (UnitOfVolumeFlowRate.GALLONS_PER_MINUTE, _D.VOLUME_FLOW_RATE),
    "us-gallons-per-hour": (UnitOfVolumeFlowRate.GALLONS_PER_HOUR, _D.VOLUME_FLOW_RATE),
    "us-gallons-per-day": (UnitOfVolumeFlowRate.GALLONS_PER_DAY, _D.VOLUME_FLOW_RATE),
    # Volume and mass
    "cubic-meters": (UnitOfVolume.CUBIC_METERS, _D.VOLUME),
    "liters": (UnitOfVolume.LITERS, _D.VOLUME),
    "milliliters": (UnitOfVolume.MILLILITERS, _D.VOLUME),
    "cubic-feet": (UnitOfVolume.CUBIC_FEET, _D.VOLUME),
    "us-gallons": (UnitOfVolume.GALLONS, _D.VOLUME),
    "milligrams": (UnitOfMass.MILLIGRAMS, _D.WEIGHT),
    "grams": (UnitOfMass.GRAMS, _D.WEIGHT),
    "kilograms": (UnitOfMass.KILOGRAMS, _D.WEIGHT),
    "pounds-mass": (UnitOfMass.POUNDS, _D.WEIGHT),
    # Speed and distance
    "millimeters-per-second": (UnitOfSpeed.MILLIMETERS_PER_SECOND, _D.SPEED),
    "meters-per-minute": (UnitOfSpeed.METERS_PER_MINUTE, _D.SPEED),
    "meters-per-second": (UnitOfSpeed.METERS_PER_SECOND, _D.SPEED),
    "kilometers-per-hour": (UnitOfSpeed.KILOMETERS_PER_HOUR, _D.SPEED),
    "feet-per-second": (UnitOfSpeed.FEET_PER_SECOND, _D.SPEED),
    "miles-per-hour": (UnitOfSpeed.MILES_PER_HOUR, _D.SPEED),
    "millimeters": (UnitOfLength.MILLIMETERS, _D.DISTANCE),
    "centimeters": (UnitOfLength.CENTIMETERS, _D.DISTANCE),
    "meters": (UnitOfLength.METERS, _D.DISTANCE),
    "kilometers": (UnitOfLength.KILOMETERS, _D.DISTANCE),
    "inches": (UnitOfLength.INCHES, _D.DISTANCE),
    "feet": (UnitOfLength.FEET, _D.DISTANCE),
    "yards": (UnitOfLength.YARDS, _D.DISTANCE),
    "miles": (UnitOfLength.MILES, _D.DISTANCE),
    "nautical-miles": (UnitOfLength.NAUTICAL_MILES, _D.DISTANCE),
    # Time
    "microseconds": (UnitOfTime.MICROSECONDS, _D.DURATION),
    "milliseconds": (UnitOfTime.MILLISECONDS, _D.DURATION),
    "seconds": (UnitOfTime.SECONDS, _D.DURATION),
    "minutes": (UnitOfTime.MINUTES, _D.DURATION),
    "hours": (UnitOfTime.HOURS, _D.DURATION),
    "days": (UnitOfTime.DAYS, _D.DURATION),
    # Light, sound, conductivity, data rate
    "luxes": (LIGHT_LUX, _D.ILLUMINANCE),
    "watts-per-square-meter": (UnitOfIrradiance.WATTS_PER_SQUARE_METER, _D.IRRADIANCE),
    "decibels": (UnitOfSoundPressure.DECIBEL, _D.SOUND_PRESSURE),
    "decibels-a": (UnitOfSoundPressure.WEIGHTED_DECIBEL_A, _D.SOUND_PRESSURE),
    "microsiemens-per-centimeter": (UnitOfConductivity.MICROSIEMENS_PER_CM, _D.CONDUCTIVITY),
    "millisiemens-per-centimeter": (UnitOfConductivity.MILLISIEMENS_PER_CM, _D.CONDUCTIVITY),
    "bits-per-second": (UnitOfDataRate.BITS_PER_SECOND, _D.DATA_RATE),
    "kilobits-per-second": (UnitOfDataRate.KILOBITS_PER_SECOND, _D.DATA_RATE),
    "megabits-per-second": (UnitOfDataRate.MEGABITS_PER_SECOND, _D.DATA_RATE),
    "gigabits-per-second": (UnitOfDataRate.GIGABITS_PER_SECOND, _D.DATA_RATE),
    "bytes-per-second": (UnitOfDataRate.BYTES_PER_SECOND, _D.DATA_RATE),
    "kilobytes-per-second": (UnitOfDataRate.KILOBYTES_PER_SECOND, _D.DATA_RATE),
    "megabytes-per-second": (UnitOfDataRate.MEGABYTES_PER_SECOND, _D.DATA_RATE),
    "gigabytes-per-second": (UnitOfDataRate.GIGABYTES_PER_SECOND, _D.DATA_RATE),
    # No device class
    "degrees-angular": (DEGREE, None),
    "revolutions-per-minute": (REVOLUTIONS_PER_MINUTE, None),
    "ohms": ("Ω", None),
}

# Quantities that add up over time (meter readings); everything else a sensor
# shows is an instantaneous value. Mass is not among them: scales and silo
# levels go down in normal operation, which Home Assistant would take for
# meter resets.
_CUMULATIVE = {_D.ENERGY, _D.REACTIVE_ENERGY, _D.VOLUME}


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


# Lookup by letters and digits only, so "kilowatt-hours", "kilowattHours" and
# "Kilowatt Hours" all match; plus short forms older versions understood.
_BY_KEY: dict[str, str] = {_key(name): name for name in _UNITS}
_BY_KEY.update(
    {
        "c": "degrees-celsius",
        "degc": "degrees-celsius",
        "degreecelsius": "degrees-celsius",
        "f": "degrees-fahrenheit",
        "degf": "degrees-fahrenheit",
        "degreefahrenheit": "degrees-fahrenheit",
        "wattshour": "watt-hours",
    }
)
# A Home Assistant unit text maps to its first entry, e.g. "%" to percent.
_BY_HA_UNIT: dict[str, str] = {}
for _name, (_unit, _) in _UNITS.items():
    if _unit is not None:
        _BY_HA_UNIT.setdefault(str(_unit), _name)


class PointUnit(NamedTuple):
    """Home Assistant view of a BACnet engineering unit."""

    unit: str | None
    device_class: SensorDeviceClass | None


def point_unit(value: Any) -> PointUnit:
    """Unit and sensor device class for a BACnet units value.

    Accepts the bacpypes3 EngineeringUnits, its text (kebab or camel case) or
    a Home Assistant unit. A device class Home Assistant does not allow with
    the unit is dropped; an unknown unit keeps its text.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return PointUnit(None, None)
    name = _BY_KEY.get(_key(text)) or _BY_HA_UNIT.get(text)
    if name is None:
        return PointUnit(text, None)
    unit, device_class = _UNITS[name]
    if device_class is not None and unit not in DEVICE_CLASS_UNITS.get(device_class, ()):
        device_class = None
    return PointUnit(str(unit) if unit is not None else None, device_class)


def number_device_class(point_unit: PointUnit) -> NumberDeviceClass | None:
    """The number device class matching a point's sensor device class."""
    if point_unit.device_class is None:
        return None
    try:
        device_class = NumberDeviceClass(point_unit.device_class.value)
    except ValueError:
        return None
    if point_unit.unit not in NUMBER_DEVICE_CLASS_UNITS.get(device_class, ()):
        return None
    return device_class


def allowed_state_classes(device_class: SensorDeviceClass | None) -> list[SensorStateClass]:
    """State classes Home Assistant accepts with the device class."""
    allowed = DEVICE_CLASS_STATE_CLASSES.get(device_class) if device_class is not None else None
    return [
        state_class
        for state_class in (
            SensorStateClass.MEASUREMENT,
            SensorStateClass.TOTAL,
            SensorStateClass.TOTAL_INCREASING,
        )
        if allowed is None or state_class in allowed
    ]


def sensor_state_class(
    device_class: SensorDeviceClass | None, chosen: str | None = None
) -> SensorStateClass | None:
    """State class of a numeric, read-only point.

    ``chosen`` comes from the point settings: "none", or a state class that
    applies while Home Assistant allows it with the device class. Without
    one, meter readings (energy, volume) count up and everything else is a
    measurement; None if Home Assistant does not allow that state class with
    the device class.
    """
    if chosen == STATE_CLASS_NONE:
        return None
    allowed = allowed_state_classes(device_class)
    if chosen in allowed:
        return SensorStateClass(chosen)
    state_class = (
        SensorStateClass.TOTAL_INCREASING
        if device_class in _CUMULATIVE
        else SensorStateClass.MEASUREMENT
    )
    return state_class if state_class in allowed else None


# Home Assistant unit -> BACnet engineering unit of a published object. Kept
# apart from _UNITS: one Home Assistant unit has one preferred BACnet unit
# ("%" is percent, not percent-relative-humidity).
_HA_UNITS: dict[str, str] = {
    UnitOfTemperature.CELSIUS: "degrees-celsius",
    UnitOfTemperature.FAHRENHEIT: "degrees-fahrenheit",
    UnitOfTemperature.KELVIN: "kelvin",
    PERCENTAGE: "percent",
    _PPM: "parts-per-million",
    _PPB: "parts-per-billion",
    _UG_PER_M3: "micrograms-per-cubic-meter",
    _MG_PER_M3: "milligrams-per-cubic-meter",
    UnitOfElectricPotential.MILLIVOLT: "millivolts",
    UnitOfElectricPotential.VOLT: "volts",
    UnitOfElectricPotential.KILOVOLT: "kilovolts",
    UnitOfElectricPotential.MEGAVOLT: "megavolts",
    UnitOfElectricCurrent.MILLIAMPERE: "milliamperes",
    UnitOfElectricCurrent.AMPERE: "amperes",
    UnitOfPower.MILLIWATT: "milliwatts",
    UnitOfPower.WATT: "watts",
    UnitOfPower.KILO_WATT: "kilowatts",
    UnitOfPower.MEGA_WATT: "megawatts",
    UnitOfPower.GIGA_WATT: "gigawatts",
    UnitOfPower.BTU_PER_HOUR: "btus-per-hour",
    UnitOfApparentPower.VOLT_AMPERE: "volt-amperes",
    UnitOfApparentPower.KILO_VOLT_AMPERE: "kilovolt-amperes",
    UnitOfReactivePower.VOLT_AMPERE_REACTIVE: "volt-amperes-reactive",
    UnitOfReactivePower.KILO_VOLT_AMPERE_REACTIVE: "kilovolt-amperes-reactive",
    UnitOfFrequency.HERTZ: "hertz",
    UnitOfFrequency.KILOHERTZ: "kilohertz",
    UnitOfFrequency.MEGAHERTZ: "megahertz",
    UnitOfEnergy.WATT_HOUR: "watt-hours",
    UnitOfEnergy.KILO_WATT_HOUR: "kilowatt-hours",
    UnitOfEnergy.MEGA_WATT_HOUR: "megawatt-hours",
    UnitOfEnergy.JOULE: "joules",
    UnitOfEnergy.KILO_JOULE: "kilojoules",
    UnitOfEnergy.MEGA_JOULE: "megajoules",
    UnitOfReactiveEnergy.VOLT_AMPERE_REACTIVE_HOUR: "volt-ampere-hours-reactive",
    UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR: "kilovolt-ampere-hours-reactive",
    UnitOfPressure.PA: "pascals",
    UnitOfPressure.HPA: "hectopascals",
    UnitOfPressure.KPA: "kilopascals",
    UnitOfPressure.MBAR: "millibars",
    UnitOfPressure.BAR: "bars",
    UnitOfPressure.PSI: "pounds-force-per-square-inch",
    UnitOfPressure.INHG: "inches-of-mercury",
    UnitOfPressure.MMHG: "millimeters-of-mercury",
    UnitOfPressure.INH2O: "inches-of-water",
    UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR: "cubic-meters-per-hour",
    UnitOfVolumeFlowRate.CUBIC_METERS_PER_MINUTE: "cubic-meters-per-minute",
    UnitOfVolumeFlowRate.CUBIC_METERS_PER_SECOND: "cubic-meters-per-second",
    UnitOfVolumeFlowRate.LITERS_PER_HOUR: "liters-per-hour",
    UnitOfVolumeFlowRate.LITERS_PER_MINUTE: "liters-per-minute",
    UnitOfVolumeFlowRate.LITERS_PER_SECOND: "liters-per-second",
    UnitOfVolumeFlowRate.MILLILITERS_PER_SECOND: "milliliters-per-second",
    UnitOfVolumeFlowRate.CUBIC_FEET_PER_MINUTE: "cubic-feet-per-minute",
    UnitOfVolumeFlowRate.GALLONS_PER_MINUTE: "us-gallons-per-minute",
    UnitOfVolumeFlowRate.GALLONS_PER_HOUR: "us-gallons-per-hour",
    UnitOfVolumeFlowRate.GALLONS_PER_DAY: "us-gallons-per-day",
    UnitOfVolume.CUBIC_METERS: "cubic-meters",
    UnitOfVolume.LITERS: "liters",
    UnitOfVolume.MILLILITERS: "milliliters",
    UnitOfVolume.CUBIC_FEET: "cubic-feet",
    UnitOfVolume.GALLONS: "us-gallons",
    UnitOfMass.MILLIGRAMS: "milligrams",
    UnitOfMass.GRAMS: "grams",
    UnitOfMass.KILOGRAMS: "kilograms",
    UnitOfMass.POUNDS: "pounds-mass",
    UnitOfSpeed.MILLIMETERS_PER_SECOND: "millimeters-per-second",
    UnitOfSpeed.METERS_PER_MINUTE: "meters-per-minute",
    UnitOfSpeed.METERS_PER_SECOND: "meters-per-second",
    UnitOfSpeed.KILOMETERS_PER_HOUR: "kilometers-per-hour",
    UnitOfSpeed.FEET_PER_SECOND: "feet-per-second",
    UnitOfSpeed.MILES_PER_HOUR: "miles-per-hour",
    UnitOfLength.MILLIMETERS: "millimeters",
    UnitOfLength.CENTIMETERS: "centimeters",
    UnitOfLength.METERS: "meters",
    UnitOfLength.KILOMETERS: "kilometers",
    UnitOfLength.INCHES: "inches",
    UnitOfLength.FEET: "feet",
    UnitOfLength.YARDS: "yards",
    UnitOfLength.MILES: "miles",
    UnitOfLength.NAUTICAL_MILES: "nautical-miles",
    UnitOfTime.MICROSECONDS: "microseconds",
    UnitOfTime.MILLISECONDS: "milliseconds",
    UnitOfTime.SECONDS: "seconds",
    UnitOfTime.MINUTES: "minutes",
    UnitOfTime.HOURS: "hours",
    UnitOfTime.DAYS: "days",
    LIGHT_LUX: "luxes",
    UnitOfIrradiance.WATTS_PER_SQUARE_METER: "watts-per-square-meter",
    UnitOfSoundPressure.DECIBEL: "decibels",
    UnitOfSoundPressure.WEIGHTED_DECIBEL_A: "decibels-a",
    UnitOfConductivity.MICROSIEMENS_PER_CM: "microsiemens-per-centimeter",
    UnitOfConductivity.MILLISIEMENS_PER_CM: "millisiemens-per-centimeter",
    UnitOfDataRate.BITS_PER_SECOND: "bits-per-second",
    UnitOfDataRate.KILOBITS_PER_SECOND: "kilobits-per-second",
    UnitOfDataRate.MEGABITS_PER_SECOND: "megabits-per-second",
    UnitOfDataRate.GIGABITS_PER_SECOND: "gigabits-per-second",
    UnitOfDataRate.BYTES_PER_SECOND: "bytes-per-second",
    UnitOfDataRate.KILOBYTES_PER_SECOND: "kilobytes-per-second",
    UnitOfDataRate.MEGABYTES_PER_SECOND: "megabytes-per-second",
    UnitOfDataRate.GIGABYTES_PER_SECOND: "gigabytes-per-second",
    DEGREE: "degrees-angular",
    REVOLUTIONS_PER_MINUTE: "revolutions-per-minute",
    "\u03a9": "ohms",
}

# Lower-case spellings older versions accepted in a published entity's units.
_LEGACY_HA_UNITS: dict[str, str] = {
    "\u00b0c": "degrees-celsius",
    "\u00b0f": "degrees-fahrenheit",
    "k": "kelvin",
    "w": "watts",
    "kw": "kilowatts",
    "v": "volts",
    "mv": "millivolts",
    "kv": "kilovolts",
    "a": "amperes",
    "ma": "milliamperes",
    "hz": "hertz",
    "khz": "kilohertz",
    "mhz": "megahertz",
    "pa": "pascals",
    "kpa": "kilopascals",
    "mbar": "millibars",
    "bar": "bars",
    "ppm": "parts-per-million",
    "lx": "luxes",
    "m3/h": "cubic-meters-per-hour",
    "m3/s": "cubic-meters-per-second",
    "l/min": "liters-per-minute",
    "l/h": "liters-per-hour",
    "wh": "watt-hours",
    "kwh": "kilowatt-hours",
    "m": "meters",
    "cm": "centimeters",
    "mm": "millimeters",
    "m/s": "meters-per-second",
    "km/h": "kilometers-per-hour",
}


def bacnet_units(value: Any) -> EngineeringUnits | None:
    """The BACnet engineering unit for a published entity's unit.

    Takes a Home Assistant unit ("m³/h"), a BACnet unit name
    ("cubicMetersPerHour", "cubic-meters-per-hour") or a spelling older
    versions accepted ("m3/h"); None if nothing matches.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    name = _HA_UNITS.get(text)
    if name is None and not text.isdigit():
        try:
            return EngineeringUnits(text)
        except ValueError:
            pass
    if name is None:
        name = _LEGACY_HA_UNITS.get(re.sub(r"\s+", "", text.lower()))
    return EngineeringUnits(name) if name is not None else None
