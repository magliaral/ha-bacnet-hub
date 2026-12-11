"""Diagnostics download: network mode, request throttle, reader, poller and
metadata runs and alarm queries per device, update state and settings per
point.

Addresses stay out: devices appear under their client id (device instance),
the throttle of a destination that is no known device under a counter.
"""

from __future__ import annotations

from typing import Any

from bacpypes3.pdu import Address
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .client_runtime import (
    _client_cache_get,
    _client_cov_unsupported,
    _entry_client_points,
    _point_platform,
)
from .client_updates import ClientPointUpdates, entry_client_updates
from .const import (
    DOMAIN,
    KEY_CLIENT_POINT_ENTITIES,
    POINT_MISSING_KEY,
    POINT_UNAVAILABLE_KEY,
    POINT_UNAVAILABLE_REASON_KEY,
)
from .alarms import alarm_monitor
from .metadata import metadata_sync
from .point_overrides import point_overrides
from .protocol.poller import Stream


def _device_keys(points_by_client: dict[str, dict[str, dict[str, Any]]]) -> dict[str, str]:
    """Address text -> client id, from the imported points."""
    keys: dict[str, str] = {}
    for client_id, points in points_by_client.items():
        for point in points.values():
            address = str((point or {}).get("client_address") or "").strip()
            if address:
                keys.setdefault(address, str(client_id))
    return keys


def _throttle(hass: HomeAssistant, entry_id: str, device_keys: dict[str, str]) -> dict[str, Any]:
    server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry_id)
    throttle = getattr(getattr(server, "app", None), "throttle", None)
    if throttle is None:
        return {}
    result: dict[str, Any] = {}
    others = 0
    for address, counters in throttle.snapshot().items():
        key = device_keys.get(str(address))
        if key is None:
            others += 1
            key = f"other_{others}"
        result[key] = counters
    return result


def _reader(hass: HomeAssistant, entry_id: str, points: dict[str, dict[str, Any]]) -> Any:
    """What the device's reader learned; None before its first read."""
    server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry_id)
    readers = getattr(getattr(server, "app", None), "device_readers", None)
    if not isinstance(readers, dict):
        return None
    for point in points.values():
        address = str((point or {}).get("client_address") or "").strip()
        if address:
            reader = readers.get(Address(address))
            return None if reader is None else reader.snapshot()
    return None


def _update_mode(entity: Any, updates: ClientPointUpdates | None, point_key: str) -> str | None:
    """The entity's update mode; None without an entity."""
    if entity is not None:
        return entity.update_mode
    if updates is not None and updates.in_poll_mode(point_key):
        return "poll"
    return None


def _cov_state(entity: Any, updates: ClientPointUpdates | None) -> dict[str, Any]:
    context = getattr(entity, "_cov_context", None)
    return {
        "subscribed": bool(getattr(entity, "_cov_registered", False)),
        "confirmed_notifications": getattr(context, "issue_confirmed_notifications", None),
        "property_subscriptions": sorted(getattr(entity, "_cov_property_active", ()) or ()),
        "priority_polled": updates is not None
        and updates.poll_interval(entity._point_key, Stream.PRIORITY) is not None,
        "retry_delay_seconds": getattr(entity, "_cov_retry_delay_seconds", None),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    entry_id = entry.entry_id
    points_by_client = _entry_client_points(hass, entry_id)
    entities = {
        (entity._client_id, entity._point_key): entity
        for entity in hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {}).values()
        if getattr(entity, "_entry_id", None) == entry_id
    }
    pollers = entry_client_updates(hass, entry_id)
    metadata = metadata_sync(hass, entry_id)
    alarms = alarm_monitor(hass, entry_id)
    devices: dict[str, Any] = {}
    for client_id, points in sorted(points_by_client.items()):
        updates = pollers.get(str(client_id))
        device_points: dict[str, Any] = {}
        for point_key, raw_point in sorted(points.items()):
            point = dict(raw_point or {})
            entity = entities.get((str(client_id), str(point_key)))
            device_points[str(point_key)] = {
                "platform": _point_platform(point),
                "available": not point.get(POINT_UNAVAILABLE_KEY, False),
                "unavailable_reason": point.get(POINT_UNAVAILABLE_REASON_KEY),
                "missing": bool(point.get(POINT_MISSING_KEY)),
                "entity_loaded": entity is not None,
                "update_mode": _update_mode(entity, updates, str(point_key)),
                "poll_seconds": None
                if updates is None
                else updates.poll_interval(str(point_key), Stream.VALUE),
                "cov": _cov_state(entity, updates) if entity is not None else None,
            }
            settings = point_overrides(point)
            if settings:
                device_points[str(point_key)]["settings"] = dict(settings)
        devices[str(client_id)] = {
            "object_list_size": _client_cache_get(hass, entry_id, str(client_id)).get(
                "object_list_size"
            ),
            "declined_property_subscriptions": sorted(
                _client_cov_unsupported(hass, entry_id, str(client_id))
            ),
            "reader": _reader(hass, entry_id, points),
            "poller": None if updates is None else updates.snapshot(),
            "metadata": None if metadata is None else metadata.snapshot(str(client_id)),
            "alarms": None if alarms is None else alarms.snapshot(str(client_id)),
            "points": device_points,
        }
    server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry_id)
    return {
        "network": None if server is None else server.network_snapshot(),
        "throttle": _throttle(hass, entry_id, _device_keys(points_by_client)),
        "devices": devices,
    }
