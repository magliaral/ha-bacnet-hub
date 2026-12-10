"""Plain-value views of BACnet property values.

Turns bacpypes3 types (StatusFlags, DeviceStatus, PriorityValue, octet
strings) into the plain values the hub stores and shows. No Home Assistant
imports.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from bacpypes3.basetypes import DeviceStatus, StatusFlags
from bacpypes3.constructeddata import Any as AnyValue, Choice, Sequence
from bacpypes3.json.util import atomic_encode, taglist_to_json_list
from bacpypes3.primitivedata import Atomic, Null

# Bit positions of a StatusFlags bit string (ASHRAE 135 clause 21) and the
# kebab-case names bacpypes3 prints for them.
_STATUS_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (StatusFlags.inAlarm, "in-alarm"),
    (StatusFlags.fault, "fault"),
    (StatusFlags.overridden, "overridden"),
    (StatusFlags.outOfService, "out-of-service"),
)


def parse_status_flag_names(raw: Any) -> list[str] | None:
    """Active status flag names, e.g. ["fault", "out-of-service"].

    An empty list means "all clear", None means "not read". Accepts the
    native StatusFlags, a list of names (the stored form) or the semicolon
    text bacpypes3 prints.
    """
    if raw is None:
        return None
    if isinstance(raw, StatusFlags):
        return [name for bit, name in _STATUS_FLAG_BITS if bit < len(raw) and raw[bit]]
    if type(raw) in (list, tuple):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [name.strip() for name in str(raw).split(";") if name.strip()]


def parse_status_flags(raw: Any) -> dict[str, bool] | None:
    """The four status flags as booleans keyed in snake case."""
    names = parse_status_flag_names(raw)
    if names is None:
        return None
    return {name.replace("-", "_"): name in names for _, name in _STATUS_FLAG_BITS}


def parse_device_status(value: Any) -> tuple[int | None, str | None]:
    """A systemStatus as (code, snake_case label); (None, None) if unknown.

    Only the standard states (0..5) are known; vendor values have no label.
    """
    if value is None:
        return None, None
    candidates: list[Any] = [value]
    if isinstance(value, str):
        # "operational-read-only", "operationalReadOnly", "OPERATIONAL_READ_ONLY",
        # "DeviceStatus.operational" or "1"
        text = value.strip().rsplit(".", 1)[-1]
        if not text:
            return None, None
        candidates = (
            [int(text)] if text.isdigit() else [text, re.sub(r"[\s_]+", "-", text.lower())]
        )
    for candidate in candidates:
        try:
            status = DeviceStatus(candidate)
            break
        except (TypeError, ValueError):
            continue
    else:
        return None, None
    label = str(status)
    if not label or label[0].isdigit():
        return None, None
    return int(status), label.replace("-", "_")


# Scalar choices of a bacpypes3 PriorityValue, in the order they are probed.
_PRIORITY_VALUE_SCALAR_CHOICES: tuple[str, ...] = (
    "real",
    "double",
    "unsigned",
    "integer",
    "enumerated",
    "boolean",
    "characterString",
)


def parse_priority_slot(value: Any) -> Any:
    """A priorityArray slot (or relinquishDefault) as a plain scalar.

    Returns None for an empty slot. A PriorityValue is a Choice whose null
    choice yields an empty tuple, so presence is tested with ``is not None``
    instead of truthiness.
    """
    if value is None:
        return None
    if isinstance(value, (bool, int, float, str)):
        return value
    if getattr(value, "null", None) is not None:
        return None
    for choice in _PRIORITY_VALUE_SCALAR_CHOICES:
        raw = getattr(value, choice, None)
        if raw is None:
            continue
        try:
            if choice in {"real", "double"}:
                return float(raw)
            if choice in {"unsigned", "integer", "enumerated"}:
                return int(raw)
            if choice == "boolean":
                return bool(raw)
            return str(raw)
        except (TypeError, ValueError):
            return str(raw)
    return str(value)


def parse_priority_array(raw: Any) -> list[Any] | None:
    """A priorityArray as a list of exactly 16 slots (None = free)."""
    if raw is None:
        return None
    try:
        slots = [parse_priority_slot(item) for item in raw]
    except TypeError:
        return None
    slots = slots[:16]
    slots.extend([None] * (16 - len(slots)))
    return slots


def mac_hex(value: Any) -> str | None:
    """A MAC address as upper-case hex digits (at least six octets)."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex().upper()
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", str(value))
    if len(hex_only) >= 12 and len(hex_only) % 2 == 0:
        return hex_only.upper()
    return None


def mac_colon_text(value: Any) -> str | None:
    """A MAC address as colon-separated octets, e.g. "C0:A8:01:02:BA:C0"."""
    hex_text = mac_hex(value)
    if not hex_text:
        return None
    return ":".join(hex_text[idx:idx + 2] for idx in range(0, len(hex_text), 2))


def mac_from_ip_port(ip_address: Any, udp_port: Any) -> str | None:
    """The BACnet/IP MAC (four address octets and the port) as hex digits."""
    address = ipv4_text(ip_address)
    try:
        port = int(udp_port)
    except (TypeError, ValueError):
        return None
    if address is None:
        return None
    packed = ipaddress.IPv4Address(address).packed
    if not 0 <= port <= 0xFFFF:
        return None
    return (packed + port.to_bytes(2, "big")).hex().upper()


def ipv4_text(value: Any) -> str | None:
    """An IPv4 address from four octets or dotted text; None otherwise."""
    if value is None or isinstance(value, (bool, int)):
        return None
    try:
        if isinstance(value, (bytes, bytearray)):
            return str(ipaddress.IPv4Address(bytes(value)))
        parts = str(value).strip().split(".")
        if len(parts) != 4 or not all(part.isdigit() for part in parts):
            return None
        # int() per octet also takes zero-padded text such as "192.168.001.010"
        return str(ipaddress.IPv4Address(bytes(int(part) for part in parts)))
    except ValueError:
        return None


def json_value(value: Any) -> Any:
    """A read property value as JSON data.

    Atomic values are encoded by bacpypes3's JSON helpers (enumerations and
    object identifiers as their names, bit strings as the names of the set
    bits); Null becomes None, a choice (e.g. a priority array slot) its chosen
    value, a sequence a mapping of its present elements, an array or list a
    list.

    bacpypes3's own sequence_to_json raises TypeError for arrays inside a
    sequence and keeps the name of a choice's element, so the walk over
    ``_elements`` (the element names bacpypes3's JSON helpers use as well)
    stays here; tests/test_values.py pins that attribute.
    """
    if value is None or isinstance(value, Null):
        return None
    if isinstance(value, Atomic):
        return atomic_encode(value)
    if isinstance(value, Choice):
        for attr in value._elements:
            chosen = getattr(value, attr, None)
            if chosen is not None:
                return json_value(chosen)
        return None
    if isinstance(value, Sequence):
        return {
            attr: json_value(element)
            for attr in value._elements
            if (element := getattr(value, attr, None)) is not None
        }
    if isinstance(value, AnyValue):
        return taglist_to_json_list(value.tagList)
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, (bool, int, float, str)):
        return value
    return str(value)
