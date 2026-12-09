"""Diagnostics download: request throttle and update state per point.

Addresses stay out: devices appear under their client id (device instance),
the throttle of a destination that is no known device under a counter.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .client_runtime import _client_cov_unsupported, _entry_client_points, _point_platform
from .const import DOMAIN, KEY_CLIENT_POINT_ENTITIES, POINT_MISSING_KEY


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


def _cov_state(entity: Any) -> dict[str, Any]:
    context = getattr(entity, "_cov_context", None)
    return {
        "subscribed": bool(getattr(entity, "_cov_registered", False)),
        "confirmed_notifications": getattr(context, "issue_confirmed_notifications", None),
        "property_subscriptions": sorted(getattr(entity, "_cov_property_active", ()) or ()),
        "priority_polled": getattr(entity, "_priority_poll_unsub", None) is not None
        and not entity._cov_covers_priority_properties(),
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
    devices: dict[str, Any] = {}
    for client_id, points in sorted(points_by_client.items()):
        device_points: dict[str, Any] = {}
        for point_key, raw_point in sorted(points.items()):
            point = dict(raw_point or {})
            entity = entities.get((str(client_id), str(point_key)))
            device_points[str(point_key)] = {
                "platform": _point_platform(point),
                "available": not point.get("_cov_unavailable", False),
                "unavailable_reason": point.get("_cov_unavailable_reason"),
                "missing": bool(point.get(POINT_MISSING_KEY)),
                "entity_loaded": entity is not None,
                "cov": _cov_state(entity) if entity is not None else None,
            }
        devices[str(client_id)] = {
            "declined_property_subscriptions": sorted(
                _client_cov_unsupported(hass, entry_id, str(client_id))
            ),
            "points": device_points,
        }
    return {
        "throttle": _throttle(hass, entry_id, _device_keys(points_by_client)),
        "devices": devices,
    }
