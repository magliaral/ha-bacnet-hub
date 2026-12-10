from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from typing import Any, Callable

from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.primitivedata import ObjectIdentifier
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.number.const import DEFAULT_MAX_VALUE, DEFAULT_MIN_VALUE
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.text import TextEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.typing import StateType

from .client_updates import COV_REFUSALS, ClientPointUpdates, client_updates, entry_client_updates
from .const import (
    DOMAIN,
    KEY_CLIENT_POINT_ENTITIES,
    POINT_MISSING_KEY,
    POINT_UNAVAILABLE_KEY,
    POINT_UNAVAILABLE_REASON_KEY,
)
from .helpers.tasks import create_logged_task
from .point_overrides import STATE_CLASS, point_cov_enabled, point_overrides
from .protocol.errors import FailureKind, classify
from .protocol.poller import CONTROL_POLL_SECONDS, POLL_SECONDS, Stream
from .protocol.reads import device_reader, property_name
from .protocol.throttle import PeerSilentError, RequestClass, request_class
from .protocol.values import parse_priority_array, parse_status_flag_names
from .units import number_device_class, point_unit, sensor_state_class
from .client_runtime import (
    CLIENT_COV_IAM_REFRESH_MIN_SECONDS,
    CLIENT_COV_LEASE_JITTER_SECONDS,
    CLIENT_COV_LEASE_SECONDS,
    CLIENT_COV_RENEW_FACTOR,
    CLIENT_WRITE_READBACK_DELAY_SECONDS,
    MULTI_STATE_SLUGS,
    _client_cov_signal,
    _client_cov_unsupported,
    _client_device_info,
    _client_points_get,
    _client_point_signal,
    _client_points_set,
    _client_points_signal,
    _client_rescan_signal,
    _coerce_present_value,
    _cov_process_identifier,
    _cov_unsupported_key,
    _entry_write_priority,
    _multi_state_option,
    _multi_state_options,
    _point_entity_id,
    _point_has_priority_array,
    _point_is_commandable,
    _point_is_writable,
    _point_native_value_from_payload,
    _point_state_attributes,
    _point_unique_id,
    _point_updates,
    _point_writes_relinquish_default,
    _safe_text,
    _to_float,
    _to_int,
)
from .client_runtime import (
    CLIENT_COV_PROPERTY_SUBSCRIPTIONS_COMMANDABLE,
    CLIENT_PRIORITY_PROPERTIES_READBACK,
    _async_refresh_cov_subscription,
    _async_release_point,
    _async_set_point_out_of_service,
    _hub_cov_registry,
    _open_cov_property_subscription,
    _open_cov_subscription_context,
    _write_client_point_present_value,
    _write_client_point_property,
)

_LOGGER = logging.getLogger(__name__)

# Poll streams a COV notification of the property supersedes.
_COV_POLLED_STREAMS: dict[str, tuple[Stream, ...]] = {
    "presentValue": (Stream.VALUE,),
    "statusFlags": (Stream.VALUE,),
    "priorityArray": (Stream.PRIORITY,),
}


def _point_is_on(point: dict[str, Any]) -> bool | None:
    value = point.get("present_value")
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"active", "on", "true", "1"}:
        return True
    if text in {"inactive", "off", "false", "0"}:
        return False
    try:
        return bool(int(text))
    except Exception:
        return None


def _point_object_identifier(point: dict[str, Any]) -> ObjectIdentifier | None:
    object_type = _safe_text(point.get("object_type"))
    object_instance = _to_int(point.get("object_instance"))
    if not object_type or object_instance is None:
        return None
    try:
        return ObjectIdentifier((object_type, object_instance))
    except (TypeError, ValueError):
        return None


class BacnetClientPointBase:
    """Lean point entity base: identity, naming, availability, write transport.

    Carries no COV machinery; the COV runtime lives in
    BacnetClientPointEntityBase for the primary point entities.
    """

    _attr_should_poll = False
    _attr_has_entity_name = False
    # Imported points are usable right away; enabling each one by hand per
    # device was the main setup chore. Points a user disabled stay disabled.
    _attr_entity_registry_enabled_default = True
    _POINT_UNAVAILABLE_KEY = POINT_UNAVAILABLE_KEY
    _POINT_UNAVAILABLE_REASON_KEY = POINT_UNAVAILABLE_REASON_KEY
    _POINT_MISSING_KEY = POINT_MISSING_KEY

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
        *,
        entity_domain: str,
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._client_id = client_id
        self._client_instance = int(client_instance)
        self._point_key = str(point_key)
        self._entity_domain = str(entity_domain).strip().lower()

        self._unsub_points_dispatchers: list[Callable[[], None]] = []
        self._readback_task: asyncio.Task | None = None

        cache = _client_points_get(hass, entry_id, client_id).get(self._point_key, {})
        type_slug = str(cache.get("type_slug") or "point")
        object_instance = _to_int(cache.get("object_instance")) or 0

        self._attr_unique_id = _point_unique_id(entry_id, client_id, type_slug, object_instance)
        self.entity_id = _point_entity_id(
            self._client_instance,
            type_slug,
            object_instance,
            entity_domain=self._entity_domain,
        )
        description = _safe_text(cache.get("description"))
        object_name = _safe_text(cache.get("object_name"))
        base_name = str(description or object_name or f"{type_slug.upper()} {object_instance}")
        self._attr_name = base_name
        self._attr_available = not bool(cache.get(self._POINT_UNAVAILABLE_KEY, False))

    @property
    def device_info(self) -> DeviceInfo:
        return _client_device_info(
            self.hass, self._entry_id, self._client_id, self._client_instance
        )

    async def async_added_to_hass(self) -> None:
        # Device-wide updates (import, address change, device unavailable)
        # and updates of this point alone (COV, read-back).
        self._unsub_points_dispatchers = [
            async_dispatcher_connect(self.hass, signal, self._handle_points_update)
            for signal in (
                _client_points_signal(self._entry_id, self._client_id),
                _client_point_signal(self._entry_id, self._client_id, self._point_key),
            )
        ]
        self._handle_points_update()

    async def async_will_remove_from_hass(self) -> None:
        for unsub in self._unsub_points_dispatchers:
            unsub()
        self._unsub_points_dispatchers = []
        if self._readback_task is not None and not self._readback_task.done():
            self._readback_task.cancel()
        self._readback_task = None

    def _get_point(self) -> dict[str, Any]:
        return dict(
            _client_points_get(self.hass, self._entry_id, self._client_id).get(self._point_key, {}) or {}
        )

    @callback
    def _handle_points_update(self) -> None:
        point = self._get_point()
        if not point:
            return

        self._attr_available = not bool(point.get(self._POINT_UNAVAILABLE_KEY, False))

        base_name = _safe_text(point.get("description")) or _safe_text(point.get("object_name"))
        if base_name:
            self._attr_name = base_name

        self._apply_point_state(point)
        self._attr_extra_state_attributes = self._state_attributes(point)
        self.async_write_ha_state()

    def _state_attributes(self, point: dict[str, Any]) -> dict[str, Any]:
        # Status attributes for every point; priority attributes only for
        # writable points with a priorityArray (see _point_state_attributes).
        return _point_state_attributes(point)

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        raise NotImplementedError

    async def _async_write_point(self, value: Any, *, optimistic: bool) -> None:
        """Write presentValue at the client's configured priority.

        With optimistic=True the local cache is updated to the written value
        for a snappy UI; a relinquish (Null) must pass optimistic=False. In
        both cases a delayed read-back verifies the cache against the device:
        a write below the highest active priority slot does not change
        presentValue, and COV stays silent when nothing changed.
        """
        point = self._get_point()
        if not point:
            raise HomeAssistantError("Point payload unavailable")

        app, address, object_type, object_instance = self._resolve_write_target(point)

        write_priority = (
            _entry_write_priority(self.hass, self._entry_id)
            if _point_is_commandable(point)
            else None
        )

        await _write_client_point_present_value(
            app,
            address,
            object_type,
            int(object_instance),
            value,
            priority=write_priority,
        )

        if optimistic:
            self._update_present_value_cache(value)
        self._start_readback(app, address, object_type, int(object_instance))

    def schedule_readback(self) -> None:
        """Re-read presentValue (and the priority properties of a commandable
        point) shortly after a write of the write_property service."""
        app, address, object_type, object_instance = self._resolve_write_target(self._get_point())
        self._start_readback(app, address, object_type, object_instance)

    def _start_readback(self, app: Any, address: str, object_type: str, object_instance: int) -> None:
        if self._readback_task is not None and not self._readback_task.done():
            self._readback_task.cancel()
        self._readback_task = create_logged_task(
            self.hass,
            self._async_readback_present_value(
                app, address, object_type, int(object_instance), RequestClass.INTERACTIVE
            ),
            logger=_LOGGER,
            message=f"presentValue read-back for {self._point_key}",
        )

    def _resolve_write_target(self, point: dict[str, Any]) -> tuple[Any, str, str, int]:
        """Resolve (app, address, object_type, object_instance) for a write."""
        server = self.hass.data.get(DOMAIN, {}).get("servers", {}).get(self._entry_id)
        app = getattr(server, "app", None) if server is not None else None
        if app is None:
            raise HomeAssistantError("BACnet app unavailable")

        address = _safe_text(point.get("client_address"))
        object_type = _safe_text(point.get("object_type"))
        object_instance = _to_int(point.get("object_instance"))
        if not address or not object_type or object_instance is None:
            raise HomeAssistantError("Point addressing incomplete")
        return app, address, object_type, int(object_instance)

    async def _async_readback_present_value(
        self,
        app: Any,
        address: str,
        object_type: str,
        object_instance: int,
        cls: RequestClass,
    ) -> None:
        await asyncio.sleep(CLIENT_WRITE_READBACK_DELAY_SECONDS)
        # Commandable points: also refresh priorityArray and relinquishDefault
        # so the attributes stay in sync.
        properties = (
            CLIENT_PRIORITY_PROPERTIES_READBACK
            if _point_has_priority_array(self._get_point())
            else ("presentValue",)
        )
        objid = ObjectIdentifier((object_type, int(object_instance)))
        try:
            with request_class(cls):
                result = await device_reader(app, address).read([objid], properties)
        except (ErrorRejectAbortNack, Exception):
            _LOGGER.debug(
                "presentValue read-back failed for %s", self._point_key, exc_info=True
            )
            return
        updates = _point_updates(result.values(objid))
        if updates:
            self._update_point_cache(updates)

    def _update_present_value_cache(self, value: Any) -> None:
        self._update_point_cache({"present_value": value})

    def _update_point_cache(self, updates: dict[str, Any]) -> None:
        point = self._get_point()
        if not point:
            return
        point.update(updates)
        self._touch_poll()
        _client_points_set(
            self.hass,
            self._entry_id,
            self._client_id,
            {self._point_key: point},
        )
        self._notify_point()

    def _touch_poll(self, streams: tuple[Stream, ...] = tuple(Stream)) -> None:
        """The point has newer data than a poll cycle in flight may bring."""
        updates = entry_client_updates(self.hass, self._entry_id).get(self._client_id)
        if updates is not None:
            updates.touch(self._point_key, streams)

    def _notify_point(self) -> None:
        async_dispatcher_send(
            self.hass,
            _client_point_signal(self._entry_id, self._client_id, self._point_key),
        )

    async def _async_write_present_value(self, value: Any) -> None:
        """Write a value set on the entity; to relinquishDefault when the
        point settings say so."""
        if _point_writes_relinquish_default(self._get_point()):
            await self._async_write_relinquish_default(value)
            return
        await self._async_write_point(value, optimistic=True)

    async def _async_write_relinquish_default(self, value: Any) -> None:
        """Write relinquishDefault, without a priority: the value the object
        takes once no priority slot is commanded. presentValue changes only
        then, so the cache waits for the read-back."""
        app, address, object_type, object_instance = self._resolve_write_target(
            self._get_point()
        )
        await _write_client_point_property(
            app, address, object_type, object_instance, "relinquishDefault", value
        )
        self._start_readback(app, address, object_type, object_instance)
        _LOGGER.debug("Wrote relinquishDefault for %s", self._point_key)

    async def async_set_out_of_service(self, enabled: bool) -> None:
        """Write outOfService to the device and refresh the cached status.

        Called by the bacnet_hub.set_out_of_service service. Inputs are the
        main use case (their presentValue becomes writable while out of
        service), so there is no commandability gate; a device that does not
        allow the write answers with an error that is reported verbatim.
        """
        point = self._get_point()
        if not point:
            raise HomeAssistantError(f"{self.entity_id}: point payload unavailable")
        app, address, object_type, object_instance = self._resolve_write_target(point)
        try:
            updates = await _async_set_point_out_of_service(
                app, address, object_type, object_instance, bool(enabled)
            )
        except HomeAssistantError as err:
            raise HomeAssistantError(f"{self.entity_id}: {err}") from err
        if updates:
            self._update_point_cache(updates)
        _LOGGER.debug(
            "Set outOfService=%s for %s", bool(enabled), self._point_key
        )

    async def async_set_present_value(self, value: Any) -> None:
        """Write presentValue from the bacnet_hub.set_present_value service.

        Works on every point type, including inputs: their presentValue is
        writable while the object is out of service, which is the simulation
        use case. Commandable points are written at the configured priority,
        all others without one. The device's answer to a write it does not
        allow is reported verbatim.
        """
        point = self._get_point()
        if not point:
            raise HomeAssistantError(f"{self.entity_id}: point payload unavailable")
        try:
            converted = _coerce_present_value(point, value)
        except ServiceValidationError as err:
            raise ServiceValidationError(f"{self.entity_id}: {err}") from err
        try:
            await self._async_write_point(converted, optimistic=True)
        except HomeAssistantError as err:
            raise HomeAssistantError(f"{self.entity_id}: {err}") from err
        _LOGGER.debug("Wrote presentValue=%r for %s", converted, self._point_key)


class BacnetClientPointEntityBase(BacnetClientPointBase):
    """Primary point entity base: adds the COV subscription runtime."""

    # Keep the 16-slot priority array out of the recorder database; the
    # attribute would otherwise be written on every state change. How the
    # point is updated is no history either.
    _unrecorded_attributes = frozenset({"priority_array", "update_mode"})

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
        *,
        entity_domain: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain=entity_domain,
        )
        self._unsub_cov_dispatcher: Callable[[], None] | None = None
        self._cov_context: Any | None = None
        self._cov_task: asyncio.Task | None = None
        self._cov_reregister_task: asyncio.Task | None = None
        self._cov_refresh_task: asyncio.Task | None = None
        # Properties covered by an accepted SubscribeCOVProperty; the others
        # keep their polling fallback.
        self._cov_property_active: set[str] = set()
        self._cov_lease_unsub: Callable[[], None] | None = None
        self._cov_lock = asyncio.Lock()
        self._cov_registered = False
        self._cov_last_target: tuple[str, str] | None = None
        self._cov_retry_delay_seconds: float = 10.0
        self._cov_retry_not_before_ts: float = 0.0
        # monotonic time of the last accepted subscribe or renewal
        self._cov_last_renewed_ts: float = 0.0
        self._cov_rescan_not_before_ts: float = 0.0
        self._cov_lifetime: int = CLIENT_COV_LEASE_SECONDS
        self._updates: ClientPointUpdates | None = None
        self._removed = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Register for the bacnet_hub.release service, which resolves its
        # entity targets across platforms via this map.
        self.hass.data.setdefault(DOMAIN, {}).setdefault(
            KEY_CLIENT_POINT_ENTITIES, {}
        )[self.entity_id] = self
        cov_signal = _client_cov_signal(self._entry_id, self._client_id)
        self._unsub_cov_dispatcher = async_dispatcher_connect(
            self.hass,
            cov_signal,
            self._handle_cov_reregister,
        )
        # Polled by the device's central poller while the entity is in Home
        # Assistant; disabled entities are never added, so never polled.
        self._updates = client_updates(
            self.hass, self._entry_id, self._client_id, self._client_instance
        )
        self._updates.register(
            self._point_key,
            _safe_text(self._get_point().get("object_type")) or "",
            self._async_reregister_cov,
        )
        if not point_cov_enabled(self._get_point()):
            self._updates.switch_cov_off(self._point_key)
        self._sync_poll()
        # Subscribe in the background: a network round trip per entity must
        # not delay platform setup (and thereby the HA bootstrap).
        self._start_cov_reregister_task()
        self._handle_points_update()

    async def async_will_remove_from_hass(self) -> None:
        # A subscription waiting for the lock (probe, re-register) must not
        # outlive the entity.
        self._removed = True
        await super().async_will_remove_from_hass()
        entities = self.hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {})
        # Only drop our own registration; a reload may already have replaced it.
        if entities.get(self.entity_id) is self:
            entities.pop(self.entity_id, None)
        if self._updates is not None:
            self._updates.unregister(self._point_key)
            self._updates = None
        if self._unsub_cov_dispatcher is not None:
            self._unsub_cov_dispatcher()
            self._unsub_cov_dispatcher = None
        # A pending re-register must not resurrect the COV subscription after
        # the entity is gone.
        if self._cov_reregister_task is not None and not self._cov_reregister_task.done():
            self._cov_reregister_task.cancel()
        self._cov_reregister_task = None
        # A renewal in flight holds the lock; the device-side cancel below
        # waits for its transaction anyway (see protocol.throttle).
        if self._cov_refresh_task is not None and not self._cov_refresh_task.done():
            self._cov_refresh_task.cancel()
        async with self._cov_lock:
            await self._async_stop_cov_runtime(final=True)

    async def async_release(self, priority: int) -> None:
        """Release the given priority slot: write Null to presentValue.

        Called by the bacnet_hub.release service; the point is re-read right
        after the write so the HA state updates without waiting for COV.
        """
        point = self._get_point()
        if not point:
            raise HomeAssistantError(f"{self.entity_id}: point payload unavailable")
        if not _point_is_commandable(point):
            raise ServiceValidationError(
                f"{self.entity_id}: point has no priority array to release"
            )
        app, address, object_type, object_instance = self._resolve_write_target(point)
        updates = await _async_release_point(
            app, address, object_type, object_instance, int(priority)
        )
        if updates:
            self._update_point_cache(updates)
        # Slow devices ack the write before the array is committed, so the
        # immediate re-read may still return the old slot value; verify with
        # the standard delayed read-back as well. A release that does not
        # change presentValue triggers no COV, so this is the only correction.
        self._schedule_priority_array_refresh(RequestClass.INTERACTIVE)
        _LOGGER.debug(
            "Released %s at priority %s", self._point_key, int(priority)
        )

    @property
    def update_mode(self) -> str:
        """cov, poll (the device declined COV, or COV is off in the point
        settings) or none (not subscribed yet or retrying)."""
        if self._updates is not None and self._updates.in_poll_mode(self._point_key):
            return "poll"
        return "cov" if self._cov_registered else "none"

    def _state_attributes(self, point: dict[str, Any]) -> dict[str, Any]:
        return {**super()._state_attributes(point), "update_mode": self.update_mode}

    def _cov_covers_priority_properties(self) -> bool:
        return set(CLIENT_COV_PROPERTY_SUBSCRIPTIONS_COMMANDABLE) <= self._cov_property_active

    @callback
    def _handle_points_update(self) -> None:
        super()._handle_points_update()
        # The import may have flagged the point missing or listed it again.
        self._sync_poll()

    def _sync_poll(self) -> None:
        """Hand the point's poll streams to the device's poller.

        presentValue/statusFlags: every POLL_SECONDS when the device declined
        the COV subscription, otherwise the control poll next to it.
        priorityArray/relinquishDefault of a commandable point: polled unless
        a priorityArray subscription covers them, since object-wide COV does
        not carry them. A point the device no longer lists is not polled.
        """
        if self._updates is None:
            return
        point = self._get_point()
        objid = _point_object_identifier(point)
        intervals: dict[Stream, float] = {}
        if objid is not None and not point.get(self._POINT_MISSING_KEY):
            intervals[Stream.VALUE] = (
                POLL_SECONDS
                if self._updates.in_poll_mode(self._point_key)
                else CONTROL_POLL_SECONDS
            )
            if _point_has_priority_array(point) and not self._cov_covers_priority_properties():
                intervals[Stream.PRIORITY] = POLL_SECONDS
        self._updates.poll(self._point_key, objid, intervals)

    def _schedule_priority_array_refresh(self, cls: RequestClass) -> None:
        """Schedule a delayed re-read of presentValue/priorityArray/relinquishDefault.

        Triggered by COV presentValue changes and after a release; it does
        not wait for the poll cycle. BACnet sends no COV for the priority
        properties, and the read-back's delay doubles as a debounce for
        bursts.
        """
        point = self._get_point()
        if not _point_has_priority_array(point):
            return
        try:
            app, address, object_type, object_instance = self._resolve_write_target(point)
        except HomeAssistantError:
            return
        if self._readback_task is not None and not self._readback_task.done():
            self._readback_task.cancel()
        self._readback_task = create_logged_task(
            self.hass,
            self._async_readback_present_value(
                app, address, object_type, object_instance, cls
            ),
            logger=_LOGGER,
            message=f"priorityArray refresh for {self._point_key}",
        )

    def _set_client_points_unavailable(
        self, unavailable: bool, *, reason: str | None = None, all_points: bool = False
    ) -> None:
        """Flag this point (or, for device-wide causes, every point of the
        client) as unavailable in the cache and notify the entities.

        Per point by default: one object that cannot be subscribed must not
        take the whole device down.
        """
        point_cache = _client_points_get(self.hass, self._entry_id, self._client_id)
        if not point_cache:
            return
        if all_points:
            selected = point_cache.items()
        else:
            raw = point_cache.get(self._point_key)
            if raw is None:
                return
            selected = [(self._point_key, raw)]

        payload: dict[str, dict[str, Any]] = {}
        changed = False
        for point_key, raw_point in selected:
            point = dict(raw_point or {})
            prev_unavailable = bool(point.get(self._POINT_UNAVAILABLE_KEY, False))
            if prev_unavailable != unavailable:
                point[self._POINT_UNAVAILABLE_KEY] = unavailable
                changed = True

            if unavailable:
                reason_text = str(reason or "cov_register_failed")
                if str(point.get(self._POINT_UNAVAILABLE_REASON_KEY) or "") != reason_text:
                    point[self._POINT_UNAVAILABLE_REASON_KEY] = reason_text
                    changed = True
            else:
                if self._POINT_UNAVAILABLE_REASON_KEY in point:
                    point.pop(self._POINT_UNAVAILABLE_REASON_KEY, None)
                    changed = True

            payload[str(point_key)] = point

        if not changed:
            return

        _client_points_set(self.hass, self._entry_id, self._client_id, payload)
        if all_points:
            async_dispatcher_send(
                self.hass, _client_points_signal(self._entry_id, self._client_id)
            )
        else:
            self._notify_point()

    @callback
    def _handle_cov_reregister(self) -> None:
        """Client signal (I-Am, rescan, address change).

        A device that just announced itself may have rebooted and dropped
        every subscription while the hub still holds a live context. Renew
        in place instead of doing nothing; a renewal the device does not
        answer falls back to the full re-subscribe. A polled point waits for
        the device's probe (see client_updates).
        """
        if self._updates is not None and self._updates.in_poll_mode(self._point_key):
            return
        if self._cov_registered and self._cov_context is not None:
            if time.monotonic() - self._cov_last_renewed_ts < CLIENT_COV_IAM_REFRESH_MIN_SECONDS:
                return
            self._start_cov_refresh_task()
            return
        self._start_cov_reregister_task()

    def _start_cov_refresh_task(self) -> None:
        if self._cov_refresh_task is not None and not self._cov_refresh_task.done():
            return
        self._cov_refresh_task = create_logged_task(
            self.hass,
            self._async_refresh_cov_lease(),
            logger=_LOGGER,
            message=f"COV lease refresh for {self._point_key}",
        )

    def _schedule_cov_retry(self, delay: float) -> None:
        """Retry a failed registration after ``delay`` seconds."""
        if self._cov_lease_unsub is not None:
            try:
                self._cov_lease_unsub()
            except Exception:
                pass
            self._cov_lease_unsub = None

        @callback
        def _retry_due(_now) -> None:
            self._cov_lease_unsub = None
            self._start_cov_reregister_task()

        self._cov_lease_unsub = async_call_later(self.hass, delay, _retry_due)

    def _start_cov_reregister_task(self) -> None:
        if self._cov_reregister_task is not None and not self._cov_reregister_task.done():
            return
        self._cov_reregister_task = create_logged_task(
            self.hass,
            self._async_reregister_cov(),
            logger=_LOGGER,
            message=f"COV re-register for {self._point_key}",
        )

    async def _async_reregister_cov(self) -> None:
        try:
            await self._async_register_cov()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Subscribe failures are handled with backoff inside
            # _async_register_cov; anything reaching here is unexpected.
            _LOGGER.warning("COV registration failed for %s", self._point_key, exc_info=True)

    async def _async_stop_cov_runtime(self, *, final: bool = False) -> None:
        if self._cov_lease_unsub is not None:
            try:
                self._cov_lease_unsub()
            except Exception:
                pass
            self._cov_lease_unsub = None
        if self._cov_refresh_task is not None and not self._cov_refresh_task.done():
            if self._cov_refresh_task is not asyncio.current_task():
                self._cov_refresh_task.cancel()
        self._cov_refresh_task = None
        if self._cov_task is not None and not self._cov_task.done():
            self._cov_task.cancel()
            try:
                await self._cov_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._cov_task = None
        if self._cov_context is not None:
            await self._async_cleanup_cov_context(self._cov_context, final=final)
        self._cov_context = None
        self._cov_property_active = set()
        self._cov_registered = False

    async def _async_cleanup_cov_context(self, context_obj: Any, *, final: bool = False) -> None:
        """Cancel the subscription on the device.

        __aexit__ returns the device's error response instead of raising.
        """
        try:
            outcome: Any = await context_obj.__aexit__(None, None, None)
        except Exception as err:
            outcome = err
        if outcome is None:
            return
        # unknown-object: the device dropped the object and with it the
        # subscription, so there is nothing left to warn about. No answer:
        # a device that went offline would log once per point.
        kind = classify(outcome)
        quiet = kind in (FailureKind.MISSING, FailureKind.NO_ANSWER)
        log = _LOGGER.warning if final and not quiet else _LOGGER.debug
        log(
            "COV cancel for %s %s (%s); the device keeps the subscription "
            "until its lease expires",
            self._point_key,
            "not answered" if kind is FailureKind.NO_ANSWER else "not accepted",
            "no response" if isinstance(outcome, TimeoutError) else outcome,
        )

    async def _async_register_cov(self) -> None:
        try:
            await self._async_subscribe_cov()
        finally:
            self._sync_poll()
            attributes = getattr(self, "_attr_extra_state_attributes", None) or {}
            if (
                self.platform is not None
                and not self._removed
                and attributes.get("update_mode") != self.update_mode
            ):
                self._handle_points_update()

    async def _async_subscribe_cov(self) -> None:
        point = self._get_point()
        object_identifier = _safe_text(point.get("object_identifier"))
        address = _safe_text(point.get("client_address"))
        if not object_identifier or not address:
            self._set_client_points_unavailable(True, reason="cov_target_missing")
            return
        if point.get(self._POINT_MISSING_KEY):
            # The device no longer lists this object; do not keep subscribing
            # and do not trigger rescans. bacnet_hub.remove_missing_points
            # cleans such points up, a later import that lists the object
            # again clears the flag.
            self._cov_registered = False
            self._set_client_points_unavailable(True, reason="object_missing")
            if self._updates is not None:
                self._updates.cov_result(self._point_key, FailureKind.MISSING)
            return
        if not point_cov_enabled(point):
            # COV is off in the point settings: the poller reads the point.
            self._cov_registered = False
            return
        now = time.monotonic()
        target = (str(address), str(object_identifier))
        if self._cov_last_target != target:
            self._cov_last_target = target
            self._cov_retry_not_before_ts = 0.0
            self._cov_retry_delay_seconds = 10.0
        elif self._cov_registered and self._cov_context is not None:
            # Already subscribed to this target and the lease is renewed in
            # place; a rescan must not tear the subscription down.
            return
        if now < self._cov_retry_not_before_ts:
            return

        server = self.hass.data.get(DOMAIN, {}).get("servers", {}).get(self._entry_id)
        app = getattr(server, "app", None) if server is not None else None
        if app is None:
            self._set_client_points_unavailable(
                True, reason="bacnet_app_unavailable", all_points=True
            )
            return

        if _hub_cov_registry(app) is None:
            self._cov_registered = False
            self._set_client_points_unavailable(True, reason="cov_not_supported", all_points=True)
            return

        process_id = _cov_process_identifier(getattr(server, "instance", None))
        async with self._cov_lock:
            if self._removed:
                return
            await self._async_stop_cov_runtime()

            # Spread the renewals of points subscribed together.
            self._cov_lifetime = CLIENT_COV_LEASE_SECONDS + random.randrange(
                CLIENT_COV_LEASE_JITTER_SECONDS
            )
            updates = self._updates
            async with (
                updates.subscribe_slot(self._point_key)
                if updates is not None
                else contextlib.nullcontext()
            ) as assumed:
                if self._removed:
                    return
                if assumed is not None:
                    # The device's last answers decline it already.
                    opened_context, last_err = None, None
                else:
                    opened_context, last_err = await _open_cov_subscription_context(
                        app,
                        address=address,
                        object_identifier=object_identifier,
                        process_id=process_id,
                        lifetime=self._cov_lifetime,
                    )
            self._cov_context = opened_context
            self._cov_registered = False
            kind = assumed if last_err is None else classify(last_err)
            if updates is not None and (kind is not None or opened_context is not None):
                updates.cov_result(self._point_key, kind)
            if kind in COV_REFUSALS:
                # Polled from now on (see _sync_poll) and available while it
                # answers; the device's probe subscribes it again.
                _LOGGER.debug(
                    "COV subscription for %s declined (%s); polling it",
                    object_identifier,
                    "assumed" if last_err is None else last_err,
                )
                self._cov_retry_not_before_ts = 0.0
                self._cov_retry_delay_seconds = 10.0
                if last_err is not None:
                    # The device answered; an assumed refusal says nothing
                    # about it, the polls decide.
                    self._set_client_points_unavailable(False)
                return
            if last_err is not None and classify(last_err) is FailureKind.MISSING:
                _LOGGER.info(
                    "Device %s no longer has %s; marking the point as missing",
                    self._client_instance,
                    object_identifier,
                )
                self._update_point_cache(
                    {
                        self._POINT_MISSING_KEY: True,
                        self._POINT_UNAVAILABLE_KEY: True,
                        self._POINT_UNAVAILABLE_REASON_KEY: "object_missing",
                    }
                )
                return
            if last_err is not None:
                exc_info = (type(last_err), last_err, last_err.__traceback__)
                _LOGGER.debug(
                    "COV subscribe failed for %s (%s)",
                    object_identifier,
                    address,
                    exc_info=exc_info,
                )
                if updates is not None and updates.in_poll_mode(self._point_key):
                    # Probe not answered: the point stays polled and its
                    # polls decide whether it is available.
                    return
                now_fail = time.monotonic()
                retry_delay = self._cov_retry_delay_seconds
                if isinstance(last_err, PeerSilentError):
                    # Not sent: the device stayed silent on an earlier
                    # request. That says nothing new about it, so the backoff
                    # stays and no rescan is asked for; try again once the
                    # device may be asked again.
                    retry_delay = max(retry_delay, last_err.retry_after)
                else:
                    self._cov_retry_delay_seconds = min(retry_delay * 2.0, 300.0)
                    if now_fail >= self._cov_rescan_not_before_ts:
                        self._cov_rescan_not_before_ts = now_fail + 10.0
                        async_dispatcher_send(
                            self.hass,
                            _client_rescan_signal(self._entry_id),
                            {"instance": self._client_instance},
                        )
                self._cov_retry_not_before_ts = now_fail + retry_delay
                self._set_client_points_unavailable(True, reason="cov_register_failed")
                # Retry on our own instead of waiting for the next I-Am or
                # the 15-minute rescan.
                self._schedule_cov_retry(retry_delay + 0.5)
                return

            if self._cov_context is None:
                self._set_client_points_unavailable(True, reason="cov_register_failed")
                return

            self._cov_registered = True
            self._cov_last_renewed_ts = time.monotonic()
            self._cov_retry_not_before_ts = 0.0
            self._cov_retry_delay_seconds = 10.0
            self._set_client_points_unavailable(False)

            # Consume notifications from now on: the object subscription is
            # live, and the property subscriptions below must not delay it.
            self._cov_task = create_logged_task(
                self.hass,
                self._async_cov_receive_loop(),
                logger=_LOGGER,
                message=f"COV receive loop for {self._point_key}",
            )

            wanted = (
                list(CLIENT_COV_PROPERTY_SUBSCRIPTIONS_COMMANDABLE)
                if _point_has_priority_array(point)
                else []
            )
            unsupported = _client_cov_unsupported(self.hass, self._entry_id, self._client_id)
            active: set[str] = set()
            for wanted_property in wanted:
                key = _cov_unsupported_key(object_identifier, wanted_property)
                if key in unsupported:
                    continue
                err = await _open_cov_property_subscription(
                    self._cov_context, wanted_property
                )
                if err is None:
                    active.add(wanted_property)
                    continue
                kind = classify(err)
                no_answer = kind is FailureKind.NO_ANSWER
                if kind in (FailureKind.UNSUPPORTED, FailureKind.REJECTED):
                    # Only a refusal proves the device cannot do it; a
                    # timeout, a full COV table or a missing object is
                    # retried on the next registration.
                    unsupported.add(key)
                _LOGGER.info(
                    "Device %s %s SubscribeCOVProperty %s for %s objects (%s); "
                    "falling back to polling for it",
                    self._client_instance,
                    "did not answer" if no_answer else "declined",
                    wanted_property,
                    key.split(":", 1)[0],
                    "no response" if isinstance(err, TimeoutError) else err,
                )
            self._cov_property_active = active
            _LOGGER.debug(
                "COV subscribed for %s (%s): %s, properties %s",
                object_identifier,
                address,
                "confirmed" if self._cov_context.issue_confirmed_notifications else "unconfirmed",
                sorted(active) or "none",
            )
            self._schedule_cov_lease_refresh()

    def _schedule_cov_lease_refresh(self) -> None:
        if self._cov_lease_unsub is not None:
            try:
                self._cov_lease_unsub()
            except Exception:
                pass
            self._cov_lease_unsub = None

        # Renew in place before the lease expires (at CLIENT_COV_RENEW_FACTOR
        # of the lifetime): the same process id and object are re-subscribed,
        # which the device treats as a renewal of the existing entry.
        delay = max(30.0, float(self._cov_lifetime) * float(CLIENT_COV_RENEW_FACTOR))

        @callback
        def _lease_due(_now) -> None:
            self._cov_lease_unsub = None
            self._start_cov_refresh_task()

        self._cov_lease_unsub = async_call_later(self.hass, delay, _lease_due)

    async def _async_refresh_cov_lease(self) -> None:
        async with self._cov_lock:
            context = self._cov_context
            if context is None or not self._cov_registered:
                return
            try:
                await _async_refresh_cov_subscription(context)
            except (ErrorRejectAbortNack, Exception) as err:
                _LOGGER.debug(
                    "COV renewal for %s failed (%s); re-subscribing",
                    self._point_key,
                    str(err) or type(err).__name__,
                )
                # The device may have rebooted and lost the subscription;
                # without this the full re-subscribe would see a "healthy"
                # registration and return early.
                self._cov_registered = False
            else:
                self._cov_last_renewed_ts = time.monotonic()
                self._schedule_cov_lease_refresh()
                return
        # Renewal declined or unanswered: full re-subscribe with backoff.
        self._start_cov_reregister_task()

    async def _async_cov_receive_loop(self) -> None:
        while True:
            context = self._cov_context
            if context is None:
                return
            try:
                prop, value = await context.get_value()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._cov_registered = False
                self._set_client_points_unavailable(True, reason="cov_receive_failed")
                self._handle_points_update()
                _LOGGER.debug("COV receive loop failed for %s", self._point_key, exc_info=True)
                return

            if isinstance(value, Exception):
                # bacpypes3 hands back a DecodingError instead of raising when
                # it cannot resolve the property type; never cache that.
                _LOGGER.debug(
                    "Undecodable COV value for %s/%s: %s", self._point_key, prop, value
                )
                continue

            key = property_name(prop)
            if key not in {
                "presentValue",
                "statusFlags",
                "priorityArray",
                "description",
                "objectName",
                "stateText",
                "activeText",
                "inactiveText",
            }:
                continue

            point = self._get_point()
            if not point:
                continue

            if key == "presentValue":
                point["present_value"] = value
            elif key == "statusFlags":
                names = parse_status_flag_names(value)
                if names is None:
                    continue
                point["status_flags"] = names
            elif key == "priorityArray":
                priority_array = parse_priority_array(value)
                if priority_array is None:
                    continue
                point["priority_array"] = priority_array
            elif key == "description":
                point["description"] = _safe_text(value)
            elif key == "objectName":
                point["object_name"] = _safe_text(value)
            elif key == "stateText":
                if isinstance(value, (list, tuple)):
                    point["state_text"] = [str(item) for item in value]
                else:
                    try:
                        point["state_text"] = [str(item) for item in list(value)]
                    except Exception:
                        pass
            elif key == "activeText":
                point["active_text"] = _safe_text(value)
            elif key == "inactiveText":
                point["inactive_text"] = _safe_text(value)

            if key in _COV_POLLED_STREAMS:
                self._touch_poll(_COV_POLLED_STREAMS[key])
            _client_points_set(
                self.hass,
                self._entry_id,
                self._client_id,
                {self._point_key: point},
            )
            self._notify_point()

            if key == "presentValue" and not self._cov_covers_priority_properties():
                self._schedule_priority_array_refresh(RequestClass.INTERACTIVE)


class BacnetClientPointSensor(BacnetClientPointEntityBase, SensorEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="sensor",
        )
        self._attr_native_value: StateType = None
        self._attr_native_unit_of_measurement: str | None = None
        self._attr_device_class: SensorDeviceClass | None = None
        self._attr_state_class: SensorStateClass | None = None
        self._attr_extra_state_attributes: dict[str, Any] = {}

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        if str(point.get("type_slug") or "") in MULTI_STATE_SLUGS:
            self._apply_multi_state(point)
            return
        unit = point_unit(point.get("unit"))
        self._attr_native_unit_of_measurement = unit.unit
        self._attr_device_class = unit.device_class
        native_value = _point_native_value_from_payload(point)
        self._attr_state_class = None
        if str(point.get("type_slug") or "") in {"ai", "ao", "av"} and isinstance(native_value, (int, float)):
            self._attr_state_class = sensor_state_class(
                unit.device_class, point_overrides(point).get(STATE_CLASS)
            )
        self._attr_native_value = native_value

    def _apply_multi_state(self, point: dict[str, Any]) -> None:
        """An enum sensor of the state texts; the state number without them."""
        options = _multi_state_options(point)
        self._attr_native_unit_of_measurement = None
        self._attr_state_class = None
        self._attr_device_class = SensorDeviceClass.ENUM if options else None
        self._attr_options = options or None
        self._attr_native_value = (
            _multi_state_option(point, options)
            if options
            else _point_native_value_from_payload(point)
        )


class BacnetClientPointBinarySensor(BacnetClientPointEntityBase, BinarySensorEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="binary_sensor",
        )
        self._attr_is_on: bool | None = None
        self._attr_extra_state_attributes: dict[str, Any] = {}

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        self._attr_is_on = _point_is_on(point)


class BacnetClientPointNumber(BacnetClientPointEntityBase, NumberEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_step = 0.1

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="number",
        )
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._attr_device_class: NumberDeviceClass | None = None

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        unit = point_unit(point.get("unit"))
        self._attr_native_unit_of_measurement = unit.unit
        self._attr_device_class = number_device_class(unit)
        value = point.get("present_value")
        try:
            self._attr_native_value = round(float(value), 1) if value is not None else None
        except Exception:
            self._attr_native_value = None
        # Limits and step from the device; HA's defaults (0..100, 0.1) apply
        # when the object does not report them, also after it stopped.
        low = _to_float(point.get("min_pres_value"))
        high = _to_float(point.get("max_pres_value"))
        if low is not None and high is not None and low < high:
            self._attr_native_min_value = low
            self._attr_native_max_value = high
        else:
            self._attr_native_min_value = DEFAULT_MIN_VALUE
            self._attr_native_max_value = DEFAULT_MAX_VALUE
        resolution = _to_float(point.get("resolution"))
        self._attr_native_step = resolution if resolution and resolution > 0 else 0.1

    async def async_set_native_value(self, value: float) -> None:
        await self._async_write_present_value(round(float(value), 1))


class BacnetClientPointSwitch(BacnetClientPointEntityBase, SwitchEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="switch",
        )
        self._attr_is_on: bool = False

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        value = _point_is_on(point)
        self._attr_is_on = bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_write_present_value(1)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_write_present_value(0)


class BacnetClientPointSelect(BacnetClientPointEntityBase, SelectEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="select",
        )
        self._attr_options: list[str] = []
        self._attr_current_option: str | None = None

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        self._attr_options = _multi_state_options(point)
        self._attr_current_option = _multi_state_option(point, self._attr_options)

    async def async_select_option(self, option: str) -> None:
        point = self._get_point()
        texts = point.get("state_text")
        options = list(self.options or [])
        value_index: int | None = None
        if option in options:
            value_index = options.index(option) + 1
        elif isinstance(texts, (list, tuple)):
            normalized = [str(item).strip() for item in texts]
            if option in normalized:
                value_index = normalized.index(option) + 1
        if value_index is None:
            maybe_int = _to_int(option)
            if maybe_int is None:
                raise HomeAssistantError(f"Unsupported option: {option}")
            value_index = int(maybe_int)
        await self._async_write_present_value(int(value_index))


class BacnetClientPointText(BacnetClientPointEntityBase, TextEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        point_key: str,
    ) -> None:
        super().__init__(
            hass,
            entry_id,
            client_id,
            client_instance,
            point_key,
            entity_domain="text",
        )
        self._attr_native_value: str | None = None

    def _apply_point_state(self, point: dict[str, Any]) -> None:
        value = _point_native_value_from_payload(point)
        self._attr_native_value = None if value is None else str(value)

    async def async_set_value(self, value: str) -> None:
        point = self._get_point()
        if not _point_is_writable(point):
            raise HomeAssistantError("Point is read-only")
        await self._async_write_present_value(str(value))

