"""Services on imported BACnet points and objects (release, out of service,
reading and writing properties, acknowledging alarms)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import voluptuous as vol
from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Null, ObjectIdentifier

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import target as target_helper
from homeassistant.helpers.service import async_register_admin_service

from .alarms import DEVICE_ALARM_KEYS, alarm_monitor
from .client_runtime import (
    _WRITE_NOT_ENCODABLE,
    _client_instance_for,
    _client_points_get,
    _device_failure,
    _point_platform,
    _point_unique_id,
    _property_target,
    _write_property,
)
from .const import DOMAIN, KEY_CLIENT_POINT_ENTITIES, POINT_MISSING_KEY, client_display_name
from .protocol.errors import FailureKind, classify
from .protocol.throttle import PeerSilentError, RequestClass, RequestDropped, request_class
from .protocol.values import json_value

_LOGGER = logging.getLogger(__name__)

SERVICE_RELEASE = "release"
ATTR_PRIORITY = "priority"
# 8 = "Manual Operator" per the BACnet priority table.
DEFAULT_RELEASE_PRIORITY = 8
# Priorities 1 and 2 belong to life safety (manual and automatic) in the
# BACnet priority table: the services neither write nor release them, so
# Home Assistant cannot override a fire or smoke control command.
MIN_SERVICE_PRIORITY = 3
_PRIORITY = vol.All(vol.Coerce(int), vol.Range(min=MIN_SERVICE_PRIORITY, max=16))
SERVICE_RELEASE_SCHEMA = cv.make_entity_service_schema(
    {vol.Optional(ATTR_PRIORITY, default=DEFAULT_RELEASE_PRIORITY): _PRIORITY}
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

SERVICE_READ_PROPERTY = "read_property"
SERVICE_WRITE_PROPERTY = "write_property"
ATTR_DEVICE = "device"
ATTR_OBJECT = "object"
ATTR_PROPERTY = "property"
ATTR_ARRAY_INDEX = "array_index"
SERVICE_ACKNOWLEDGE_ALARM = "acknowledge_alarm"
_TARGET_FIELDS = tuple(str(key) for key in cv.ENTITY_SERVICE_FIELDS)


def _points_or_device_object(data: dict[str, Any]) -> dict[str, Any]:
    """Target point entities, or one object of a device - not both."""
    has_targets = any(data.get(key) for key in _TARGET_FIELDS)
    if ATTR_DEVICE in data or ATTR_OBJECT in data:
        if has_targets:
            raise vol.Invalid("give target entities or a device with an object, not both")
        if not data.get(ATTR_DEVICE) or not data.get(ATTR_OBJECT):
            raise vol.Invalid("a device and an object belong together")
    elif not has_targets:
        raise vol.Invalid("give target entities, or a device with an object")
    return data


def _points_or_device(data: dict[str, Any]) -> dict[str, Any]:
    """Target point entities, or a device with or without an object."""
    has_targets = any(data.get(key) for key in _TARGET_FIELDS)
    if data.get(ATTR_DEVICE):
        if has_targets:
            raise vol.Invalid("give target entities or a device, not both")
    elif data.get(ATTR_OBJECT):
        raise vol.Invalid("an object belongs to a device")
    elif not has_targets:
        raise vol.Invalid("give target entities, or a device")
    return data


SERVICE_ACKNOWLEDGE_ALARM_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Remove("metadata"): dict,
            **cv.ENTITY_SERVICE_FIELDS,
            vol.Optional(ATTR_DEVICE): cv.string,
            vol.Optional(ATTR_OBJECT): cv.string,
        }
    ),
    _points_or_device,
)


_PROPERTY_FIELDS = {
    # The frontend stores data here, as for entity services.
    vol.Remove("metadata"): dict,
    **cv.ENTITY_SERVICE_FIELDS,
    vol.Optional(ATTR_DEVICE): cv.string,
    vol.Optional(ATTR_OBJECT): cv.string,
    vol.Optional(ATTR_PROPERTY, default="presentValue"): cv.string,
    vol.Optional(ATTR_ARRAY_INDEX): vol.All(vol.Coerce(int), vol.Range(min=0)),
}
SERVICE_READ_PROPERTY_SCHEMA = vol.All(vol.Schema(_PROPERTY_FIELDS), _points_or_device_object)
# bacpypes3 casts the value to the property's datatype; None writes Null.
SERVICE_WRITE_PROPERTY_SCHEMA = vol.All(
    vol.Schema(
        {
            **_PROPERTY_FIELDS,
            vol.Required(ATTR_VALUE): vol.Any(None, bool, int, float, str),
            vol.Optional(ATTR_PRIORITY): _PRIORITY,
        }
    ),
    _points_or_device_object,
)


async def _async_call_user(hass: HomeAssistant, call: ServiceCall) -> User | None:
    """The user behind the call; None for automations, scripts and the system."""
    if call.context.user_id is None:
        return None
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    return user


async def _async_require_admin(hass: HomeAssistant, call: ServiceCall) -> None:
    """Addressing any object of a device is for administrators only."""
    user = await _async_call_user(hass, call)
    if user is not None and not user.is_admin:
        raise Unauthorized(context=call.context)


async def _async_extract_target_entity_ids(
    hass: HomeAssistant, call: ServiceCall, permission: str = POLICY_CONTROL
) -> set[str]:
    """Resolve a service call's entity/device/area/label targets to entity ids.

    A targeted device, area or label stands for its BACnet points; its
    other entities (diagnostics, other integrations) are left out.

    As for Home Assistant's own entity services: a user may only use
    entities they have the permission for; naming another entity fails the
    call, other entities of a targeted device, area or label are left out.
    """
    selected = target_helper.async_extract_referenced_entity_ids(
        hass, target_helper.TargetSelection(call.data)
    )
    points = hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {})
    indirect = {entity_id for entity_id in selected.indirectly_referenced if entity_id in points}
    user = await _async_call_user(hass, call)
    if user is None:
        return set(selected.referenced) | indirect
    for entity_id in selected.referenced:
        if not user.permissions.check_entity(entity_id, permission):
            raise Unauthorized(context=call.context, entity_id=entity_id, permission=permission)
    return set(selected.referenced) | {
        entity_id for entity_id in indirect if user.permissions.check_entity(entity_id, permission)
    }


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


@dataclass(frozen=True)
class _PropertyTarget:
    """One object of a device the read_property/write_property services use."""

    app: Any
    address: str
    objid: Any
    # The imported point of the object, re-read after a write.
    entity: Any | None = None


def _entity_target(entity: Any) -> _PropertyTarget:
    point = entity._get_point()
    if not point:
        raise HomeAssistantError(f"{entity.entity_id}: point payload unavailable")
    app, address, object_type, object_instance = entity._resolve_write_target(point)
    return _PropertyTarget(app, address, f"{object_type},{object_instance}", entity)


def _client_address(hass: HomeAssistant, entry_id: str, client_id: str, instance: int) -> str | None:
    """Address of a device: from its imported points, else its last I-Am."""
    for point in _client_points_get(hass, entry_id, client_id).values():
        address = str((point or {}).get("client_address") or "").strip()
        if address:
            return address
    address = hass.data.get(DOMAIN, {}).get("client_iam_cache", {}).get(entry_id, {}).get(str(instance))
    return str(address or "").strip() or None


def _point_entity_for(hass: HomeAssistant, entry_id: str, client_id: str, objid: Any) -> Any | None:
    try:
        wanted = ObjectIdentifier(objid)
    except (TypeError, ValueError):
        return None
    for entity in hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {}).values():
        if getattr(entity, "_entry_id", None) != entry_id or getattr(entity, "_client_id", None) != client_id:
            continue
        point = entity._get_point()
        try:
            if ObjectIdentifier((point.get("object_type"), int(point.get("object_instance")))) == wanted:
                return entity
        except (TypeError, ValueError):
            continue
    return None


@dataclass(frozen=True)
class _ClientDevice:
    """A bacnet_hub client device the call names."""

    entry_id: str
    client_id: str
    label: str
    app: Any
    address: str


def _client_device(hass: HomeAssistant, device_id: str) -> _ClientDevice:
    device = dr.async_get(hass).async_get(device_id)
    servers = hass.data.get(DOMAIN, {}).get("servers", {})
    client_id = entry_id = None
    if device is not None:
        client_id = next(
            (ident for domain, ident in device.identifiers if domain == DOMAIN and ident.startswith("client_")),
            None,
        )
        entry_id = next((eid for eid in device.config_entries if eid in servers), None)
    if client_id is None or entry_id is None:
        raise ServiceValidationError(f"{device_id}: not a BACnet device of the hub")
    instance = _client_instance_for({}, client_id)
    name = (device.name_by_user or device.name) if device else None
    label = str(name or client_display_name(instance))
    app = getattr(servers[entry_id], "app", None)
    address = _client_address(hass, entry_id, client_id, instance)
    if app is None or not address:
        raise HomeAssistantError(f"{label}: the device is not reachable through the hub yet")
    return _ClientDevice(entry_id, client_id, label, app, address)


async def _async_parse_object(device: _ClientDevice, text: str) -> Any:
    """An object of the device, in its vendor context."""
    try:
        return await device.app.parse_object_identifier(
            text, vendor_info=await device.app.get_vendor_info(device_address=Address(device.address))
        )
    except (KeyError, TypeError, ValueError) as err:
        raise ServiceValidationError(f"{device.label}: {text!r} is no BACnet object") from err


async def _async_device_target(hass: HomeAssistant, data: dict[str, Any]) -> _PropertyTarget:
    """The object of a device (bacnet_hub client device) the call names."""
    device = _client_device(hass, data[ATTR_DEVICE])
    objid = await _async_parse_object(device, data[ATTR_OBJECT])
    return _PropertyTarget(
        device.app,
        device.address,
        objid,
        _point_entity_for(hass, device.entry_id, device.client_id, objid),
    )


async def _async_property_reference(target: _PropertyTarget, data: dict[str, Any]) -> tuple[Any, int | None]:
    """Property identifier and array index the call names, in the device's
    vendor context (proprietary properties by number)."""
    try:
        reference = await target.app.parse_property_reference(
            data[ATTR_PROPERTY],
            vendor_info=await target.app.get_vendor_info(device_address=Address(target.address)),
        )
    except (KeyError, TypeError, ValueError) as err:
        raise ServiceValidationError(f"{data[ATTR_PROPERTY]!r} is no BACnet property") from err
    array_index = data.get(ATTR_ARRAY_INDEX)
    if reference.propertyArrayIndex is not None:
        if array_index is not None:
            raise ServiceValidationError("give the array index either in the property or as array_index")
        array_index = int(reference.propertyArrayIndex)
    return reference.propertyIdentifier, array_index


async def _async_read_property(target: _PropertyTarget, data: dict[str, Any]) -> Any:
    """Read one property right away and return it as JSON data."""
    prop, array_index = await _async_property_reference(target, data)
    name = _property_target(target.objid, prop, array_index)
    try:
        with request_class(RequestClass.INTERACTIVE):
            value = await target.app.read_property(target.address, target.objid, prop, array_index)
    except (PeerSilentError, RequestDropped) as err:
        raise _device_failure("read_no_answer", target=name) from err
    except (ErrorRejectAbortNack, TimeoutError) as err:
        if classify(err) is FailureKind.NO_ANSWER:
            raise _device_failure("read_no_answer", target=name) from err
        raise _device_failure("read_rejected", target=name, reason=str(err)) from err
    except (ValueError, TypeError, IndexError) as err:
        # bacpypes3 decodes the answer with the property's datatype; its
        # message may quote the value, so it stays on debug level.
        _LOGGER.debug("Decoding the read of %s failed: %s", name, err)
        raise _device_failure(
            "read_not_decodable", target=name, reason="not of the property's datatype"
        ) from err
    # bacpypes3 returns these texts (plain str, not a CharacterString) when
    # it knows no datatype to decode the answer with.
    if type(value) is str and value in _WRITE_NOT_ENCODABLE:
        raise _device_failure("read_not_decodable", target=name, reason=value)
    return json_value(value)


async def _async_write_property(target: _PropertyTarget, data: dict[str, Any]) -> None:
    """Write one property with exactly one WriteProperty, then re-read the
    imported point of the object."""
    prop, array_index = await _async_property_reference(target, data)
    if prop == PropertyIdentifier.priorityArray:
        # Read-only per BACnet; a device that took it anyway would open the
        # life-safety slots 1 and 2 to the service.
        raise ServiceValidationError(
            "priorityArray cannot be written; write presentValue with a priority instead"
        )
    value = data[ATTR_VALUE]
    await _write_property(
        target.app,
        target.address,
        target.objid,
        prop,
        Null(()) if value is None else value,
        priority=data.get(ATTR_PRIORITY),
        array_index=array_index,
    )
    _LOGGER.debug("Wrote %s", _property_target(target.objid, prop, array_index))
    if target.entity is not None:
        target.entity.schedule_readback()


async def _async_point_entities(hass: HomeAssistant, entity_ids: set[str]) -> list[Any]:
    entities: dict = hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {})
    missing = sorted(entity_id for entity_id in entity_ids if entity_id not in entities)
    if missing:
        raise ServiceValidationError(f"{', '.join(missing)}: not a loaded BACnet Hub point")
    return [entities[entity_id] for entity_id in sorted(entity_ids)]


async def _async_acknowledge_alarms(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Acknowledge the alarms of the target points, of a device's object or
    of all objects of a device, one device after the other. A device's
    alarm entity as target stands for all its objects."""
    # (entry id, client id) -> objects; None for all objects of the device
    wanted: dict[tuple[str, str], list[str] | None] = {}
    if call.data.get(ATTR_DEVICE):
        device = _client_device(hass, call.data[ATTR_DEVICE])
        objects = None
        if call.data.get(ATTR_OBJECT):
            objects = [str(await _async_parse_object(device, call.data[ATTR_OBJECT]))]
        wanted[(device.entry_id, device.client_id)] = objects
    else:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        registry = er.async_get(hass)
        for entity_id in sorted(entity_ids):
            entry = registry.async_get(entity_id)
            if (
                entry is not None
                and entry.platform == DOMAIN
                and entry.translation_key in DEVICE_ALARM_KEYS
                and entry.device_id is not None
            ):
                device = _client_device(hass, entry.device_id)
                wanted[(device.entry_id, device.client_id)] = None
                entity_ids.discard(entity_id)
        for entity in await _async_point_entities(hass, entity_ids):
            point = entity._get_point()
            objid = f"{point.get('object_type')},{point.get('object_instance')}"
            listed = wanted.setdefault((entity._entry_id, entity._client_id), [])
            if listed is not None:
                listed.append(str(ObjectIdentifier(objid)))
    results: list[dict[str, Any]] = []
    failures: list[Exception] = []
    for (entry_id, client_id), objects in wanted.items():
        monitor = alarm_monitor(hass, entry_id)
        if monitor is None:
            failures.append(HomeAssistantError(f"{client_id}: BACnet hub not running"))
            continue
        try:
            outcome = await monitor.async_acknowledge(client_id, objects)
        except HomeAssistantError as err:
            failures.append(err)
            continue
        results.append({"device_instance": _client_instance_for({}, client_id), **outcome})
    if failures:
        message = "; ".join(str(err) for err in failures)
        if all(isinstance(err, ServiceValidationError) for err in failures):
            raise ServiceValidationError(message)
        raise HomeAssistantError(message)
    return {"devices": results}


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

    # Deletes entities of any device, so it is for administrators only.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_MISSING_POINTS,
        _svc_remove_missing_points,
        schema=vol.Schema({}, extra=vol.ALLOW_EXTRA),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _svc_read_property(call: ServiceCall) -> ServiceResponse:
        if call.data.get(ATTR_OBJECT):
            await _async_require_admin(hass, call)
            target = await _async_device_target(hass, call.data)
        else:
            entity_ids = await _async_extract_target_entity_ids(hass, call, POLICY_READ)
            entities = await _async_point_entities(hass, entity_ids)
            if len(entities) != 1:
                raise ServiceValidationError("read_property reads one point at a time")
            target = _entity_target(entities[0])
        return {"value": await _async_read_property(target, call.data)}

    hass.services.async_register(
        DOMAIN,
        SERVICE_READ_PROPERTY,
        _svc_read_property,
        schema=SERVICE_READ_PROPERTY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async def _svc_write_property(call: ServiceCall) -> None:
        if call.data.get(ATTR_OBJECT):
            await _async_require_admin(hass, call)
            await _async_write_property(await _async_device_target(hass, call.data), call.data)
            return
        entity_ids = await _async_extract_target_entity_ids(hass, call)

        async def _write(entity: Any) -> None:
            await _async_write_property(_entity_target(entity), call.data)

        await _async_call_point_targets(hass, entity_ids, _write)

    hass.services.async_register(
        DOMAIN,
        SERVICE_WRITE_PROPERTY,
        _svc_write_property,
        schema=SERVICE_WRITE_PROPERTY_SCHEMA,
    )

    async def _svc_acknowledge_alarm(call: ServiceCall) -> ServiceResponse:
        return await _async_acknowledge_alarms(hass, call)

    # Acknowledgments are for administrators only (automations run without
    # a user and are not affected).
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_ACKNOWLEDGE_ALARM,
        _svc_acknowledge_alarm,
        schema=SERVICE_ACKNOWLEDGE_ALARM_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
