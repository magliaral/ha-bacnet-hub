from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import timedelta
from typing import Any, Callable, Dict, NamedTuple

from bacpypes3.apdu import (
    ErrorRejectAbortNack,
    SubscribeCOVPropertyRequest,
    SubscribeCOVRequest,
)
from bacpypes3.basetypes import ObjectType, PropertyIdentifier, PropertyReference
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Boolean, Null, ObjectIdentifier
from bacpypes3.service.cov import SubscriptionContextManager
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.typing import StateType

from .const import (
    CONF_INSTANCE,
    CONF_WRITE_PRIORITY,
    DEFAULT_WRITE_PRIORITY,
    DOMAIN,
    KEY_CLIENT_COV_UNSUPPORTED,
    WRITE_PRIORITY_OPTIONS,
    client_display_name,
)
from .helpers.bacnet import device_instance_from_identifier as _device_instance_from_identifier
from .point_overrides import (
    PLATFORM,
    READ_ONLY_PLATFORMS,
    WRITE_TARGET,
    WRITE_TARGET_RELINQUISH_DEFAULT,
    point_overrides,
)
from .protocol.errors import FailureKind, classify
from .protocol.object_list import read_object_list
from .protocol.reads import device_reader
from .protocol.throttle import PeerSilentError, RequestClass, RequestDropped, request_class
from .protocol.values import (
    ipv4_text,
    mac_colon_text,
    mac_from_ip_port,
    mac_hex,
    parse_device_status,
    parse_priority_array,
    parse_priority_slot,
    parse_status_flag_names,
    parse_status_flags,
)

HUB_DIAGNOSTIC_FIELDS: list[tuple[str, str]] = [
    ("description", "Description"),
    ("firmware_revision", "Firmware revision"),
    ("model_name", "Model name"),
    ("object_identifier", "Object identifier"),
    ("object_name", "Object name"),
    ("system_status", "System status"),
    ("vendor_identifier", "Vendor identifier"),
    ("vendor_name", "Vendor name"),
    ("ip_address", "IP address"),
    ("ip_subnet_mask", "IP subnet mask"),
    ("mac_address_raw", "MAC address"),
]
HUB_DIAGNOSTIC_SCAN_INTERVAL = timedelta(seconds=60)
CLIENT_DISCOVERY_TIMEOUT_SECONDS = 3.0
CLIENT_REDISCOVERY_INTERVAL = timedelta(minutes=15)
CLIENT_REFRESH_MIN_SECONDS = 55.0
CLIENT_COV_LEASE_SECONDS = 600
# Random extra lease seconds per subscription, so the renewals of points
# subscribed together spread out instead of meeting forever.
CLIENT_COV_LEASE_JITTER_SECONDS = 120
# Renew the COV subscription in place (same process id and monitored object,
# ASHRAE 135 clause 13.14) at this fraction of the lease lifetime, so the
# device never sees the subscription lapse between renewals.
CLIENT_COV_RENEW_FACTOR = 0.8
# Ask for confirmed (acknowledged) COV notifications first; a device that
# rejects the request is retried with unconfirmed notifications.
CLIENT_COV_CONFIRMED_NOTIFICATIONS = True
# The hub uses one subscriber process identifier for all of its COV
# subscriptions: its own device instance, so entries in a device's
# active_cov_subscriptions are recognisable as this hub. Fallback when the
# instance is unknown or out of range (BACnet allows 1..4194303).
DEFAULT_COV_PROCESS_IDENTIFIER = 8123
COV_PROCESS_IDENTIFIER_MAX = 4194303
# Properties subscribed per commandable point with SubscribeCOVProperty
# (ASHRAE 135 clause 13.15) in addition to the object-wide SubscribeCOV. The
# latter delivers presentValue and statusFlags, whose out-of-service, fault
# and in-alarm bits stand in for outOfService, reliability and eventState.
# relinquishDefault only shows once no slot is active, and then through
# presentValue; it is read at import and after own writes. Devices that
# decline priorityArray fall back to polling for it.
CLIENT_COV_PROPERTY_SUBSCRIPTIONS_COMMANDABLE: tuple[str, ...] = ("priorityArray",)
# A device that announces itself with I-Am may have rebooted and lost its
# subscriptions; the hub then renews in place, at most this often per point.
CLIENT_COV_IAM_REFRESH_MIN_SECONDS = 30.0

# Delay before reading back presentValue after a write/relinquish. A write
# below the highest active priority slot does not change presentValue and
# COV stays silent when nothing changed, so the cache must be verified.
CLIENT_WRITE_READBACK_DELAY_SECONDS = 1.0

CLIENT_DIAGNOSTIC_FIELDS: list[tuple[str, str]] = list(HUB_DIAGNOSTIC_FIELDS)
NETWORK_DIAGNOSTIC_KEYS = {"ip_address", "ip_subnet_mask", "mac_address_raw"}
# Point type slugs whose presentValue is a 1-based state number.
MULTI_STATE_SLUGS = frozenset({"mi", "mo", "mv"})
CLIENT_POINT_SUPPORTED_TYPES: dict[str, tuple[str, str]] = {
    "analoginput": ("ai", "analog-input"),
    "analogoutput": ("ao", "analog-output"),
    "analogvalue": ("av", "analog-value"),
    "binaryinput": ("bi", "binary-input"),
    "binaryoutput": ("bo", "binary-output"),
    "binaryvalue": ("bv", "binary-value"),
    "multistateinput": ("mi", "multi-state-input"),
    "multistateoutput": ("mo", "multi-state-output"),
    "multistatevalue": ("mv", "multi-state-value"),
    "characterstringvalue": ("csv", "characterstring-value"),
}


def _to_state(value: Any) -> StateType:
    if value is None:
        return None
    if isinstance(value, (str, int, float)):
        return value
    return str(value)


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except Exception:
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except Exception:
        return None


def _limit_float(value: Any) -> float | None:
    """minPresValue, maxPresValue or resolution as a float. NaN, which equals
    nothing, is None like a property the device does not have; infinity
    stays and means no limit on that side."""
    number = _to_float(value)
    return None if number is None or math.isnan(number) else number


_TRUE_TEXT = {"true", "1", "active", "on", "yes"}
_FALSE_TEXT = {"false", "0", "inactive", "off", "no"}


def _to_bool(value: Any) -> bool | None:
    """Coerce BACnet booleans (bacpypes3 Boolean is an int subclass) and text."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    text = str(value).strip().lower()
    if text in _TRUE_TEXT:
        return True
    if text in _FALSE_TEXT:
        return False
    return None


def _object_identifier_text(value: Any) -> str | None:
    if isinstance(value, tuple) and len(value) == 2:
        obj_type, inst = value
        type_txt = str(obj_type or "").strip().replace("-", "_").upper()
        if type_txt and _to_int(inst) is not None:
            return f"OBJECT_{type_txt}:{int(inst)}"
    text = str(value or "").strip()
    return text or None


def _object_identifier_instance_text(value: Any, fallback: int | None = None) -> str | None:
    if isinstance(value, tuple) and len(value) == 2:
        inst = _to_int(value[1])
        if inst is not None:
            return str(inst)
    text = str(value or "").strip()
    if text:
        m = re.search(r":\s*(\d+)\s*$", text)
        if m:
            return m.group(1)
        if text.isdigit():
            return text
    if fallback is not None:
        return str(int(fallback))
    return None


def _client_id(instance: int) -> str:
    return f"client_{int(instance)}"


def _client_diag_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_diag_{entry_id}_{client_id}"


def _hub_diag_signal(entry_id: str) -> str:
    return f"{DOMAIN}_hub_diag_{entry_id}"


def _client_points_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_points_{entry_id}_{client_id}"


def _client_point_signal(entry_id: str, client_id: str, point_key: str) -> str:
    """Update of one point; only its entity listens."""
    return f"{DOMAIN}_client_point_{entry_id}_{client_id}_{point_key}"


def _entry_points_signal(entry_id: str) -> str:
    return f"{DOMAIN}_entry_points_{entry_id}"


def _client_cov_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_cov_{entry_id}_{client_id}"


def _client_rescan_signal(entry_id: str) -> str:
    return f"{DOMAIN}_client_rescan_{entry_id}"


def _diag_field_slug(key: str) -> str:
    text = str(key or "").strip().lower()
    if text == "mac_address_raw":
        return "mac_address"
    return re.sub(r"[^a-z0-9_]+", "_", text).strip("_") or "value"


def _doi_entity_id(
    instance: int | str | None, field_key: str, *, network: bool, domain: str = "sensor"
) -> str:
    inst = _to_int(instance)
    if inst is None:
        inst = 0
    prefix = "net_" if network else ""
    return f"{domain}.bacnet_doi_{int(inst)}_{prefix}{_diag_field_slug(field_key)}"


def _point_entity_id(
    client_instance: int,
    type_slug: str,
    object_instance: int,
    *,
    entity_domain: str = "sensor",
) -> str:
    return (
        f"{str(entity_domain or 'sensor').strip().lower()}."
        f"bacnet_doi_{int(client_instance)}_{type_slug}_{int(object_instance)}"
    )


def _point_unique_id(entry_id: str, client_id: str, type_slug: str, object_instance: int) -> str:
    return f"{entry_id}-{client_id}-point-{type_slug}-{int(object_instance)}"


def _client_cov_unsupported(hass: HomeAssistant, entry_id: str, client_id: str) -> set[str]:
    """Return the mutable set of "<object-type>:<property>" pairs a device
    declined or never answered for SubscribeCOVProperty."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(KEY_CLIENT_COV_UNSUPPORTED, {})
    return store.setdefault(entry_id, {}).setdefault(client_id, set())


def _cov_unsupported_key(object_identifier: Any, property_identifier: str) -> str:
    object_type = str(object_identifier).split(",", 1)[0].strip()
    return f"{object_type}:{property_identifier}"


async def _cov_cancel_request(app: Any, request: Any) -> BaseException | None:
    """Send a COV cancellation; returns the device's error or the missing
    answer instead of raising.

    bacpypes3 raises an Error/Reject/Abort answer (a BaseException), which
    would escape the entity's teardown; a device that no longer knows the
    object answers unknown-object here. A cancel that is not answered must
    not keep the object subscription from being cancelled as well.
    """
    try:
        await app.request(request)
    except (ErrorRejectAbortNack, TimeoutError) as err:
        return err
    return None


def _cov_process_identifier(hub_instance: Any) -> int:
    """Subscriber process identifier shared by all COV subscriptions of the hub.

    A device identifies a subscription by (process id, subscriber address,
    monitored object), so every point can share the hub's device instance as
    process id. Re-subscribing after a restart then renews the existing entry
    on the device instead of adding a second one.
    """
    value = _to_int(hub_instance)
    if value is None or value < 1 or value > COV_PROCESS_IDENTIFIER_MAX:
        return DEFAULT_COV_PROCESS_IDENTIFIER
    return int(value)


def _client_cache_root(hass: HomeAssistant) -> dict[str, dict[str, dict[str, Any]]]:
    root = hass.data.setdefault(DOMAIN, {})
    return root.setdefault("client_diag_cache", {})


# HA 2026.9 deprecated DeviceInfo(via_device=<identifier>) in favour of
# via_device_id=<registry id>. Passing the old key is reported once as a
# warning and then raises for every further entity, so only the first entity
# per platform was added. Older cores do not know via_device_id at all, so
# the key is chosen from what the running core's DeviceInfo declares.
_SUPPORTS_VIA_DEVICE_ID = "via_device_id" in getattr(DeviceInfo, "__annotations__", {})


def _hub_device_ids(hass: HomeAssistant) -> dict[str, str]:
    root = hass.data.setdefault(DOMAIN, {})
    return root.setdefault("hub_device_ids", {})


def _hub_device_id_set(hass: HomeAssistant, entry_id: str, device_id: str) -> None:
    _hub_device_ids(hass)[entry_id] = str(device_id)


def _registry_device(
    registry: dr.DeviceRegistry, identifier: tuple[str, str], entry_id: str
) -> dr.DeviceEntry | None:
    """The entry's device with this identifier.

    Newer Home Assistant versions deprecate async_get_device (it stops
    working in 2027.8) for async_get_device_by_identifier, which 2026.3 does
    not have yet.
    """
    lookup = getattr(registry, "async_get_device_by_identifier", None)
    if lookup is not None:
        return lookup(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


def _hub_device_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Registry id of the hub device that represents this config entry."""
    cached = _hub_device_ids(hass).get(entry_id)
    if cached:
        return cached
    try:
        registry = dr.async_get(hass)
    except Exception:
        return None
    device = _registry_device(registry, (DOMAIN, entry_id), entry_id)
    if device is None:
        return None
    _hub_device_id_set(hass, entry_id, device.id)
    return device.id


def _client_device_info(
    hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int
) -> DeviceInfo:
    """DeviceInfo for a discovered BACnet client, linked to the hub device."""
    diag_cache = _client_cache_get(hass, entry_id, client_id)
    device_data = dict(diag_cache.get("device", {}) or {})
    # The hub link goes into the constructor: HA 2026.12 turned DeviceInfo
    # from a TypedDict into a dataclass and deprecated setting it like a dict
    # (stops working in HA 2027.12); keyword arguments work with both.
    hub_link: dict[str, Any] = {}
    if _SUPPORTS_VIA_DEVICE_ID:
        hub_device_id = _hub_device_id(hass, entry_id)
        if hub_device_id:
            hub_link["via_device_id"] = hub_device_id
    else:
        hub_link["via_device"] = (DOMAIN, entry_id)
    return DeviceInfo(
        identifiers={(DOMAIN, client_id)},
        name=str(diag_cache.get("name") or client_display_name(client_instance)),
        manufacturer=_safe_text(device_data.get("vendor_name")),
        model=_safe_text(device_data.get("model_name")),
        sw_version=_safe_text(device_data.get("firmware_revision")),
        hw_version=_safe_text(device_data.get("hardware_revision")),
        serial_number=_safe_text(device_data.get("serial_number")),
        **hub_link,
    )


def _client_cache_get(hass: HomeAssistant, entry_id: str, client_id: str) -> dict[str, Any]:
    per_entry = _client_cache_root(hass).setdefault(entry_id, {})
    return per_entry.setdefault(client_id, {})


def _client_cache_set(hass: HomeAssistant, entry_id: str, client_id: str, payload: dict[str, Any]) -> None:
    cache = _client_cache_get(hass, entry_id, client_id)
    cache.update(payload or {})


def _client_points_root(hass: HomeAssistant) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    root = hass.data.setdefault(DOMAIN, {})
    return root.setdefault("client_point_cache", {})


def _client_points_get(hass: HomeAssistant, entry_id: str, client_id: str) -> dict[str, dict[str, Any]]:
    per_entry = _client_points_root(hass).setdefault(entry_id, {})
    return per_entry.setdefault(client_id, {})


def _entry_client_points(hass: HomeAssistant, entry_id: str) -> dict[str, dict[str, dict[str, Any]]]:
    return _client_points_root(hass).setdefault(entry_id, {})


def alarm_flag_signal(entry_id: str) -> str:
    """The in-alarm status flag of a point changed; the payload is the
    point's client id."""
    return f"{DOMAIN}_alarm_flag_{entry_id}"


def point_in_alarm(point: dict[str, Any]) -> bool | None:
    """The point's in-alarm status flag; None until its statusFlags were read."""
    flags = point.get("status_flags")
    return None if flags is None else "in-alarm" in flags


def _client_points_set(
    hass: HomeAssistant,
    entry_id: str,
    client_id: str,
    payload: dict[str, dict[str, Any]],
) -> None:
    cache = _client_points_get(hass, entry_id, client_id)
    flag_changed = False
    for point_key, point in (payload or {}).items():
        # Unknown counts as not in alarm: a flag first read as set counts.
        after = point_in_alarm(point or {})
        flag_changed |= after is not None and bool(point_in_alarm(cache.get(point_key) or {})) != after
    cache.update(payload or {})
    if flag_changed:
        async_dispatcher_send(hass, alarm_flag_signal(entry_id), client_id)


def _normalize_write_priority(value: Any) -> int:
    """Coerce a configured write priority; anything invalid becomes the default."""
    try:
        priority = int(value)
    except (TypeError, ValueError):
        return DEFAULT_WRITE_PRIORITY
    return priority if priority in WRITE_PRIORITY_OPTIONS else DEFAULT_WRITE_PRIORITY


def _entry_write_priority(hass: HomeAssistant, entry_id: str) -> int:
    """Global BACnet write priority from the hub's device settings (default 8)."""
    entry = hass.config_entries.async_get_entry(str(entry_id))
    if entry is None:
        return DEFAULT_WRITE_PRIORITY
    merged = {**(entry.data or {}), **(entry.options or {})}
    return _normalize_write_priority(merged.get(CONF_WRITE_PRIORITY, DEFAULT_WRITE_PRIORITY))


def _client_locks_root(hass: HomeAssistant) -> dict[str, dict[str, asyncio.Lock]]:
    root = hass.data.setdefault(DOMAIN, {})
    return root.setdefault("client_diag_locks", {})


def _client_lock_get(hass: HomeAssistant, entry_id: str, client_id: str) -> asyncio.Lock:
    per_entry = _client_locks_root(hass).setdefault(entry_id, {})
    lock = per_entry.get(client_id)
    if lock is None:
        lock = asyncio.Lock()
        per_entry[client_id] = lock
    return lock


def _safe_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_object_type_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _supported_point_type(value: Any) -> tuple[str, str] | None:
    if isinstance(value, tuple) and len(value) == 2:
        return _supported_point_type(value[0])
    # ObjectType analog-input is 0, so no truth test on value
    raw = "" if value is None else str(value).strip()
    key = _normalize_object_type_key(raw)
    if key in CLIENT_POINT_SUPPORTED_TYPES:
        return CLIENT_POINT_SUPPORTED_TYPES[key]

    for prefix in ("objecttype", "object", "enum", "bacnetobjecttype"):
        if key.startswith(prefix):
            trimmed = key[len(prefix):]
            if trimmed in CLIENT_POINT_SUPPORTED_TYPES:
                return CLIENT_POINT_SUPPORTED_TYPES[trimmed]

    low = raw.lower()
    if "analog" in low and "input" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("analoginput")
    if "analog" in low and "output" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("analogoutput")
    if "analog" in low and "value" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("analogvalue")
    if "binary" in low and "input" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("binaryinput")
    if "binary" in low and "output" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("binaryoutput")
    if "binary" in low and "value" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("binaryvalue")
    if "multistate" in low and "value" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("multistatevalue")
    if "characterstring" in low and "value" in low:
        return CLIENT_POINT_SUPPORTED_TYPES.get("characterstringvalue")
    return None


def _object_instance(value: Any) -> int | None:
    if isinstance(value, tuple) and len(value) == 2:
        return _to_int(value[1])
    text = str(value or "").strip()
    m = re.search(r"(\d+)\s*$", text)
    if m:
        return _to_int(m.group(1))
    return None


def _point_native_value_from_payload(point: dict[str, Any]) -> StateType:
    value = point.get("present_value")
    if value is None:
        return None

    type_slug = str(point.get("type_slug") or "")
    if type_slug in {"ai", "ao", "av"}:
        try:
            rounded = round(float(value), 3)
            if rounded == -0.0:
                rounded = 0.0
            return rounded
        except Exception:
            pass
    if type_slug in {"bi", "bo", "bv"}:
        text = str(value).strip().lower()
        if text in ("active", "on", "true", "1"):
            active_text = _safe_text(point.get("active_text"))
            return active_text or "active"
        if text in ("inactive", "off", "false", "0"):
            inactive_text = _safe_text(point.get("inactive_text"))
            return inactive_text or "inactive"
        return str(value)

    if type_slug in MULTI_STATE_SLUGS:
        idx = _to_int(value)
        texts = point.get("state_text")
        if idx is not None and isinstance(texts, (list, tuple)):
            pos = idx - 1
            if 0 <= pos < len(texts):
                label = _safe_text(texts[pos])
                if label:
                    return label

    if isinstance(value, (str, int, float)):
        return value
    return str(value)


def _multi_state_options(point: dict[str, Any]) -> list[str]:
    """Options of a multi-state point, option n for state n: its state texts,
    otherwise the state numbers up to numberOfStates (at most 128).

    A state without a text gets its number and a repeated text gets the
    state number appended, so an option never stands for two states.
    """
    texts = point.get("state_text")
    options: list[str] = []
    if isinstance(texts, (list, tuple)) and any(str(item).strip() for item in texts):
        for number, item in enumerate(texts, 1):
            option = str(item).strip() or str(number)
            while option in options:
                option = f"{option} ({number})"
            options.append(option)
    if not options:
        count = _to_int(point.get("number_of_states")) or 0
        if count > 0:
            options = [str(idx) for idx in range(1, min(count, 128) + 1)]
    return options


def _multi_state_option(point: dict[str, Any], options: list[str]) -> str | None:
    """The option of the point's presentValue (a 1-based state number)."""
    idx = _to_int(point.get("present_value"))
    if idx is not None and 0 < idx <= len(options):
        return options[idx - 1]
    return None


def _point_has_priority_array(point: dict[str, Any]) -> bool:
    raw = point.get("has_priority_array")
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    if isinstance(raw, (list, tuple, set, dict)):
        return len(raw) > 0
    text = str(raw).strip().lower()
    return bool(text and text not in {"none", "null", "false", "0", "[]", "()"})


def _point_extra_attributes(point: dict[str, Any]) -> dict[str, Any]:
    """State attributes for commandable points (empty without a priorityArray)."""
    priority_array = point.get("priority_array")
    if not isinstance(priority_array, list):
        return {}
    return {
        "priority_array": list(priority_array),
        "relinquish_default": point.get("relinquish_default"),
    }


def _coerce_present_value(point: dict[str, Any], value: Any) -> Any:
    """Convert a service value into what the point's presentValue expects.

    Analog objects take a float, binary objects 1/0 (from bool, 1/0, on/off,
    active/inactive), multi-state objects the 1-based state number or one of
    their state texts, string objects the text. Raises ServiceValidationError
    for values that cannot be mapped.
    """
    type_slug = str(point.get("type_slug") or "").strip().lower()
    if type_slug in {"ai", "ao", "av"}:
        number = _to_float(value)
        if number is None:
            raise ServiceValidationError(f"{value!r} is not a number")
        return number
    if type_slug in {"bi", "bo", "bv"}:
        flag = _to_bool(value)
        if flag is None:
            raise ServiceValidationError(f"{value!r} is not a binary value (on/off, true/false, 1/0)")
        return 1 if flag else 0
    if type_slug in MULTI_STATE_SLUGS:
        # The options the entity offers, e.g. "Off (4)" for a repeated text;
        # ignoring case only where that leaves a single state.
        options = _multi_state_options(point)
        wanted = str(value).strip()
        if wanted in options:
            return options.index(wanted) + 1
        folded = [option.casefold() for option in options]
        if folded.count(wanted.casefold()) == 1:
            return folded.index(wanted.casefold()) + 1
        index = _to_int(value) if not isinstance(value, bool) else None
        if index is None or index < 1:
            raise ServiceValidationError(
                f"{value!r} is neither a state number (from 1) nor a known state text"
            )
        return index
    if type_slug == "csv":
        return str(value)
    raise ServiceValidationError(f"presentValue of {type_slug or 'unknown'} objects cannot be written")


def _point_status_attributes(point: dict[str, Any]) -> dict[str, Any]:
    """The object's status flags as a ``status_flags`` mapping; omitted
    while they have not been read."""
    flags = parse_status_flags(point.get("status_flags"))
    return {"status_flags": flags} if flags is not None else {}


def _point_state_attributes(point: dict[str, Any]) -> dict[str, Any]:
    """All state attributes of a client point entity.

    Priority attributes stay limited to points with a priorityArray whose
    entity writes to the device; the bundled tile feature keys on the
    presence of ``priority_array``.
    """
    attrs = _point_status_attributes(point)
    if _point_writes_from_ha(point):
        attrs.update(_point_extra_attributes(point))
    return attrs


def _point_is_writable(point: dict[str, Any]) -> bool:
    """The point type and its priorityArray allow writes from Home Assistant
    (whatever platform the user chose for it)."""
    type_slug = str(point.get("type_slug") or "").strip().lower()
    if type_slug in {"av", "bv", "mv", "csv"}:
        return True
    if type_slug in {"ao", "bo", "mo"}:
        return _point_has_priority_array(point)
    return False


def _point_is_commandable(point: dict[str, Any]) -> bool:
    """Commandable per BACnet: object exposes a priority array we can write to."""
    type_slug = str(point.get("type_slug") or "").strip().lower()
    return type_slug in {"ao", "bo", "mo", "av", "bv", "mv"} and _point_has_priority_array(point)


def _client_instance_for(point: dict[str, Any], client_id: str) -> int:
    """Device instance for a client point, falling back to the client_id suffix."""
    instance = _to_int((point or {}).get("client_instance"))
    if instance is None:
        instance = _to_int(str(client_id).split("_")[-1]) or 0
    return int(instance)


def _setup_client_point_platform(
    hass: HomeAssistant,
    entry: Any,
    async_add_entities: Callable[[list[Any]], None],
    *,
    match: Callable[[dict[str, Any]], bool],
    build: Callable[[str, int, str, dict[str, Any]], Any],
) -> None:
    """Create client point entities now and whenever new points are imported.

    match/build run per point: build(client_id, client_instance, point_key,
    point) returns the entity.
    """
    added: set[tuple[str, str]] = set()

    @callback
    def _add_missing(_payload=None) -> None:
        entities: list[Any] = []
        for client_id, point_cache in _entry_client_points(hass, entry.entry_id).items():
            cid = str(client_id)
            for point_key, point in point_cache.items():
                point = point or {}
                key = (cid, str(point_key))
                if key in added or not match(point):
                    continue
                entities.append(
                    build(cid, _client_instance_for(point, cid), str(point_key), point)
                )
                added.add(key)
        if entities:
            async_add_entities(entities)

    _add_missing()
    entry.async_on_unload(
        async_dispatcher_connect(hass, _entry_points_signal(entry.entry_id), _add_missing)
    )


def _default_point_platform(point: dict[str, Any]) -> str:
    """The platform the point type and its priorityArray call for."""
    type_slug = str(point.get("type_slug") or "").strip().lower()
    if type_slug == "csv":
        return "text"
    if type_slug in {"ai", "mi"}:
        return "sensor"
    if type_slug == "bi":
        return "binary_sensor"
    if type_slug in {"mv", "mo"}:
        return "select" if _point_is_writable(point) else "sensor"
    if type_slug in {"av", "ao"}:
        return "number" if _point_is_writable(point) else "sensor"
    if type_slug in {"bv", "bo"}:
        return "switch" if _point_is_writable(point) else "binary_sensor"
    return "sensor"


# Platforms whose entities write to the device.
_WRITABLE_PLATFORMS = frozenset({"number", "switch", "select", "text"})


def _point_platform_choices(point: dict[str, Any]) -> list[str]:
    """Platforms the point may be shown on: its default first, then the
    read-only counterpart of a writable default."""
    default = _default_point_platform(point)
    read_only = READ_ONLY_PLATFORMS.get(default)
    return [default] if read_only is None else [default, read_only]


def _point_platform(point: dict[str, Any]) -> str:
    """Platform of the point's entity: the one chosen in the point settings
    if the point allows it, otherwise the default."""
    choices = _point_platform_choices(point)
    wanted = point_overrides(point).get(PLATFORM)
    return wanted if wanted in choices else choices[0]


def _point_writes_from_ha(point: dict[str, Any]) -> bool:
    return _point_platform(point) in _WRITABLE_PLATFORMS


def _point_writes_relinquish_default(point: dict[str, Any]) -> bool:
    """The entity writes relinquishDefault instead of presentValue: chosen
    in the point settings, and only for commandable objects."""
    return (
        point_overrides(point).get(WRITE_TARGET) == WRITE_TARGET_RELINQUISH_DEFAULT
        and _point_is_commandable(point)
    )


_LOGGER = logging.getLogger(__name__)


def _merge_non_none(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    merged = dict(previous or {})
    for key, value in dict(current or {}).items():
        if value is not None:
            merged[key] = value
        elif key not in merged:
            merged[key] = None
    return merged


# write_property returns (does not raise) these when it cannot encode the
# value: bacpypes3 knows no class for the object type or no type for the
# property.
_WRITE_NOT_ENCODABLE = ("-no object class-", "-no property type-")

# English messages of the "exceptions" translations (kept equal to en.json by
# a test). str() of an error without a message needs a running Home
# Assistant; the frontend shows the translation either way.
_DEVICE_FAILURE_MESSAGES = {
    "write_rejected": "{target}: the device rejected the write ({reason})",
    "write_no_answer": "{target}: the device did not answer the write",
    "write_not_encodable": "{target}: the value cannot be encoded for this object ({reason})",
    "read_rejected": "{target}: the device rejected the read ({reason})",
    "read_no_answer": "{target}: the device did not answer the read",
    "read_not_decodable": "{target}: the answer cannot be decoded ({reason})",
    "metadata_not_read": "{device}: the device did not answer the metadata read",
    "alarms_not_read": "{device}: the device did not answer the alarm query",
    "alarms_unsupported": "{device}: the device does not report its alarms",
    "alarm_ack_rejected": "{target}: the device rejected the acknowledgment ({reason})",
    "alarm_ack_no_answer": "{target}: the device did not answer the acknowledgment",
}


def _device_failure(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        _DEVICE_FAILURE_MESSAGES[key].format(**placeholders),
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def _property_target(objid: Any, prop: Any, array_index: int | None = None) -> str:
    """Object, property and index as messages name them, e.g.
    analog-value,1 priorityArray[8]."""
    index = "" if array_index is None else f"[{int(array_index)}]"
    return f"{objid} {prop}{index}"


async def _write_property(
    app: Any,
    address: str,
    objid: Any,
    prop: Any,
    value: Any,
    *,
    priority: int | None = None,
    array_index: int | None = None,
) -> None:
    """Write one property with exactly one WriteProperty.

    The hub never repeats a write, not even after a timeout: the device may
    have executed it. Retransmissions of the same request within one
    transaction are bacpypes3's own (APDU retries), and the hub waits for
    the transaction to end before it reports a missing answer; a write is
    sent even while the device counts as silent. Failures are raised as
    HomeAssistantError.
    """
    target = _property_target(objid, prop, array_index)
    try:
        result = await app.write_property(
            address, objid, prop, value, array_index=array_index, priority=priority
        )
    except (ErrorRejectAbortNack, TimeoutError) as err:
        if classify(err) is FailureKind.NO_ANSWER:
            failure = _device_failure("write_no_answer", target=target)
        else:
            failure = _device_failure("write_rejected", target=target, reason=str(err))
        _LOGGER.warning("BACnet write failed: %s", failure)
        _LOGGER.debug("Failed write of %s went to %s", target, address)
        raise failure from err
    except (ValueError, TypeError) as err:
        # bacpypes3 casts the value to the property's datatype before sending;
        # its message quotes the value, so it stays on debug level and out of
        # the error, which automations and scripts log.
        failure = _device_failure(
            "write_not_encodable", target=target, reason="not of the property's datatype"
        )
        _LOGGER.warning("BACnet write failed: %s", failure)
        _LOGGER.debug("Encoding the write of %s failed: %s", target, err)
        raise failure from err
    if isinstance(result, str) and result in _WRITE_NOT_ENCODABLE:
        failure = _device_failure("write_not_encodable", target=target, reason=result)
        _LOGGER.warning("BACnet write failed: %s", failure)
        raise failure


async def _write_client_point_property(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    prop: str,
    value: Any,
    *,
    priority: int | None = None,
) -> None:
    """Write one property of a client point (see _write_property)."""
    await _write_property(
        app, address, f"{object_type},{int(object_instance)}", prop, value, priority=priority
    )


async def _write_client_point_present_value(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    value: Any,
    *,
    priority: int | None = None,
) -> None:
    await _write_client_point_property(
        app,
        address,
        object_type,
        object_instance,
        "presentValue",
        value,
        priority=priority,
    )


async def _async_release_point(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    priority: int,
) -> dict[str, Any]:
    """Write Null at the given priority and re-read the point immediately.

    Returns the cache updates (present_value, priority_array) so the caller
    can refresh the HA state without waiting for a COV notification.
    """
    await _write_client_point_present_value(
        app,
        address,
        object_type,
        int(object_instance),
        Null(()),
        priority=int(priority),
    )
    return await _async_read_point_updates(
        app, address, object_type, object_instance, CLIENT_PRIORITY_PROPERTIES_READBACK
    )


# Read back after a write or release of a commandable point, and polled for
# commandable points without a priorityArray subscription.
CLIENT_PRIORITY_PROPERTIES_READBACK: tuple[str, ...] = (
    "presentValue",
    "priorityArray",
    "relinquishDefault",
)


def _point_updates(values: dict[str, Any]) -> dict[str, Any]:
    """Cache updates from read property values (see ReadResult.values).

    Properties that were not read or not answered are left out, so a failed
    read never clobbers the cache.
    """
    updates: dict[str, Any] = {}
    if values.get("presentValue") is not None:
        updates["present_value"] = values["presentValue"]
    status_flags = parse_status_flag_names(values.get("statusFlags"))
    if status_flags is not None:
        updates["status_flags"] = status_flags
    priority_array = parse_priority_array(values.get("priorityArray"))
    if priority_array is not None:
        updates["priority_array"] = priority_array
    relinquish_default = parse_priority_slot(values.get("relinquishDefault"))
    if relinquish_default is not None:
        updates["relinquish_default"] = relinquish_default
    return updates


async def _async_read_point_updates(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    properties: tuple[str, ...],
) -> dict[str, Any]:
    """Read properties of one point right away (interactive) and return the
    cache updates."""
    objid = ObjectIdentifier((str(object_type), int(object_instance)))
    try:
        with request_class(RequestClass.INTERACTIVE):
            result = await device_reader(app, address).read([objid], properties)
    except (PeerSilentError, RequestDropped):
        return {}
    return _point_updates(result.values(objid))


async def _async_set_point_out_of_service(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    enabled: bool,
) -> dict[str, Any]:
    """Write outOfService (a plain Boolean, no priority) and re-read the point.

    Returns the cache updates so the caller can refresh the HA state without
    waiting for the COV notification of the changed statusFlags.
    """
    await _write_client_point_property(
        app,
        address,
        object_type,
        int(object_instance),
        "outOfService",
        Boolean(bool(enabled)),
    )
    return await _async_read_point_updates(
        app, address, object_type, object_instance, ("statusFlags", "presentValue")
    )


def _hub_cov_registry(app: Any) -> dict[tuple[Any, int, Any], Any] | None:
    """Return the app's registry of hub COV contexts, or None if unsupported."""
    registry = getattr(app, "_hub_cov_contexts", None)
    return registry if isinstance(registry, dict) else None


class CovObjectSubscription(SubscriptionContextManager):
    """SubscribeCOV context keyed by (address, process id, monitored object).

    bacpypes3 keys its contexts by (address, process id) only, which would
    force a distinct process id per monitored object. The hub shares one
    process id across all of its subscriptions, so contexts are registered in
    the app's ``_hub_cov_contexts`` instead and HubApp dispatches incoming
    notifications by the full triple. Subscribing and renewal
    (``refresh_subscription``) are the hub's own, without bacpypes3's refresh
    timer; value decoding (``get_value``) is inherited.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # SubscribeCOVProperty subscriptions on the same object; their
        # notifications arrive through this context's queue.
        self.property_subscriptions: list[CovPropertySubscription] = []

    @property
    def registry_key(self) -> tuple[Any, int, Any]:
        return (
            self.address,
            self.subscriber_process_identifier,
            self.monitored_object_identifier,
        )

    async def __aenter__(self) -> "CovObjectSubscription":
        registry = _hub_cov_registry(self.app)
        if registry is None:
            raise RuntimeError("cov_not_supported")
        existing = registry.get(self.registry_key)
        if existing is not None and existing is not self:
            # Leftover of an abandoned run for the same object: close it first
            # so the device holds a single subscription per object.
            try:
                await existing.__aexit__(None, None, None)
            except Exception:
                _LOGGER.debug(
                    "Closing stale COV context %s failed", self.registry_key, exc_info=True
                )
        # Registered before the request goes out: a device may send the first
        # notification before its acknowledgement arrives. On failure the
        # entry is withdrawn again.
        registry[self.registry_key] = self
        try:
            await self.refresh_subscription()
        except BaseException:
            if registry.get(self.registry_key) is self:
                del registry[self.registry_key]
            raise
        return self

    async def refresh_subscription(self) -> None:
        """Subscribe or renew with a bounded wait; no bacpypes3 timer is armed.

        The hub owns the renewal schedule (see the entity's lease refresh),
        so bacpypes3's own ``call_later`` refresh is deliberately not set up.
        """
        request = SubscribeCOVRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            issueConfirmedNotifications=self.issue_confirmed_notifications,
            lifetime=self.lifetime,
            destination=self.address,
        )
        await self.app.request(request)

    async def __aexit__(self, *exc_details: Any) -> BaseException | None:
        """Cancel the subscription; returns the device's error response or the
        timeout, if any."""
        registry = _hub_cov_registry(self.app)
        if registry is not None and registry.get(self.registry_key) is self:
            del registry[self.registry_key]
        first_error: BaseException | None = None
        for property_subscription in list(self.property_subscriptions):
            outcome = await property_subscription.__aexit__(*exc_details)
            if outcome is not None and first_error is None:
                first_error = outcome
        self.property_subscriptions = []
        if exc_details and exc_details != (None, None, None):
            return None
        # No lifetime and no issueConfirmedNotifications = cancellation
        # (ASHRAE 135 clause 13.14.1).
        cancel_request = SubscribeCOVRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            destination=self.address,
        )
        response = await _cov_cancel_request(self.app, cancel_request)
        return response if response is not None else first_error


class CovPropertySubscription(SubscriptionContextManager):
    """SubscribeCOVProperty for one property of an already subscribed object.

    Shares process id, address and object with its CovObjectSubscription and
    is not registered on its own: COV notifications carry no property at the
    request level, so HubApp delivers them to the object context's queue.
    The hub owns the renewal schedule, so no refresh timer is armed here.
    """

    def __init__(
        self,
        app: Any,
        address: Address,
        monitored_object_identifier: ObjectIdentifier,
        subscriber_process_identifier: int,
        issue_confirmed_notifications: bool,
        lifetime: int,
        property_identifier: str,
    ) -> None:
        super().__init__(
            app,
            address,
            monitored_object_identifier,
            subscriber_process_identifier,
            issue_confirmed_notifications,
            lifetime,
        )
        self.property_identifier = PropertyIdentifier(property_identifier)

    def _property_reference(self) -> PropertyReference:
        # bacpypes3's Sequence type check wants the element's own (context
        # tagged) subclass; a plain PropertyReference instance is rejected.
        reference_cls = SubscribeCOVPropertyRequest._elements["monitoredPropertyIdentifier"]
        return reference_cls(propertyIdentifier=self.property_identifier)

    async def __aenter__(self) -> "CovPropertySubscription":
        await self.refresh_subscription()
        return self

    async def refresh_subscription(self) -> None:
        request = SubscribeCOVPropertyRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            issueConfirmedNotifications=self.issue_confirmed_notifications,
            lifetime=self.lifetime,
            monitoredPropertyIdentifier=self._property_reference(),
            destination=self.address,
        )
        await self.app.request(request)

    async def __aexit__(self, *exc_details: Any) -> BaseException | None:
        if exc_details and exc_details != (None, None, None):
            return None
        # Cancellation form (clause 13.15.1): no lifetime, no
        # issueConfirmedNotifications, but the property reference is required.
        cancel_request = SubscribeCOVPropertyRequest(
            subscriberProcessIdentifier=self.subscriber_process_identifier,
            monitoredObjectIdentifier=self.monitored_object_identifier,
            monitoredPropertyIdentifier=self._property_reference(),
            destination=self.address,
        )
        return await _cov_cancel_request(self.app, cancel_request)


async def _open_cov_property_subscription(
    context: CovObjectSubscription, property_identifier: str
) -> BaseException | None:
    """Add a SubscribeCOVProperty for one property to an object context.

    Returns None on success (the subscription is appended to the context's
    property list) or the error the device answered with.
    """
    subscription = CovPropertySubscription(
        context.app,
        context.address,
        context.monitored_object_identifier,
        context.subscriber_process_identifier,
        context.issue_confirmed_notifications,
        context.lifetime,
        property_identifier,
    )
    try:
        await subscription.__aenter__()
    except (ErrorRejectAbortNack, Exception) as err:
        return err
    context.property_subscriptions.append(subscription)
    return None


async def _open_cov_subscription_context(
    app: Any,
    *,
    address: str,
    object_identifier: str,
    process_id: int,
    lifetime: int | float,
    issue_confirmed_notifications: bool = CLIENT_COV_CONFIRMED_NOTIFICATIONS,
) -> tuple[CovObjectSubscription | None, BaseException | None]:
    """Open a COV subscription, falling back to unconfirmed notifications."""
    if _hub_cov_registry(app) is None:
        return None, RuntimeError("cov_not_supported")

    modes = [True, False] if issue_confirmed_notifications else [False]
    last_err: BaseException | None = None
    for confirmed in modes:
        context = CovObjectSubscription(
            app,
            Address(address),
            ObjectIdentifier(object_identifier),
            int(process_id),
            confirmed,
            int(lifetime),
        )
        try:
            await context.__aenter__()
            return context, None
        except ErrorRejectAbortNack as err:
            last_err = err
            # Without an answer the device has not declined anything.
            if confirmed and classify(err) is not FailureKind.NO_ANSWER:
                _LOGGER.debug(
                    "Device %s rejected confirmed COV for %s (%s); retrying unconfirmed",
                    address,
                    object_identifier,
                    err,
                )
                continue
            break
        except Exception as err:
            last_err = err
            break

    return None, last_err


async def _async_refresh_cov_subscription(context: Any) -> None:
    """Renew a subscription in place (same process id and monitored object),
    including its property subscriptions.

    The hub owns the renewal schedule; the contexts override bacpypes3's
    ``refresh_subscription``, so no bacpypes3 refresh timer exists. Raises
    the device's ErrorRejectAbortNack or TimeoutError when the renewal fails.
    """
    with request_class(RequestClass.RENEW):
        await context.refresh_subscription()
        for property_subscription in list(getattr(context, "property_subscriptions", ())):
            await property_subscription.refresh_subscription()


class ClientObjectList(NamedTuple):
    """Supported point objects of a device's whole object list, in device
    order."""

    points: list[tuple[str, int]]
    # Instance of the first network-port object in the list; the device-data
    # refresh reads it.
    network_port: int | None = None
    # Entries of the whole list, supported or not (for diagnostics)
    size: int = 0


async def _read_client_object_list(
    app: Any,
    address: str,
    client_instance: int,
) -> ClientObjectList:
    """Read a device's object list for the point import.

    A failed read is raised: the importer flags imported points that the
    list lacks as missing.
    """
    network_port: int | None = None
    points: list[tuple[str, int]] = []
    object_list = await read_object_list(app, address, int(client_instance))
    for object_type, instance in object_list:
        if network_port is None and object_type == ObjectType.networkPort:
            network_port = int(instance)
        type_info = _supported_point_type(object_type)
        if type_info:
            points.append((type_info[1], int(instance)))
    return ClientObjectList(points, network_port=network_port, size=len(object_list))


async def _discover_remote_clients(server: Any) -> list[tuple[int, str]]:
    app = getattr(server, "app", None)
    if app is None:
        _LOGGER.debug("Client discovery skipped: BACnet app not available")
        return []

    # bacpypes3's who_is() sends a global broadcast and resolves with the
    # collected I-Ams once its timeout has elapsed.
    try:
        responses = list(await app.who_is(timeout=CLIENT_DISCOVERY_TIMEOUT_SECONDS) or [])
    except Exception:
        _LOGGER.debug("Client discovery failed", exc_info=True)
        return []
    _LOGGER.debug("Client discovery returned %d responses", len(responses))

    local_instance = _to_int(getattr(server, "instance", None))
    clients: dict[tuple[int, str], tuple[int, str]] = {}
    for i_am in responses:
        try:
            dev_ident = getattr(i_am, "iAmDeviceIdentifier", None)
            instance = _device_instance_from_identifier(dev_ident)
            source = _safe_text(
                getattr(i_am, "pduSource", None)
                or getattr(i_am, "source", None)
            )
        except Exception:
            continue
        if instance is None or not source:
            _LOGGER.debug("Ignoring I-Am with unparsable payload: %r", i_am)
            continue
        if local_instance is not None and instance == local_instance:
            continue
        key = (instance, source)
        clients[key] = key

    discovered = sorted(clients.values(), key=lambda item: (item[0], item[1]))
    if discovered:
        _LOGGER.debug("Discovered BACnet clients (%d): %s", len(discovered), discovered)
    else:
        _LOGGER.debug(
            "Client discovery returned no usable I-Am responses "
            "(raw=%d, local_instance=%s)",
            len(responses),
            local_instance,
        )
    return discovered


async def _resolve_client_address(
    app: Any,
    server: Any,
    client_instance: int,
    fallback_address: str | None = None,
) -> str:
    instance = int(client_instance)
    address_text = str(fallback_address or "").strip()

    # I-Am / explicit scan source is authoritative for reconnects.
    # Do not override it with potentially stale device-info cache entries.
    if address_text:
        return address_text

    try:
        device_info = await app.get_device_info(instance)
        device_address = getattr(device_info, "device_address", None) if device_info else None
        if device_address:
            addr = str(device_address).strip()
            if addr:
                return addr
    except Exception:
        pass

    try:
        for found_instance, found_address in await _discover_remote_clients(server):
            if int(found_instance) == instance and str(found_address or "").strip():
                return str(found_address).strip()
    except Exception:
        pass

    return address_text


# Device and network-port properties read for a device's diagnostic data.
CLIENT_DEVICE_PROPERTIES: tuple[str, ...] = (
    "objectName",
    "objectIdentifier",
    "description",
    "modelName",
    "vendorName",
    "vendorIdentifier",
    "firmwareRevision",
    "applicationSoftwareVersion",
    "serialNumber",
    "systemStatus",
    # Changes when objects are added or removed (ASHRAE 135 clause 12.11.35);
    # an unchanged value spares the import a rescan of the object list.
    "databaseRevision",
)
CLIENT_NETWORK_PORT_PROPERTIES: tuple[str, ...] = (
    "objectIdentifier",
    "ipAddress",
    "ipSubnetMask",
    "bacnetIPUDPPort",
    "macAddress",
)


async def _read_client_runtime(
    app: Any,
    client_instance: int,
    client_address: str,
    network_port_instance_hint: int = 1,
) -> dict[str, Any]:
    instance = int(client_instance)
    address = str(client_address)
    # The instance comes from the object list (see _read_client_object_list);
    # 1 until the first import has read it.
    network_port_instance = max(1, int(network_port_instance_hint or 1))
    device_id = ObjectIdentifier(("device", instance))
    network_id = ObjectIdentifier(("network-port", network_port_instance))
    reader = device_reader(app, address)

    async def _read(objid: ObjectIdentifier, properties: tuple[str, ...]) -> dict[str, Any]:
        try:
            return (await reader.read([objid], properties)).values(objid)
        except (PeerSilentError, RequestDropped):
            return {}

    device = await _read(device_id, CLIENT_DEVICE_PROPERTIES)
    object_name = _safe_text(device.get("objectName"))
    if object_name is None and _object_identifier_text(device.get("objectIdentifier")) is None:
        return {
            "online": False,
            "has_device_object": False,
            "has_network_object": False,
            "device": {
                "client_instance": instance,
                "client_address": address,
                "object_identifier": str(instance),
            },
            "network": {
                "client_instance": instance,
                "client_address": address,
            },
            "network_port_instance": network_port_instance,
            "name": f"BACnet Client {instance}",
        }

    description = _safe_text(device.get("description"))
    model_name = _safe_text(device.get("modelName"))
    vendor_name = _safe_text(device.get("vendorName"))
    vendor_identifier = _to_int(device.get("vendorIdentifier"))
    firmware_revision = _safe_text(device.get("firmwareRevision"))
    # bacpypes3 0.1.1 knows no hardwareRevision property
    hardware_revision = None
    application_software_version = _safe_text(device.get("applicationSoftwareVersion"))
    serial_number = _safe_text(device.get("serialNumber"))
    object_identifier = _object_identifier_instance_text(
        device.get("objectIdentifier"),
        fallback=instance,
    )
    database_revision = _to_int(device.get("databaseRevision"))
    _, system_status = parse_device_status(device.get("systemStatus"))

    network = await _read(network_id, CLIENT_NETWORK_PORT_PROPERTIES)
    has_network_object = network.get("objectIdentifier") is not None

    ip_address_raw = network.get("ipAddress")
    ip_subnet_mask_raw = network.get("ipSubnetMask")
    udp_port = _to_int(network.get("bacnetIPUDPPort"))
    mac_raw = mac_hex(network.get("macAddress"))

    ip_address = ipv4_text(ip_address_raw) or _safe_text(ip_address_raw)
    ip_subnet_mask = ipv4_text(ip_subnet_mask_raw) or _safe_text(ip_subnet_mask_raw)
    if not mac_raw:
        mac_raw = mac_from_ip_port(ip_address, udp_port)
    mac_colon = mac_colon_text(mac_raw)

    device_data = {
        "client_instance": instance,
        "client_address": address,
        "description": description,
        "firmware_revision": firmware_revision,
        "hardware_revision": hardware_revision,
        "application_software_version": application_software_version,
        "model_name": model_name,
        "object_identifier": object_identifier or str(instance),
        "object_name": object_name,
        "system_status": system_status,
        "vendor_identifier": vendor_identifier,
        "vendor_name": vendor_name,
        "serial_number": serial_number,
    }
    network_data = {
        "client_instance": instance,
        "client_address": address,
        "ip_address": ip_address,
        "ip_subnet_mask": ip_subnet_mask,
        "mac_address_raw": mac_colon,
    }
    online = any(
        value is not None
        for value in (
            object_name,
            model_name,
            vendor_name,
            firmware_revision,
            ip_address,
            mac_raw,
        )
    )
    return {
        "online": online,
        "has_device_object": True,
        "has_network_object": has_network_object,
        "device": device_data,
        "network": network_data,
        "network_port_instance": network_port_instance,
        "database_revision": database_revision,
        "name": client_display_name(instance, object_name),
    }


_POINT_COMMON_PROPERTIES = ("objectName", "description", "presentValue", "statusFlags")
_POINT_ANALOG_PROPERTIES = ("units", "minPresValue", "maxPresValue", "resolution")
_POINT_BINARY_PROPERTIES = ("activeText", "inactiveText")
_POINT_MULTI_STATE_PROPERTIES = ("stateText", "numberOfStates")
_POINT_COMMAND_PROPERTIES = ("priorityArray", "relinquishDefault")
# Properties read at import, per point type: those the standard defines for
# the type. priorityArray is optional for values and outputs; a device
# without it answers with an error, which makes the point non-commandable.
CLIENT_POINT_PROPERTIES: dict[str, tuple[str, ...]] = {
    "ai": _POINT_COMMON_PROPERTIES + _POINT_ANALOG_PROPERTIES,
    "ao": _POINT_COMMON_PROPERTIES + _POINT_ANALOG_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "av": _POINT_COMMON_PROPERTIES + _POINT_ANALOG_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "bi": _POINT_COMMON_PROPERTIES + _POINT_BINARY_PROPERTIES,
    "bo": _POINT_COMMON_PROPERTIES + _POINT_BINARY_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "bv": _POINT_COMMON_PROPERTIES + _POINT_BINARY_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "mi": _POINT_COMMON_PROPERTIES + _POINT_MULTI_STATE_PROPERTIES,
    "mo": _POINT_COMMON_PROPERTIES + _POINT_MULTI_STATE_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "mv": _POINT_COMMON_PROPERTIES + _POINT_MULTI_STATE_PROPERTIES + _POINT_COMMAND_PROPERTIES,
    "csv": _POINT_COMMON_PROPERTIES + _POINT_COMMAND_PROPERTIES,
}


# Objects per read of the import: a device that stops answering costs at
# most one batch, and the event loop gets a turn after each.
IMPORT_READ_BATCH = 200


class PartialPointRead(Exception):
    """The device stopped answering during the point read; ``payloads``
    holds the points read before."""

    def __init__(self, payloads: dict[str, dict[str, Any]]) -> None:
        super().__init__("point read stopped")
        self.payloads = payloads


async def _read_client_point_payloads(
    app: Any,
    address: str,
    client_instance: int,
    objects: list[tuple[str, int]],
) -> dict[str, dict[str, Any]]:
    """Read the import properties of point objects, many per request.

    Returns the payloads by point key; an object without a single answered
    property is left out (retried by the next import). Raises
    PartialPointRead when the device stops answering.
    """
    reader = device_reader(app, address)
    groups: dict[str, list[tuple[str, int]]] = {}
    for object_type, object_instance in objects:
        supported = _supported_point_type(object_type)
        if supported:
            groups.setdefault(supported[0], []).append((supported[1], int(object_instance)))
    payloads: dict[str, dict[str, Any]] = {}
    for type_slug, members in groups.items():
        for start in range(0, len(members), IMPORT_READ_BATCH):
            batch = members[start : start + IMPORT_READ_BATCH]
            try:
                result = await reader.read(
                    [ObjectIdentifier(member) for member in batch],
                    CLIENT_POINT_PROPERTIES[type_slug],
                )
            except (PeerSilentError, RequestDropped) as err:
                raise PartialPointRead(payloads) from err
            for canonical_type, object_instance in batch:
                values = result.values(ObjectIdentifier((canonical_type, object_instance)))
                if not values:
                    continue
                payload = _point_payload(
                    client_instance, address, type_slug, canonical_type, object_instance, values
                )
                payloads[payload["point_key"]] = payload
            await asyncio.sleep(0)
    return payloads


def _state_texts(value: Any) -> list[str] | None:
    """stateText as a list of texts; None if it was not read."""
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    if value is None or isinstance(value, str):
        return None
    try:
        return [str(item) for item in list(value)]
    except Exception:
        return None


def _fallback_object_name(object_type: Any, object_instance: Any) -> str:
    """Name of a point whose objectName was not read."""
    return f"{object_type} {_to_int(object_instance)}"


def _point_payload(
    client_instance: int,
    address: str,
    type_slug: str,
    canonical_type: str,
    object_instance: int,
    values: dict[str, Any],
) -> dict[str, Any]:
    state_text = _state_texts(values.get("stateText"))
    object_identifier = f"{canonical_type},{int(object_instance)}"
    point_key = f"{type_slug}_{int(object_instance)}"
    priority_array = parse_priority_array(values.get("priorityArray"))
    has_priority_array = priority_array is not None
    writable_from_ha = _point_is_writable(
        {
            "type_slug": type_slug,
            "has_priority_array": has_priority_array,
        }
    )
    return {
        "point_key": point_key,
        "client_instance": int(client_instance),
        "client_address": str(address),
        "object_type": canonical_type,
        "type_slug": type_slug,
        "object_instance": int(object_instance),
        "object_identifier": object_identifier,
        "object_name": _safe_text(values.get("objectName"))
        or _fallback_object_name(canonical_type, object_instance),
        "description": _safe_text(values.get("description")),
        "present_value": values.get("presentValue"),
        "unit": _safe_text(values.get("units")),
        "status_flags": parse_status_flag_names(values.get("statusFlags")),
        "min_pres_value": _limit_float(values.get("minPresValue")),
        "max_pres_value": _limit_float(values.get("maxPresValue")),
        "resolution": _limit_float(values.get("resolution")),
        "state_text": state_text,
        "number_of_states": _to_int(values.get("numberOfStates")),
        "active_text": _safe_text(values.get("activeText")),
        "inactive_text": _safe_text(values.get("inactiveText")),
        "has_priority_array": has_priority_array,
        "priority_array": priority_array,
        "relinquish_default": parse_priority_slot(values.get("relinquishDefault")),
        "writable_from_ha": writable_from_ha,
    }


def _hub_diagnostics(server: Any, merged: Dict[str, Any]) -> Dict[str, Any]:
    device_obj = getattr(server, "device_object", None) if server is not None else None
    network_obj = getattr(server, "network_port_object", None) if server is not None else None

    instance = _to_int(getattr(server, "instance", None)) if server is not None else _to_int(merged.get(CONF_INSTANCE))

    object_name = _safe_text(getattr(device_obj, "objectName", None))
    description = _safe_text(getattr(device_obj, "description", None))
    model_name = _safe_text(getattr(device_obj, "modelName", None))
    vendor_name = _safe_text(getattr(device_obj, "vendorName", None))
    vendor_identifier = _to_int(getattr(device_obj, "vendorIdentifier", None))

    firmware_revision = _safe_text(getattr(device_obj, "firmwareRevision", None))
    integration_version = _safe_text(getattr(device_obj, "applicationSoftwareVersion", None))
    hardware_revision = _safe_text(getattr(device_obj, "hardwareRevision", None))

    _, status_label = parse_device_status(getattr(device_obj, "systemStatus", None))
    system_status = status_label

    object_identifier = _object_identifier_instance_text(
        getattr(device_obj, "objectIdentifier", None),
        fallback=instance,
    )

    ip_address = ipv4_text(getattr(network_obj, "ipAddress", None))
    subnet_mask = ipv4_text(getattr(network_obj, "ipSubnetMask", None))
    udp_port = _to_int(getattr(network_obj, "bacnetIPUDPPort", None))

    mac_address_raw = mac_hex(getattr(network_obj, "macAddress", None))
    if not mac_address_raw:
        mac_address_raw = mac_from_ip_port(ip_address, udp_port)
    mac_colon = mac_colon_text(mac_address_raw)

    address = None

    return {
        "device_object_instance": instance,
        "object_identifier": object_identifier,
        "object_name": object_name,
        "description": description,
        "model_name": model_name,
        "vendor_identifier": vendor_identifier,
        "vendor_name": vendor_name,
        "system_status": system_status,
        "firmware_revision": firmware_revision,
        "integration_version": integration_version,
        "firmware": integration_version,
        "application_software_version": integration_version,
        "hardware_revision": hardware_revision,
        "address": address,
        "ip_address": ip_address,
        "ip_subnet_mask": subnet_mask,
        "subnet_mask": subnet_mask,
        "mac_address": mac_colon,
        "mac_address_raw": mac_colon,
    }


def _client_offline_payload(
    client_instance: int,
    client_address: str,
    network_port_instance_hint: int = 1,
) -> dict[str, Any]:
    instance = int(client_instance)
    address = str(client_address)
    return {
        "online": False,
        "has_device_object": True,
        "has_network_object": False,
        "device": {
            "client_instance": instance,
            "client_address": address,
            "object_identifier": str(instance),
        },
        "network": {
            "client_instance": instance,
            "client_address": address,
        },
        "network_port_instance": int(network_port_instance_hint or 1),
        "name": client_display_name(instance, None),
    }


async def _refresh_client_cache(
    hass: HomeAssistant,
    entry_id: str,
    client_id: str,
    client_instance: int,
    client_address: str,
    network_port_hints: dict[str, int],
    client_targets: dict[str, tuple[int, str]] | None = None,
    force: bool = False,
) -> None:
    cache = _client_cache_get(hass, entry_id, client_id)
    now = time.monotonic()
    last_refresh = float(cache.get("_last_refresh_ts") or 0.0)
    if not force and (now - last_refresh) < CLIENT_REFRESH_MIN_SECONDS:
        return

    lock = _client_lock_get(hass, entry_id, client_id)
    async with lock:
        cache = _client_cache_get(hass, entry_id, client_id)
        previous_device = dict(cache.get("device", {}) or {})
        previous_network = dict(cache.get("network", {}) or {})
        previous_name = _safe_text(cache.get("name"))
        now = time.monotonic()
        last_refresh = float(cache.get("_last_refresh_ts") or 0.0)
        if not force and (now - last_refresh) < CLIENT_REFRESH_MIN_SECONDS:
            return

        server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry_id)
        app = getattr(server, "app", None) if server is not None else None
        hint = int(network_port_hints.get(client_id, 1))
        resolved_address = str(client_address or "").strip()
        if app is not None:
            resolved_address = await _resolve_client_address(
                app=app,
                server=server,
                client_instance=int(client_instance),
                fallback_address=resolved_address,
            )
        data = _client_offline_payload(client_instance, resolved_address, hint)
        if app is not None:
            try:
                data = await _read_client_runtime(
                    app,
                    int(client_instance),
                    resolved_address,
                    network_port_instance_hint=hint,
                )
            except (ErrorRejectAbortNack, Exception):
                _LOGGER.debug(
                    "Client runtime read failed for %s (%s)",
                    client_instance,
                    resolved_address,
                    exc_info=True,
                )
                data = _client_offline_payload(client_instance, resolved_address, hint)
                if previous_device:
                    data["device"] = _merge_non_none(previous_device, dict(data.get("device", {}) or {}))
                if previous_network:
                    data["network"] = _merge_non_none(previous_network, dict(data.get("network", {}) or {}))
                if previous_name:
                    data["name"] = previous_name
                data["has_device_object"] = bool(
                    data.get("has_device_object")
                    or previous_device.get("object_identifier")
                )
                data["has_network_object"] = bool(
                    data.get("has_network_object")
                    or previous_network.get("ip_address")
                    or previous_network.get("ip_subnet_mask")
                    or previous_network.get("mac_address_raw")
                )
            else:
                if previous_device:
                    data["device"] = _merge_non_none(previous_device, dict(data.get("device", {}) or {}))
                if previous_network:
                    data["network"] = _merge_non_none(previous_network, dict(data.get("network", {}) or {}))
                if previous_name and not _safe_text(data.get("name")):
                    data["name"] = previous_name
                data["has_device_object"] = bool(
                    data.get("has_device_object")
                    or previous_device.get("object_identifier")
                )
                data["has_network_object"] = bool(
                    data.get("has_network_object")
                    or previous_network.get("ip_address")
                    or previous_network.get("ip_subnet_mask")
                    or previous_network.get("mac_address_raw")
                )

        network_port_hints[client_id] = int(data.get("network_port_instance") or hint or 1)
        if client_targets is not None:
            client_targets[client_id] = (
                int(client_instance),
                str(data.get("device", {}).get("client_address") or resolved_address),
            )
        data["_last_refresh_ts"] = now
        _client_cache_set(hass, entry_id, client_id, data)
    async_dispatcher_send(hass, _client_diag_signal(entry_id, client_id))

