from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import timedelta
from typing import Any, Callable, Dict, NamedTuple

from bacpypes3.apdu import (
    AbortPDU,
    ErrorRejectAbortNack,
    SubscribeCOVPropertyRequest,
    SubscribeCOVRequest,
)
from bacpypes3.basetypes import ErrorType, PropertyIdentifier, PropertyReference
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Boolean, Null, ObjectIdentifier
from bacpypes3.service.cov import SubscriptionContextManager
from homeassistant.components.sensor import SensorDeviceClass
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
    KEY_CLIENT_COV_SUBSCRIBE_SEM,
    KEY_CLIENT_COV_UNSUPPORTED,
    WRITE_PRIORITY_OPTIONS,
    client_display_name,
)
from .helpers.bacnet import device_instance_from_identifier as _device_instance_from_identifier
from .protocol.errors import FailureKind, classify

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
CLIENT_READ_TIMEOUT_SECONDS = 2.5
CLIENT_OBJECTLIST_SCAN_LIMIT = 16
CLIENT_OBJECTLIST_READ_TIMEOUT_SECONDS = 0.6
# Upper bound for reading a device's whole object list for the point import.
# bacpypes3 reads the array in one request and falls back to reading the
# elements (four at a time) when the device cannot segment the answer.
CLIENT_OBJECTLIST_TIMEOUT_SECONDS = 30.0
CLIENT_POINT_REFRESH_TIMEOUT_SECONDS = 6.0
# Only the first entries of a device's object list are imported as points.
CLIENT_POINT_SCAN_LIMIT = 128
CLIENT_REDISCOVERY_INTERVAL = timedelta(minutes=15)
CLIENT_REFRESH_MIN_SECONDS = 55.0
CLIENT_COV_LEASE_SECONDS = 600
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
# Cap concurrent SubscribeCOV requests per client device. Registration runs
# in background tasks (and lease renewals fire almost simultaneously), so
# without a cap a device with many points would see a burst of requests.
CLIENT_COV_SUBSCRIBE_MAX_PARALLEL = 4
# A device that announces itself with I-Am may have rebooted and lost its
# subscriptions; the hub then renews in place, at most this often per point.
CLIENT_COV_IAM_REFRESH_MIN_SECONDS = 30.0
# Upper bound for one SubscribeCOV / SubscribeCOVProperty / cancel request.
# bacpypes3 only gives up on a silent device after apduTimeout times
# (retries + 1), 12 s with its defaults, and resends the request meanwhile;
# the cap keeps a registration below that and also ends the wait for an
# answer that never reaches the request.
CLIENT_COV_REQUEST_TIMEOUT_SECONDS = 10.0
# A write waits until bacpypes3 ends its transaction. bacpypes3 resends an
# unanswered request every apduTimeout until numberOfApduRetries are used up;
# a hub that reported the failure earlier could see that write reach the
# device after a newer one. The margin only ends a wait that bacpypes3 never
# resolves.
CLIENT_WRITE_WATCHDOG_MARGIN_SECONDS = 5.0

# Delay before reading back presentValue after a write/relinquish. A write
# below the highest active priority slot does not change presentValue and
# COV stays silent when nothing changed, so the cache must be verified.
CLIENT_WRITE_READBACK_DELAY_SECONDS = 1.0

# Poll interval for priorityArray/relinquishDefault on commandable points
# whose device declines SubscribeCOVProperty for priorityArray: object-wide
# COV does not carry it, so external writes that leave presentValue
# unchanged are only visible through polling.
CLIENT_PRIORITY_POLL_INTERVAL = timedelta(seconds=30)

CLIENT_DIAGNOSTIC_FIELDS: list[tuple[str, str]] = list(HUB_DIAGNOSTIC_FIELDS)
NETWORK_DIAGNOSTIC_KEYS = {"ip_address", "ip_subnet_mask", "mac_address_raw"}
CLIENT_POINT_SUPPORTED_TYPES: dict[str, tuple[str, str]] = {
    "analoginput": ("ai", "analog-input"),
    "analogoutput": ("ao", "analog-output"),
    "analogvalue": ("av", "analog-value"),
    "binaryinput": ("bi", "binary-input"),
    "binaryoutput": ("bo", "binary-output"),
    "binaryvalue": ("bv", "binary-value"),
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


def _status_flags_names(raw: Any) -> list[str] | None:
    """Active BACnet status flag names, e.g. ["fault", "out-of-service"].

    ``str(StatusFlags)`` is a semicolon list of the active names and is empty
    when no flag is set; an empty list therefore means "all clear", None
    means "not read". A StatusFlags object must not be iterated directly:
    that yields the raw bits.
    """
    if raw is None:
        return None
    if type(raw) in (list, tuple):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [name.strip() for name in str(raw).split(";") if name.strip()]


def _parse_status_flags(raw: Any) -> dict[str, bool] | None:
    names = _status_flags_names(raw)
    if names is None:
        return None
    return {
        "in_alarm": "in-alarm" in names,
        "fault": "fault" in names,
        "overridden": "overridden" in names,
        "out_of_service": "out-of-service" in names,
    }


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


def _normalize_system_status(value: Any) -> tuple[int | None, str | None]:
    labels = {
        0: "operational",
        1: "operational_read_only",
        2: "download_required",
        3: "download_in_progress",
        4: "non_operational",
        5: "backup_in_progress",
    }
    if value is None:
        return None, None

    for raw in (getattr(value, "value", None), value):
        try:
            code = int(raw)  # type: ignore[arg-type]
            if code in labels:
                return code, labels[code]
        except Exception:
            pass

    text = str(value).strip()
    if not text:
        return None, None
    norm = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")

    m = re.search(r"(?<!\d)(\d+)(?!\d)", text)
    if m:
        code = _to_int(m.group(1))
        if code is not None and code in labels:
            return code, labels[code]

    aliases = {
        "operational": 0,
        "operational_read_only": 1,
        "operational_readonly": 1,
        "download_required": 2,
        "download_in_progress": 3,
        "non_operational": 4,
        "backup_in_progress": 5,
    }
    for token, code in aliases.items():
        if token in norm:
            return code, labels[code]

    return None, None


def _mac_hex(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex().upper()
    text = str(value).strip()
    if not text:
        return None
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", text)
    if len(hex_only) >= 12 and len(hex_only) % 2 == 0:
        return hex_only.upper()
    return None


def _mac_colon(value: Any) -> str | None:
    hex_text = _mac_hex(value)
    if not hex_text:
        return None
    return ":".join(hex_text[idx:idx + 2] for idx in range(0, len(hex_text), 2))


def _bacnet_mac_from_ip_port(ip_address: Any, udp_port: Any) -> str | None:
    ip = str(ip_address or "").strip()
    port = _to_int(udp_port)
    parts = ip.split(".")
    if len(parts) != 4 or port is None or port < 0 or port > 65535:
        return None
    try:
        octets = [int(part) for part in parts]
    except Exception:
        return None
    if any(octet < 0 or octet > 255 for octet in octets):
        return None
    return "".join(f"{octet:02X}" for octet in octets) + f"{port:04X}"


def _to_ipv4_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) == 4:
            return ".".join(str(octet) for octet in raw)
        return None
    try:
        raw = bytes(value)
        if len(raw) == 4:
            return ".".join(str(octet) for octet in raw)
    except Exception:
        pass
    text = str(value).strip()
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", text):
        return text
    return None


def _client_id(instance: int) -> str:
    return f"client_{int(instance)}"


def _client_diag_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_diag_{entry_id}_{client_id}"


def _hub_diag_signal(entry_id: str) -> str:
    return f"{DOMAIN}_hub_diag_{entry_id}"


def _client_points_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_points_{entry_id}_{client_id}"


def _entry_points_signal(entry_id: str) -> str:
    return f"{DOMAIN}_entry_points_{entry_id}"


def _client_cov_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_cov_{entry_id}_{client_id}"


def _client_rescan_signal(entry_id: str) -> str:
    return f"{DOMAIN}_client_rescan_{entry_id}"


def _client_cov_subscribe_semaphore(
    hass: HomeAssistant, entry_id: str, client_id: str
) -> asyncio.Semaphore:
    """Return the per-client semaphore limiting concurrent SubscribeCOV calls."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(KEY_CLIENT_COV_SUBSCRIBE_SEM, {})
    per_entry = store.setdefault(entry_id, {})
    sem = per_entry.get(client_id)
    if sem is None:
        sem = asyncio.Semaphore(CLIENT_COV_SUBSCRIBE_MAX_PARALLEL)
        per_entry[client_id] = sem
    return sem


def _diag_field_slug(key: str) -> str:
    text = str(key or "").strip().lower()
    if text == "mac_address_raw":
        return "mac_address"
    return re.sub(r"[^a-z0-9_]+", "_", text).strip("_") or "value"


def _doi_entity_id(instance: int | str | None, field_key: str, *, network: bool) -> str:
    inst = _to_int(instance)
    if inst is None:
        inst = 0
    prefix = "net_" if network else ""
    return f"sensor.bacnet_doi_{int(inst)}_{prefix}{_diag_field_slug(field_key)}"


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


async def _cov_request(app: Any, request: Any, timeout: float | None = None) -> Any:
    """Send a confirmed COV request with an upper bound on the wait.

    Raises ``TimeoutError`` when the device does not answer in time; the
    pending bacpypes3 request is cancelled and dropped from its queue.
    """
    if timeout is None:
        timeout = CLIENT_COV_REQUEST_TIMEOUT_SECONDS
    return await asyncio.wait_for(app.request(request), timeout=timeout)


async def _cov_cancel_request(app: Any, request: Any) -> ErrorRejectAbortNack | None:
    """Send a COV cancellation; returns the device's error instead of raising.

    bacpypes3 raises an Error/Reject/Abort answer (a BaseException), which
    would escape the entity's teardown; a device that no longer knows the
    object answers unknown-object here.
    """
    try:
        response = await _cov_request(app, request)
    except ErrorRejectAbortNack as err:
        return err
    if isinstance(response, ErrorRejectAbortNack):
        return response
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


def _hub_device_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Registry id of the hub device that represents this config entry."""
    cached = _hub_device_ids(hass).get(entry_id)
    if cached:
        return cached
    try:
        registry = dr.async_get(hass)
    except Exception:
        return None
    identifier = (DOMAIN, entry_id)
    lookup = getattr(registry, "async_get_device_by_identifier", None)
    if lookup is not None:
        device = lookup(identifier, entry_id)
    else:
        device = registry.async_get_device(identifiers={identifier})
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


def _client_points_set(
    hass: HomeAssistant,
    entry_id: str,
    client_id: str,
    payload: dict[str, dict[str, Any]],
) -> None:
    cache = _client_points_get(hass, entry_id, client_id)
    cache.update(payload or {})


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


def _object_identifier_instance(value: Any, object_type: str) -> int | None:
    if isinstance(value, tuple) and len(value) == 2:
        obj_type, inst = value
        if str(obj_type).replace("-", "").lower() == object_type.replace("-", "").lower():
            return _to_int(inst)
    text = str(value or "").strip()
    m = re.search(rf"{object_type}[:\s,]+(\d+)$", text, flags=re.IGNORECASE)
    if m:
        return _to_int(m.group(1))
    return None


def _normalize_object_type_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _supported_point_type(value: Any) -> tuple[str, str] | None:
    if isinstance(value, tuple) and len(value) == 2:
        return _supported_point_type(value[0])
    raw = str(value or "").strip()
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


def _parse_object_list_item(value: Any) -> tuple[str, int] | None:
    if isinstance(value, tuple) and len(value) == 2:
        inst = _to_int(value[1])
        if inst is not None:
            return str(value[0]), int(inst)

    object_type = (
        getattr(value, "objectType", None)
        or getattr(value, "object_type", None)
        or getattr(value, "type", None)
    )
    object_instance = (
        getattr(value, "instance", None)
        or getattr(value, "objectInstance", None)
        or getattr(value, "object_instance", None)
        or getattr(value, "instanceNumber", None)
    )
    inst = _to_int(object_instance)
    if object_type is not None and inst is not None:
        return str(object_type), int(inst)

    text = str(value or "").strip()
    if not text:
        return None

    m = re.search(r"([A-Za-z0-9_\- ]+)\s*[:,]\s*(\d+)\s*$", text)
    if m:
        return m.group(1), int(m.group(2))
    m = re.search(r"([A-Za-z0-9_\- ]+)\s+(\d+)\s*$", text)
    if m:
        return m.group(1), int(m.group(2))
    return None


def _object_identifier_compact(value: Any, fallback_type: str, fallback_instance: int) -> str:
    if isinstance(value, tuple) and len(value) == 2:
        return f"{value[0]},{int(value[1])}"
    text = str(value or "").strip()
    return text or f"{fallback_type},{int(fallback_instance)}"


def _normalize_bacnet_unit(value: Any) -> str | None:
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


def _sensor_device_class_from_unit(unit: str | None) -> SensorDeviceClass | None:
    normalized = _normalize_bacnet_unit(unit)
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

    if type_slug == "mv":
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


def _property_slug(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "." in text:
        text = text.split(".")[-1]
    return re.sub(r"[^a-z0-9]+", "", text)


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


def _normalize_priority_slot(value: Any) -> Any:
    """Normalize a priorityArray slot (or relinquishDefault) to a plain scalar.

    Returns None for an empty slot. bacpypes3 PriorityValue is a Choice whose
    null choice yields an empty tuple, so presence must be tested with
    ``is not None`` instead of truthiness.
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


def _normalize_priority_array(raw: Any) -> list[Any] | None:
    """Normalize a priorityArray into a list of exactly 16 slots (None = free)."""
    if raw is None:
        return None
    try:
        slots = [_normalize_priority_slot(item) for item in raw]
    except TypeError:
        return None
    slots = slots[:16]
    slots.extend([None] * (16 - len(slots)))
    return slots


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
    if type_slug == "mv":
        texts = point.get("state_text")
        if isinstance(texts, (list, tuple)):
            normalized = [str(item).strip().lower() for item in texts]
            if str(value).strip().lower() in normalized:
                return normalized.index(str(value).strip().lower()) + 1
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
    flags = _parse_status_flags(point.get("status_flags"))
    return {"status_flags": flags} if flags is not None else {}


def _point_state_attributes(point: dict[str, Any]) -> dict[str, Any]:
    """All state attributes of a client point entity.

    Priority attributes stay limited to writable points with a priorityArray;
    the bundled tile feature keys on the presence of ``priority_array``.
    """
    attrs = _point_status_attributes(point)
    if _point_is_writable(point):
        attrs.update(_point_extra_attributes(point))
    return attrs


def _point_is_writable(point: dict[str, Any]) -> bool:
    type_slug = str(point.get("type_slug") or "").strip().lower()
    if type_slug in {"av", "bv", "mv", "csv"}:
        return True
    if type_slug in {"ao", "bo"}:
        return _point_has_priority_array(point)
    return False


def _point_is_commandable(point: dict[str, Any]) -> bool:
    """Commandable per BACnet: object exposes a priority array we can write to."""
    type_slug = str(point.get("type_slug") or "").strip().lower()
    return type_slug in {"ao", "bo", "av", "bv", "mv"} and _point_has_priority_array(point)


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


def _point_platform(point: dict[str, Any]) -> str:
    type_slug = str(point.get("type_slug") or "").strip().lower()
    if type_slug == "csv":
        return "text"
    if type_slug in {"ai"}:
        return "sensor"
    if type_slug == "bi":
        return "binary_sensor"
    if type_slug == "mv":
        return "select" if _point_is_writable(point) else "sensor"
    if type_slug in {"av", "ao"}:
        return "number" if _point_is_writable(point) else "sensor"
    if type_slug in {"bv", "bo"}:
        return "switch" if _point_is_writable(point) else "binary_sensor"
    return "sensor"


_LOGGER = logging.getLogger(__name__)


def _merge_non_none(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    merged = dict(previous or {})
    for key, value in dict(current or {}).items():
        if value is not None:
            merged[key] = value
        elif key not in merged:
            merged[key] = None
    return merged


async def _read_remote_property(
    app: Any,
    address: str,
    objid: str,
    prop: str,
    array_index: int | None = None,
    timeout: float = CLIENT_READ_TIMEOUT_SECONDS,
) -> Any:
    return await asyncio.wait_for(
        app.read_property(address, objid, prop, array_index=array_index),
        timeout=timeout,
    )


def _property_identifier_name(value: Any) -> str:
    """Name of a bacpypes3 PropertyIdentifier (its str() is the number)."""
    name = getattr(value, "attr", None)
    if name:
        return str(name)
    try:
        name = getattr(PropertyIdentifier(value), "attr", None)
    except Exception:
        name = None
    return str(name or value)


def _map_rpm_result(raw: Any, properties: list[str]) -> dict[str, Any] | None:
    """Map a ReadPropertyMultiple result onto the requested property names.

    bacpypes3 returns ``[(objid, propid, index, value), ...]`` with an
    ``ErrorType`` as value for properties the device does not have; a dict
    (test fakes, other wrappers) is accepted as is. Returns None when the
    result has neither shape.
    """
    if isinstance(raw, dict):
        return {prop: raw.get(prop) for prop in properties if prop in raw}
    if not isinstance(raw, (list, tuple)):
        return None
    by_slug = {_property_slug(prop): prop for prop in properties}
    mapped: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 4:
            continue
        prop = by_slug.get(_property_slug(_property_identifier_name(item[1])))
        if prop is None:
            continue
        value = item[3]
        mapped[prop] = None if isinstance(value, ErrorType) else value
    return mapped


async def _read_remote_properties(
    app: Any,
    address: str,
    objid: str,
    properties: list[str],
    timeout: float = CLIENT_POINT_REFRESH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    unique_props: list[str] = []
    seen: set[str] = set()
    for prop in properties:
        key = str(prop).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        unique_props.append(key)

    rpm = getattr(app, "read_property_multiple", None)
    if callable(rpm):
        # bacpypes3 takes a flat list: object identifier, its property list,
        # next object identifier, ...
        try:
            raw = await asyncio.wait_for(rpm(address, [objid, unique_props]), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except BaseException:
            raw = None
        mapped = _map_rpm_result(raw, unique_props)
        if mapped is not None:
            result.update(mapped)
            if all(prop in result for prop in unique_props):
                return result

    for prop in unique_props:
        if prop in result:
            continue
        try:
            result[prop] = await _read_remote_property(
                app,
                address,
                objid,
                prop,
                timeout=CLIENT_READ_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except BaseException:
            result[prop] = None
    return result


async def _read_remote_property_any_objid(
    app: Any,
    address: str,
    objids: list[str],
    prop: str,
) -> Any:
    last_err: BaseException | None = None
    for objid in objids:
        try:
            return await _read_remote_property(app, address, objid, prop)
        except asyncio.CancelledError:
            raise
        except BaseException as err:
            last_err = err
            continue
    if last_err:
        raise last_err
    return None


# write_property returns (does not raise) these when it cannot encode the
# value: bacpypes3 knows no class for the object type or no type for the
# property.
_WRITE_NOT_ENCODABLE = ("-no object class-", "-no property type-")

# English messages of the "exceptions" translations (kept equal to en.json by
# a test). str() of an error without a message needs a running Home
# Assistant; the frontend shows the translation either way.
_WRITE_FAILURE_MESSAGES = {
    "write_rejected": "{target}: the device rejected the write ({reason})",
    "write_no_answer": "{target}: the device did not answer the write",
    "write_not_encodable": "{target}: the value cannot be encoded for this object ({reason})",
}


def _write_failure(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        _WRITE_FAILURE_MESSAGES[key].format(**placeholders),
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def _transaction_seconds(app: Any) -> float:
    """How long bacpypes3 keeps sending one confirmed request: apduTimeout
    times (numberOfApduRetries + 1), read from the hub's device object as
    bacpypes3's client state machine does."""
    device = getattr(app, "device_object", None)
    apdu_timeout_ms = getattr(device, "apduTimeout", None)
    retries = getattr(device, "numberOfApduRetries", None)
    if apdu_timeout_ms is None:
        apdu_timeout_ms = 3000  # bacpypes3's default
    if retries is None:
        retries = 3  # bacpypes3's default
    return int(apdu_timeout_ms) / 1000 * (int(retries) + 1)


async def _write_client_point_property(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    prop: str,
    value: Any,
    *,
    priority: int | None = None,
    timeout: float | None = None,
) -> None:
    """Write one property of a client point with exactly one WriteProperty.

    The hub never repeats a write, not even after a timeout: the device may
    have executed it. Retransmissions of the same request within one
    transaction are bacpypes3's own (APDU retries), and the hub waits for
    the transaction to end before it reports a missing answer. Failures are
    raised as HomeAssistantError.
    """
    objid = f"{object_type},{int(object_instance)}"
    target = f"{objid} {prop}"
    if timeout is None:
        timeout = _transaction_seconds(app) + CLIENT_WRITE_WATCHDOG_MARGIN_SECONDS
    try:
        result = await asyncio.wait_for(
            app.write_property(address, objid, prop, value, priority=priority),
            timeout=timeout,
        )
    except (ErrorRejectAbortNack, TimeoutError) as err:
        if classify(err) is FailureKind.NO_ANSWER:
            failure = _write_failure("write_no_answer", target=target)
        else:
            failure = _write_failure("write_rejected", target=target, reason=str(err))
        _LOGGER.warning("BACnet write failed: %s", failure)
        _LOGGER.debug("Failed write of %s went to %s", target, address)
        raise failure from err
    except (ValueError, TypeError) as err:
        # bacpypes3 casts the value to the property's datatype before sending;
        # its message quotes the value, so it stays on debug level and out of
        # the error, which automations and scripts log.
        failure = _write_failure(
            "write_not_encodable", target=target, reason="not of the property's datatype"
        )
        _LOGGER.warning("BACnet write failed: %s", failure)
        _LOGGER.debug("Encoding the write of %s failed: %s", target, err)
        raise failure from err
    if isinstance(result, str) and result in _WRITE_NOT_ENCODABLE:
        failure = _write_failure("write_not_encodable", target=target, reason=result)
        _LOGGER.warning("BACnet write failed: %s", failure)
        raise failure


async def _write_client_point_present_value(
    app: Any,
    address: str,
    object_type: str,
    object_instance: int,
    value: Any,
    *,
    priority: int | None = None,
    timeout: float | None = None,
) -> None:
    await _write_client_point_property(
        app,
        address,
        object_type,
        object_instance,
        "presentValue",
        value,
        priority=priority,
        timeout=timeout,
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
    objid = f"{str(object_type)},{int(object_instance)}"
    values = await _read_remote_properties(
        app, address, objid, ["presentValue", "priorityArray", "relinquishDefault"]
    )
    # Failed reads come back as None; never clobber the cache with them.
    updates: dict[str, Any] = {}
    if values.get("presentValue") is not None:
        updates["present_value"] = values["presentValue"]
    priority_array = _normalize_priority_array(values.get("priorityArray"))
    if priority_array is not None:
        updates["priority_array"] = priority_array
    relinquish_default = _normalize_priority_slot(values.get("relinquishDefault"))
    if relinquish_default is not None:
        updates["relinquish_default"] = relinquish_default
    return updates


def _status_updates_from_values(values: dict[str, Any]) -> dict[str, Any]:
    """Cache updates for statusFlags and presentValue; failed reads (None)
    are skipped."""
    updates: dict[str, Any] = {}
    status_flags = _status_flags_names(values.get("statusFlags"))
    if status_flags is not None:
        updates["status_flags"] = status_flags
    if values.get("presentValue") is not None:
        updates["present_value"] = values["presentValue"]
    return updates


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
    objid = f"{str(object_type)},{int(object_instance)}"
    values = await _read_remote_properties(
        app, address, objid, ["statusFlags", "presentValue"]
    )
    return _status_updates_from_values(values)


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
    notifications by the full triple. Renewal (``refresh_subscription``) and
    value decoding (``get_value``) are inherited from bacpypes3.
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
        # The subscribe request goes out before the context is registered;
        # on failure nothing is left behind (no handle, no registry entry).
        await self.refresh_subscription()
        registry[self.registry_key] = self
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
        response = await _cov_request(self.app, request)
        if isinstance(response, ErrorRejectAbortNack):
            raise response

    async def __aexit__(self, *exc_details: Any) -> ErrorRejectAbortNack | None:
        """Cancel the subscription; returns the device's error response, if any."""
        if self.refresh_subscription_handle:
            self.refresh_subscription_handle.cancel()
            self.refresh_subscription_handle = None
        registry = _hub_cov_registry(self.app)
        if registry is not None and registry.get(self.registry_key) is self:
            del registry[self.registry_key]
        first_error: ErrorRejectAbortNack | None = None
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
        response = await _cov_request(self.app, request)
        if isinstance(response, ErrorRejectAbortNack):
            raise response

    async def __aexit__(self, *exc_details: Any) -> ErrorRejectAbortNack | None:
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
    except asyncio.CancelledError:
        raise
    except BaseException as err:  # ErrorRejectAbortNack is a BaseException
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
        except asyncio.CancelledError:
            raise
        except ErrorRejectAbortNack as err:
            last_err = err
            if confirmed:
                _LOGGER.debug(
                    "Device %s rejected confirmed COV for %s (%s); retrying unconfirmed",
                    address,
                    object_identifier,
                    err,
                )
                continue
            break
        except BaseException as err:
            last_err = err
            break

    return None, last_err


async def _async_refresh_cov_subscription(context: Any) -> None:
    """Renew a subscription in place (same process id and monitored object).

    bacpypes3 arms its own refresh timer after every successful request
    without cancelling the previous one and never reports a failed refresh.
    The hub owns the schedule instead: both the old and the newly armed
    handle are cancelled here. Raises ErrorRejectAbortNack (or the request's
    timeout error) when the device declines the renewal.
    """
    handle = getattr(context, "refresh_subscription_handle", None)
    if handle is not None:
        handle.cancel()
        context.refresh_subscription_handle = None
    await context.refresh_subscription()
    handle = getattr(context, "refresh_subscription_handle", None)
    if handle is not None:
        handle.cancel()
        context.refresh_subscription_handle = None
    for property_subscription in list(getattr(context, "property_subscriptions", ())):
        await property_subscription.refresh_subscription()


async def _read_object_list_elements(
    app: Any, address: str, device_obj: str
) -> tuple[list[Any], int]:
    """The first CLIENT_POINT_SCAN_LIMIT object-list entries, one read each,
    and the length of the whole list.

    Any element that cannot be read is raised instead of being skipped.
    """

    async def _element(index: int) -> Any:
        value = await _read_remote_property(
            app, address, device_obj, "objectList", array_index=index
        )
        # bacpypes3's read_property may return an Error/Reject/Abort
        if isinstance(value, ErrorRejectAbortNack):
            raise value
        return value

    length = _to_int(await _element(0))
    if length is None or length < 0:
        raise ValueError(f"{device_obj} reports no object-list length")
    entries = [await _element(index) for index in range(1, min(length, CLIENT_POINT_SCAN_LIMIT) + 1)]
    return entries, length


class ClientObjectList(NamedTuple):
    """Supported point objects among the first CLIENT_POINT_SCAN_LIMIT
    entries of a device's object list, in device order."""

    points: list[tuple[str, int]]
    # True when the device's whole object list was within the scan limit:
    # only then does an imported point missing from it prove anything.
    complete: bool


async def _read_client_object_list(
    app: Any,
    address: str,
    client_instance: int,
) -> ClientObjectList:
    """Read a device's object list for the point import.

    A failed read is raised: the importer flags imported points that a
    complete list lacks as missing.
    """
    device_obj = f"device,{int(client_instance)}"
    try:
        raw_list = list(
            await asyncio.wait_for(
                app.read_object_list(address, device_obj),
                timeout=CLIENT_OBJECTLIST_TIMEOUT_SECONDS,
            )
        )
        total = len(raw_list)
    except ErrorRejectAbortNack as err:
        # bacpypes3 falls back to element reads only for the Abort reasons
        # the standard prescribes (segmentation not supported, buffer
        # overflow). Some devices refuse the whole array with an Error or a
        # Reject instead; an Abort such as no-response means the device is
        # not answering at all, so it is raised.
        if isinstance(err, AbortPDU):
            raise
        _LOGGER.debug(
            "Object list of %s (%s) refused as a whole (%s); reading it element by element",
            device_obj,
            address,
            err,
        )
        raw_list, total = await asyncio.wait_for(
            _read_object_list_elements(app, address, device_obj),
            timeout=CLIENT_OBJECTLIST_TIMEOUT_SECONDS,
        )
    object_list: list[tuple[str, int]] = []
    for item in raw_list[:CLIENT_POINT_SCAN_LIMIT]:
        parsed = _parse_object_list_item(item)
        if parsed is None:
            continue
        item_type, inst = parsed
        type_info = _supported_point_type(item_type)
        if not type_info or inst is None:
            continue
        canonical_type = type_info[1]
        object_list.append((canonical_type, int(inst)))
    return ClientObjectList(object_list, complete=total <= CLIENT_POINT_SCAN_LIMIT)


async def _discover_remote_clients(server: Any) -> list[tuple[int, str]]:
    app = getattr(server, "app", None)
    if app is None:
        _LOGGER.debug("Client discovery skipped: BACnet app not available")
        return []

    responses: list[Any] = []

    async def _who_is_attempt(label: str, **kwargs: Any) -> list[Any]:
        try:
            result = list(await app.who_is(**kwargs) or [])
            _LOGGER.debug("Client discovery %s returned %d responses", label, len(result))
            return result
        except Exception:
            _LOGGER.debug("Client discovery %s failed", label, exc_info=True)
            return []

    # Keep discovery simple and deterministic:
    # 1) default BACpypes who_is()
    # 2) explicit global broadcast (*:*)
    responses.extend(
        await _who_is_attempt(
            "default",
            timeout=CLIENT_DISCOVERY_TIMEOUT_SECONDS,
        )
    )

    if not responses:
        responses.extend(
            await _who_is_attempt(
                "global-broadcast(*:*)",
                address=Address("*:*"),
                timeout=CLIENT_DISCOVERY_TIMEOUT_SECONDS + 2.0,
            )
        )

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


async def _read_client_runtime(
    app: Any,
    client_instance: int,
    client_address: str,
    network_port_instance_hint: int = 1,
) -> dict[str, Any]:
    instance = int(client_instance)
    address = str(client_address)
    network_port_instance = max(1, int(network_port_instance_hint or 1))
    device_obj = f"device,{instance}"

    async def read_device(prop: str) -> Any:
        try:
            return await _read_remote_property(app, address, device_obj, prop)
        except asyncio.CancelledError:
            raise
        except BaseException:
            return None

    async def read_network(prop: str, inst: int) -> Any:
        try:
            return await _read_remote_property_any_objid(
                app,
                address,
                [f"network-port,{inst}", f"networkPort,{inst}"],
                prop,
            )
        except asyncio.CancelledError:
            raise
        except BaseException:
            return None

    probe_object_name = _safe_text(await read_device("objectName"))
    if probe_object_name is None:
        probe_object_identifier = _object_identifier_text(await read_device("objectIdentifier"))
        if probe_object_identifier is None:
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

    object_name = probe_object_name or _safe_text(await read_device("objectName"))
    description = _safe_text(await read_device("description"))
    model_name = _safe_text(await read_device("modelName"))
    vendor_name = _safe_text(await read_device("vendorName"))
    vendor_identifier = _to_int(await read_device("vendorIdentifier"))
    firmware_revision = _safe_text(await read_device("firmwareRevision"))
    hardware_revision = _safe_text(await read_device("hardwareRevision"))
    application_software_version = _safe_text(await read_device("applicationSoftwareVersion"))
    serial_number = _safe_text(await read_device("serialNumber"))
    object_identifier = _object_identifier_instance_text(
        await read_device("objectIdentifier"),
        fallback=instance,
    )
    raw_system_status = await read_device("systemStatus")
    _, system_status = _normalize_system_status(raw_system_status)

    net_object_identifier = await read_network("objectIdentifier", network_port_instance)
    if net_object_identifier is None and network_port_instance == 1:
        try:
            list_len = _to_int(
                await _read_remote_property(
                    app,
                    address,
                    device_obj,
                    "objectList",
                    array_index=0,
                    timeout=CLIENT_OBJECTLIST_READ_TIMEOUT_SECONDS,
                )
            )
            if list_len and list_len > 0:
                for idx in range(1, min(list_len, CLIENT_OBJECTLIST_SCAN_LIMIT) + 1):
                    oid = await _read_remote_property(
                        app,
                        address,
                        device_obj,
                        "objectList",
                        array_index=idx,
                        timeout=CLIENT_OBJECTLIST_READ_TIMEOUT_SECONDS,
                    )
                    inst = _object_identifier_instance(oid, "network-port")
                    if inst is not None:
                        network_port_instance = int(inst)
                        break
        except asyncio.CancelledError:
            raise
        except BaseException:
            pass
        net_object_identifier = await read_network("objectIdentifier", network_port_instance)
    has_network_object = net_object_identifier is not None

    ip_address_raw = await read_network("ipAddress", network_port_instance)
    ip_subnet_mask_raw = await read_network("ipSubnetMask", network_port_instance)
    udp_port = _to_int(await read_network("bacnetIPUDPPort", network_port_instance))
    mac_raw = _mac_hex(await read_network("macAddress", network_port_instance))

    ip_address = _to_ipv4_text(ip_address_raw) or _safe_text(ip_address_raw)
    ip_subnet_mask = _to_ipv4_text(ip_subnet_mask_raw) or _safe_text(ip_subnet_mask_raw)
    if not mac_raw:
        mac_raw = _bacnet_mac_from_ip_port(ip_address, udp_port)
    mac_colon = _mac_colon(mac_raw)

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
        "name": client_display_name(instance, object_name),
    }


async def _read_client_point_payload(
    app: Any,
    address: str,
    client_instance: int,
    object_type: str,
    object_instance: int,
) -> dict[str, Any]:
    supported = _supported_point_type(object_type)
    if not supported:
        return {}
    type_slug, canonical_type = supported
    objid = f"{canonical_type},{int(object_instance)}"
    props = [
        "objectIdentifier",
        "objectName",
        "description",
        "presentValue",
        "units",
        "statusFlags",
        "stateText",
        "numberOfStates",
        "activeText",
        "inactiveText",
        "priorityArray",
        "relinquishDefault",
    ]
    if type_slug in {"ai", "ao", "av"}:
        props.extend(["minPresValue", "maxPresValue", "resolution"])
    values = await _read_remote_properties(app, address, objid, props)
    state_text_value = values.get("stateText")
    state_text: list[str] | None = None
    if isinstance(state_text_value, (list, tuple)):
        state_text = [str(item) for item in state_text_value]
    elif state_text_value is not None and not isinstance(state_text_value, str):
        try:
            state_text = [str(item) for item in list(state_text_value)]
        except Exception:
            state_text = None
    object_identifier_raw = values.get("objectIdentifier")
    object_identifier = _object_identifier_compact(
        object_identifier_raw,
        canonical_type,
        int(object_instance),
    )
    point_key = f"{type_slug}_{int(object_instance)}"
    priority_array = _normalize_priority_array(values.get("priorityArray"))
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
        "object_name": _safe_text(values.get("objectName")) or f"{canonical_type} {int(object_instance)}",
        "description": _safe_text(values.get("description")),
        "present_value": values.get("presentValue"),
        "unit": _normalize_bacnet_unit(values.get("units")),
        "status_flags": _status_flags_names(values.get("statusFlags")),
        "min_pres_value": _to_float(values.get("minPresValue")),
        "max_pres_value": _to_float(values.get("maxPresValue")),
        "resolution": _to_float(values.get("resolution")),
        "state_text": state_text,
        "number_of_states": _to_int(values.get("numberOfStates")),
        "active_text": _safe_text(values.get("activeText")),
        "inactive_text": _safe_text(values.get("inactiveText")),
        "has_priority_array": has_priority_array,
        "priority_array": priority_array,
        "relinquish_default": _normalize_priority_slot(values.get("relinquishDefault")),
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

    _, status_label = _normalize_system_status(getattr(device_obj, "systemStatus", None))
    system_status = status_label

    object_identifier = _object_identifier_instance_text(
        getattr(device_obj, "objectIdentifier", None),
        fallback=instance,
    )

    ip_address = _to_ipv4_text(getattr(network_obj, "ipAddress", None))
    subnet_mask = _to_ipv4_text(getattr(network_obj, "ipSubnetMask", None))
    udp_port = _to_int(getattr(network_obj, "bacnetIPUDPPort", None))

    mac_address_raw = _mac_hex(getattr(network_obj, "macAddress", None))
    if not mac_address_raw:
        mac_address_raw = _bacnet_mac_from_ip_port(ip_address, udp_port)
    mac_colon = _mac_colon(mac_address_raw)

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
            except asyncio.CancelledError:
                raise
            except BaseException:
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

