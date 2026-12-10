"""Services on imported BACnet points (release, out of service, writes)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import target as target_helper

from .client_runtime import _point_platform, _point_unique_id
from .const import DOMAIN, KEY_CLIENT_POINT_ENTITIES, POINT_MISSING_KEY

_LOGGER = logging.getLogger(__name__)

SERVICE_RELEASE = "release"
ATTR_PRIORITY = "priority"
# 8 = "Manual Operator" per the BACnet priority table.
DEFAULT_RELEASE_PRIORITY = 8
SERVICE_RELEASE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional(ATTR_PRIORITY, default=DEFAULT_RELEASE_PRIORITY): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=16)
        )
    }
)
SERVICE_SET_OUT_OF_SERVICE = "set_out_of_service"
ATTR_OUT_OF_SERVICE = "out_of_service"
SERVICE_SET_OUT_OF_SERVICE_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_OUT_OF_SERVICE): cv.boolean}
)
SERVICE_SET_PRESENT_VALUE = "set_present_value"
SERVICE_REMOVE_MISSING_POINTS = "remove_missing_points"
ATTR_VALUE = "value"
# The value is interpreted per object type by the entity (number, on/off,
# state number or text); accept the raw scalar here.
SERVICE_SET_PRESENT_VALUE_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_VALUE): vol.Any(bool, int, float, str)}
)


async def _async_extract_target_entity_ids(hass: HomeAssistant, call: ServiceCall) -> set[str]:
    """Resolve a service call's entity/device/area/label targets to entity ids."""
    selected = target_helper.async_extract_referenced_entity_ids(
        hass, target_helper.TargetSelection(call.data)
    )
    return set(selected.referenced) | set(selected.indirectly_referenced)


async def _async_call_point_targets(
    hass: HomeAssistant, entity_ids: set[str], action: Callable[[Any], Awaitable[None]]
) -> None:
    """Run an action on every target point entity.

    Errors are collected per entity and raised as one bundled exception at
    the end instead of aborting on the first failure.
    """
    if not entity_ids:
        raise ServiceValidationError("No target entities given")

    entities: dict = hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {})
    errors: list[Exception] = []
    messages: list[str] = []
    for entity_id in sorted(entity_ids):
        entity = entities.get(entity_id)
        if entity is None:
            err: Exception = ServiceValidationError(
                f"{entity_id}: not a loaded BACnet Hub point"
            )
            errors.append(err)
            messages.append(str(err))
            continue
        try:
            await action(entity)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            errors.append(err)
            messages.append(str(err))

    if not errors:
        return
    bundled = "; ".join(messages)
    if all(isinstance(err, ServiceValidationError) for err in errors):
        raise ServiceValidationError(bundled)
    raise HomeAssistantError(bundled)


async def _async_release_targets(
    hass: HomeAssistant, entity_ids: set[str], priority: int
) -> None:
    """Release the priority slot on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_release(int(priority))
    )


async def _async_set_out_of_service_targets(
    hass: HomeAssistant, entity_ids: set[str], enabled: bool
) -> None:
    """Write outOfService on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_set_out_of_service(bool(enabled))
    )


def _remove_missing_points(hass: HomeAssistant) -> list[str]:
    """Remove entities and cache entries of points their device no longer lists.

    Only points flagged as missing (by the import or an unknown-object
    answer) are touched. Returns the removed entity ids; registry entries of
    points without a loaded entity are removed by unique id.
    """
    data = hass.data.get(DOMAIN, {})
    registry = er.async_get(hass)
    loaded: dict = data.get(KEY_CLIENT_POINT_ENTITIES, {})
    removed: list[str] = []
    for entry_id, clients in list(data.get("client_point_cache", {}).items()):
        # Registry entries of points that are not in the cache at all: left
        # over from objects that vanished before a restart rebuilt the cache.
        # Only clients with an imported cache are considered, so an offline
        # device does not lose its entities.
        # Keyed by (platform, unique id): the same object may have been
        # imported on another platform earlier (e.g. as binary_sensor while
        # it had no priorityArray); that stale twin must go as well.
        known: set[tuple[str, str]] = set()
        client_prefixes: list[str] = []
        for client_id, points in clients.items():
            if not points:
                continue
            client_prefixes.append(f"{entry_id}-{client_id}-point-")
            for point in points.values():
                point = point or {}
                known.add(
                    (
                        _point_platform(point),
                        _point_unique_id(
                            entry_id,
                            client_id,
                            str(point.get("type_slug") or ""),
                            int(point.get("object_instance") or 0),
                        ),
                    )
                )
        for reg in list(er.async_entries_for_config_entry(registry, entry_id)):
            unique_id = str(reg.unique_id or "")
            if (reg.domain, unique_id) in known or not any(
                unique_id.startswith(prefix) for prefix in client_prefixes
            ):
                continue
            try:
                registry.async_remove(reg.entity_id)
                removed.append(reg.entity_id)
            except Exception:
                _LOGGER.debug("Could not remove %s", reg.entity_id, exc_info=True)
        for client_id, points in list(clients.items()):
            for point_key, point in list(points.items()):
                if not (point or {}).get(POINT_MISSING_KEY):
                    continue
                entity_id = next(
                    (
                        eid
                        for eid, entity in loaded.items()
                        if getattr(entity, "_entry_id", None) == entry_id
                        and getattr(entity, "_client_id", None) == client_id
                        and getattr(entity, "_point_key", None) == point_key
                    ),
                    None,
                )
                if entity_id is None:
                    unique_id = _point_unique_id(
                        entry_id,
                        client_id,
                        str(point.get("type_slug") or ""),
                        int(point.get("object_instance") or 0),
                    )
                    entity_id = next(
                        (
                            reg.entity_id
                            for reg in er.async_entries_for_config_entry(registry, entry_id)
                            if reg.unique_id == unique_id
                        ),
                        None,
                    )
                if entity_id is not None:
                    try:
                        registry.async_remove(entity_id)
                        removed.append(entity_id)
                    except Exception:
                        _LOGGER.debug("Could not remove %s", entity_id, exc_info=True)
                points.pop(point_key, None)
    return removed


async def _async_set_present_value_targets(
    hass: HomeAssistant, entity_ids: set[str], value: Any
) -> None:
    """Write presentValue on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_set_present_value(value)
    )


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the point services."""

    async def _svc_release(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_release_targets(hass, entity_ids, int(call.data[ATTR_PRIORITY]))

    async def _svc_set_out_of_service(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_set_out_of_service_targets(
            hass, entity_ids, bool(call.data[ATTR_OUT_OF_SERVICE])
        )

    hass.services.async_register(
        DOMAIN, SERVICE_RELEASE, _svc_release, schema=SERVICE_RELEASE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_OUT_OF_SERVICE,
        _svc_set_out_of_service,
        schema=SERVICE_SET_OUT_OF_SERVICE_SCHEMA,
    )

    async def _svc_set_present_value(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_set_present_value_targets(hass, entity_ids, call.data[ATTR_VALUE])

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PRESENT_VALUE,
        _svc_set_present_value,
        schema=SERVICE_SET_PRESENT_VALUE_SCHEMA,
    )

    async def _svc_remove_missing_points(call: ServiceCall) -> ServiceResponse:
        removed = _remove_missing_points(hass)
        _LOGGER.info("Removed %d missing BACnet points: %s", len(removed), removed)
        return {"removed": len(removed), "entity_ids": removed}

    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_MISSING_POINTS,
        _svc_remove_missing_points,
        supports_response=SupportsResponse.OPTIONAL,
    )
