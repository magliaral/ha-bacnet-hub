"""Per-point settings that deviate from what the import derives.

The options flow stores them in the entry options under
``CONF_POINT_OVERRIDES``, keyed ``"<device instance>:<point key>"`` (for
example ``"1031011:bo_0"``). Only deviations are stored: a point without an
entry keeps its defaults, and the entries of points that are not edited stay
as they are. The import copies a point's settings into its cache entry
(``POINT_OVERRIDES_KEY``), where the platform resolution, the update mode
and the entities read them.

Settings:

* ``platform``: the read-only platform instead of the writable default
  (sensor for number and select, binary_sensor for switch).
* ``cov``: False reads the point every poll interval instead of
  subscribing it.
* ``state_class``: a fixed state class of a numeric sensor, or ``none``.
* ``write_target``: ``relinquish_default`` writes the entity's value to the
  relinquishDefault property of a commandable object instead of to its
  presentValue at the configured priority.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

from .const import CONF_POINT_OVERRIDES, POINT_OVERRIDES_KEY

PLATFORM = "platform"
COV = "cov"
STATE_CLASS = "state_class"
WRITE_TARGET = "write_target"

STATE_CLASS_AUTO = "auto"
STATE_CLASS_NONE = "none"
# Selectable state classes (values of SensorStateClass).
STATE_CLASSES: tuple[str, ...] = ("measurement", "total", "total_increasing")

WRITE_TARGET_PRESENT_VALUE = "present_value"
WRITE_TARGET_RELINQUISH_DEFAULT = "relinquish_default"

# Writable platform of a point type -> its read-only counterpart.
READ_ONLY_PLATFORMS: dict[str, str] = {
    "number": "sensor",
    "switch": "binary_sensor",
    "select": "sensor",
}
_PLATFORMS = frozenset(READ_ONLY_PLATFORMS) | frozenset(READ_ONLY_PLATFORMS.values())


def override_key(client_instance: int, point_key: str) -> str:
    return f"{int(client_instance)}:{point_key}"


def clean_overrides(raw: Any) -> dict[str, Any]:
    """The known settings with valid values; default values are dropped."""
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    if raw.get(PLATFORM) in _PLATFORMS:
        cleaned[PLATFORM] = raw[PLATFORM]
    if raw.get(COV) is False:
        cleaned[COV] = False
    state_class = raw.get(STATE_CLASS)
    if state_class == STATE_CLASS_NONE or state_class in STATE_CLASSES:
        cleaned[STATE_CLASS] = state_class
    if raw.get(WRITE_TARGET) == WRITE_TARGET_RELINQUISH_DEFAULT:
        cleaned[WRITE_TARGET] = WRITE_TARGET_RELINQUISH_DEFAULT
    return cleaned


def entry_overrides(options: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The entry's point settings by key; empty ones are left out."""
    raw = (options or {}).get(CONF_POINT_OVERRIDES)
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        cleaned = clean_overrides(value)
        if cleaned:
            result[str(key)] = cleaned
    return result


def apply_overrides(
    points: Mapping[str, MutableMapping[str, Any]],
    client_instance: int,
    overrides: Mapping[str, Mapping[str, Any]],
) -> None:
    """Put each point's settings into its cache payload, in place."""
    for point_key, point in points.items():
        settings = overrides.get(override_key(client_instance, str(point_key)))
        if settings:
            point[POINT_OVERRIDES_KEY] = dict(settings)
        else:
            point.pop(POINT_OVERRIDES_KEY, None)


def point_overrides(point: Mapping[str, Any]) -> Mapping[str, Any]:
    """The settings the import put into a cached point."""
    raw = point.get(POINT_OVERRIDES_KEY)
    return raw if isinstance(raw, Mapping) else {}


def point_cov_enabled(point: Mapping[str, Any]) -> bool:
    return point_overrides(point).get(COV) is not False
