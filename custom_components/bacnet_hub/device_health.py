"""Reachability of the imported BACnet devices.

Checked once a minute from the request throttle (last packet from a device,
first request it left unanswered since): drives the connectivity entity and
the point counters of each device, and raises a repair issue for a device
that stays unreachable.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from bacpypes3.pdu import Address
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory
from homeassistant.util import dt as dt_util

from .client_runtime import (
    _client_cache_get,
    _client_device_info,
    _client_instance_for,
    _doi_entity_id,
    _entry_client_points,
    _entry_points_signal,
    _registry_device,
)
from .const import DOMAIN, KEY_CLIENT_POINT_ENTITIES, client_display_name

# A device that left this many requests unanswered and sent nothing since the
# first of them ...
UNANSWERED_REQUESTS = 2
# ... for this long is shown as disconnected, so a single lost answer does not
# flip the entity, however rarely the hub asks the device ...
DISCONNECTED_AFTER_SECONDS = 60.0
# ... and gets a repair issue after this long.
UNREACHABLE_ISSUE_SECONDS = 15 * 60
_SAME_CONTACT = timedelta(seconds=2)

_HEALTH_KEY = "client_health"


@dataclass(frozen=True)
class DeviceHealth:
    # None until the hub sent the device a request
    connected: bool | None
    # Last packet from the device; kept only while it is disconnected.
    last_contact: datetime | None
    cov_points: int
    polled_points: int


def health_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_client_health_{entry_id}_{client_id}"


def _entry_health(hass: HomeAssistant, entry_id: str) -> dict[str, DeviceHealth]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_HEALTH_KEY, {}).setdefault(entry_id, {})


def device_health(hass: HomeAssistant, entry_id: str, client_id: str) -> DeviceHealth | None:
    return _entry_health(hass, entry_id).get(client_id)


def _issue_prefix(entry_id: str) -> str:
    return f"device_unreachable_{entry_id}_"


def _update_modes(hass: HomeAssistant, entry_id: str) -> dict[str, Counter[str]]:
    """Point update modes (cov, poll, none) per device."""
    modes: dict[str, Counter[str]] = {}
    for entity in hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {}).values():
        if getattr(entity, "_entry_id", None) != entry_id:
            continue
        modes.setdefault(str(entity._client_id), Counter())[entity.update_mode] += 1
    return modes


@callback
def async_update_device_health(hass: HomeAssistant, entry_id: str) -> None:
    """Re-evaluate every device of the entry; entities hear of changes."""
    server = hass.data.get(DOMAIN, {}).get("servers", {}).get(entry_id)
    throttle = getattr(getattr(server, "app", None), "throttle", None)
    health = _entry_health(hass, entry_id)
    modes = _update_modes(hass, entry_id)
    devices = dr.async_get(hass)
    now = dt_util.utcnow()
    for client_id, points in _entry_client_points(hass, entry_id).items():
        client_id = str(client_id)
        point = next(iter(points.values()), None) or {}
        instance = _client_instance_for(point, client_id)
        if not points or _registry_device(devices, (DOMAIN, client_id), entry_id) is None:
            # No points (any more), not set up yet, or deleted by the user:
            # not checked, no issue for it.
            if health.pop(client_id, None) is not None:
                async_dispatcher_send(hass, health_signal(entry_id, client_id))
            _sync_issue(hass, entry_id, client_id, instance, None)
            continue
        address = str(point.get("client_address") or "").strip()
        contact = None
        if throttle is not None and address:
            try:
                contact = throttle.contact(Address(address))
            except ValueError:
                contact = None
        previous = health.get(client_id)
        connected: bool | None = None
        last_contact: datetime | None = None
        unanswered_for = None
        if contact is not None and contact.unanswered_requests >= UNANSWERED_REQUESTS:
            unanswered_for = contact.unanswered_for
        if contact is not None:
            connected = unanswered_for is None or unanswered_for < DISCONNECTED_AFTER_SECONDS
            if not connected and contact.heard_ago is not None:
                last_contact = now - timedelta(seconds=contact.heard_ago)
                # Keep the earlier value while nothing arrived: rounding
                # alone must not cause a state write per check.
                if (
                    previous is not None
                    and previous.last_contact is not None
                    and abs(last_contact - previous.last_contact) < _SAME_CONTACT
                ):
                    last_contact = previous.last_contact
                else:
                    last_contact = last_contact.replace(microsecond=0)
        counts = modes.get(client_id, Counter())
        current = DeviceHealth(connected, last_contact, counts["cov"], counts["poll"])
        if current != previous:
            health[client_id] = current
            async_dispatcher_send(hass, health_signal(entry_id, client_id))
        _sync_issue(hass, entry_id, client_id, instance, unanswered_for)


def _sync_issue(
    hass: HomeAssistant,
    entry_id: str,
    client_id: str,
    instance: int,
    unanswered_for: float | None,
) -> None:
    issue_id = f"{_issue_prefix(entry_id)}{instance}"
    if unanswered_for is None or unanswered_for < UNREACHABLE_ISSUE_SECONDS:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    name = _client_cache_get(hass, entry_id, client_id).get("name")
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="device_unreachable",
        translation_placeholders={
            "device": str(name or client_display_name(instance)),
            "instance": str(instance),
        },
    )


@callback
def async_clear_device_health(hass: HomeAssistant, entry_id: str) -> None:
    """Forget the entry's devices and withdraw their repair issues."""
    hass.data.get(DOMAIN, {}).get(_HEALTH_KEY, {}).pop(entry_id, None)
    prefix = _issue_prefix(entry_id)
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def setup_device_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: Callable[[list[Any]], None],
    build: Callable[[str, int], list[Entity]],
) -> None:
    """Add build(client_id, instance)'s entities once per device with points."""
    added: set[str] = set()

    @callback
    def _add_missing(_payload: Any = None) -> None:
        entities: list[Entity] = []
        for client_id, points in _entry_client_points(hass, entry.entry_id).items():
            client_id = str(client_id)
            if client_id in added or not points:
                continue
            point = next(iter(points.values())) or {}
            entities.extend(build(client_id, _client_instance_for(point, client_id)))
            added.add(client_id)
        if entities:
            async_add_entities(entities)

    _add_missing()
    entry.async_on_unload(
        async_dispatcher_connect(hass, _entry_points_signal(entry.entry_id), _add_missing)
    )


class _DeviceHealthEntity(Entity):
    """Diagnostic entity of an imported device, fed by the health check."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _domain = "sensor"

    def __init__(
        self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int, key: str
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._client_id = client_id
        self._client_instance = int(client_instance)
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}-{client_id}-health-{key}"
        self.entity_id = _doi_entity_id(
            self._client_instance, key, network=False, domain=self._domain
        )

    @property
    def device_info(self) -> DeviceInfo:
        return _client_device_info(self.hass, self._entry_id, self._client_id, self._client_instance)

    async def async_added_to_hass(self) -> None:
        if device_health(self.hass, self._entry_id, self._client_id) is None:
            # The device is in the registry now: check it instead of waiting
            # up to a minute, so the entity does not start as unknown.
            async_update_device_health(self.hass, self._entry_id)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, health_signal(self._entry_id, self._client_id), self._handle_health
            )
        )
        self._apply(device_health(self.hass, self._entry_id, self._client_id))

    @callback
    def _handle_health(self) -> None:
        self._apply(device_health(self.hass, self._entry_id, self._client_id))
        self.async_write_ha_state()

    def _apply(self, health: DeviceHealth | None) -> None:
        raise NotImplementedError


class BacnetDeviceConnection(_DeviceHealthEntity, BinarySensorEntity):
    """On while the device answers; last_contact while it does not."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _unrecorded_attributes = frozenset({"last_contact"})
    _domain = "binary_sensor"

    def __init__(self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int) -> None:
        super().__init__(hass, entry_id, client_id, client_instance, "connection")

    def _apply(self, health: DeviceHealth | None) -> None:
        self._attr_is_on = None if health is None else health.connected
        self._attr_extra_state_attributes = (
            {}
            if health is None or health.last_contact is None
            else {"last_contact": health.last_contact.isoformat()}
        )


class BacnetDevicePointCount(_DeviceHealthEntity, SensorEntity):
    """Points of the device updated by COV, or polled; off by default."""

    _attr_entity_registry_enabled_default = False

    def __init__(
        self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int, key: str
    ) -> None:
        super().__init__(hass, entry_id, client_id, client_instance, key)
        self._field = {"cov_subscriptions": "cov_points", "polled_points": "polled_points"}[key]
        self._attr_icon = "mdi:bell-ring-outline" if key == "cov_subscriptions" else "mdi:timer-sync-outline"

    def _apply(self, health: DeviceHealth | None) -> None:
        self._attr_native_value = None if health is None else getattr(health, self._field)
