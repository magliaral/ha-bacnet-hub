"""Alarms of the imported BACnet devices.

Per device the hub asks for the objects whose event state is not normal or
that wait for an acknowledgment (GetEventInformation, protocol.events):

* ``ALARM_FIRST_RUN_SECONDS`` after the points were imported, then every
  ``ALARM_POLL_SECONDS``;
* ``ALARM_TRIGGER_SECONDS`` after the in-alarm status flag of one of its
  points changed (COV or poll); flags that change together cause one query.

A device that rejects the service as unrecognized or denies it is not asked
again until its firmware changes or it comes back after being unreachable.
A query without an answer is retried later, the interval doubling up to
``ALARM_BACKOFF_MAX_SECONDS``.

Each device has an alarm entity (on while an object is not normal) and an
entity with the number of active alarms and their list. Objects whose
in-alarm flag is set count as well, also for devices without the service.
After the first answer of a device since the start, every change of an
object's event state or of its unacknowledged transitions fires the
``bacnet_hub_alarm`` event.

``AlarmMonitor.async_acknowledge`` acknowledges the unacknowledged
transitions of objects, one AcknowledgeAlarm each, never repeated.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from bacpypes3.apdu import ErrorRejectAbortNack
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory
from homeassistant.helpers.event import async_call_later

from .client_runtime import (
    _client_cache_get,
    _client_device_info,
    _client_instance_for,
    _client_points_get,
    _cov_process_identifier,
    _device_failure,
    _doi_entity_id,
    _point_platform,
    _point_unique_id,
    _registry_device,
    _safe_text,
    alarm_flag_signal,
    point_in_alarm,
)
from .const import CONF_INSTANCE, DOMAIN, POINT_MISSING_KEY, client_display_name
from .helpers.tasks import create_logged_task
from .protocol.errors import FailureKind, classify
from .protocol.events import (
    FAULT,
    LIFE_SAFETY_ALARM,
    NORMAL,
    TRANSITIONS,
    EventInformationUnsupported,
    EventSummary,
    acknowledge_alarm,
    read_event_information,
    timestamp_text,
)
from .protocol.throttle import PeerSilentError, RequestClass, RequestDropped, request_class

_LOGGER = logging.getLogger(__name__)

ALARM_FIRST_RUN_SECONDS = 10.0
ALARM_POLL_SECONDS = 300.0
ALARM_TRIGGER_SECONDS = 2.0
ALARM_BACKOFF_MAX_SECONDS = 1800.0
MAX_LISTED_ALARMS = 50
EVENT_ALARM = f"{DOMAIN}_alarm"
ACK_SOURCE = "Home Assistant"
# Life safety (fire, smoke control) is acknowledged where the alarm system
# is operated, not from Home Assistant.
LIFE_SAFETY_TYPES = frozenset({"life-safety-point", "life-safety-zone"})
KEY_ALARM_MONITOR = "alarm_monitor"
# Translation keys of the device alarm entities.
ALARM_KEY, ACTIVE_ALARMS_KEY = "alarm", "active_alarms"
DEVICE_ALARM_KEYS = frozenset({ALARM_KEY, ACTIVE_ALARMS_KEY})


class AlarmsNotRead(Exception):
    """The device did not answer the alarm query."""


def alarm_monitor(hass: HomeAssistant, entry_id: str) -> AlarmMonitor | None:
    return hass.data.get(DOMAIN, {}).get(KEY_ALARM_MONITOR, {}).get(entry_id)


def alarm_signal(entry_id: str, client_id: str) -> str:
    return f"{DOMAIN}_alarms_{entry_id}_{client_id}"


def is_life_safety(summary: EventSummary) -> bool:
    return (
        str(summary.object_identifier[0]) in LIFE_SAFETY_TYPES
        or summary.event_state == LIFE_SAFETY_ALARM
    )


@dataclass(frozen=True)
class Alarm:
    """An object of a device that is not normal or waits for an
    acknowledgment."""

    object: str
    # None: only the point's in-alarm flag tells, the device was not asked
    # or does not answer the query.
    event_state: str | None
    unacknowledged: tuple[str, ...] = ()
    time: str | int | None = None
    priority: int | None = None

    @property
    def active(self) -> bool:
        return self.event_state != NORMAL


def _alarm(summary: EventSummary) -> Alarm:
    transition = summary.transition
    return Alarm(
        object=str(summary.object_identifier),
        event_state=summary.event_state,
        unacknowledged=summary.unacknowledged,
        time=timestamp_text(summary.timestamps[transition]),
        priority=summary.priorities[transition],
    )


def _point_object(point: dict[str, Any]) -> str | None:
    object_type = str(point.get("object_type") or "").strip()
    try:
        return f"{object_type},{int(point.get('object_instance'))}" if object_type else None
    except (TypeError, ValueError):
        return None


@dataclass
class _Pending:
    """A requested query that has not started yet."""

    task: asyncio.Task[None] | None = None


@dataclass
class _Device:
    supported: bool | None = None
    summaries: dict[str, EventSummary] = field(default_factory=dict)
    complete: bool = True
    # The first answer since the start sets the baseline: no events for it.
    answered: bool = False
    # Delay of the next retry after a query without an answer; above
    # ALARM_POLL_SECONDS while the device does not answer.
    retry_delay: float = ALARM_POLL_SECONDS
    # The last off-normal event state seen per listed object, to acknowledge
    # its to-offnormal transition after it returned to normal.
    offnormal: dict[str, str] = field(default_factory=dict)
    runs: int = 0
    failed_runs: int = 0
    last_run: float | None = None


class AlarmMonitor:
    """Alarm queries of one config entry, per device; at most one query at a
    time per device, a further request waits for it and reads afresh."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._clock = clock
        self._devices: dict[str, _Device] = {}
        self._timers: dict[str, Callable[[], None]] = {}
        self._due: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._ack_locks: dict[str, asyncio.Lock] = {}
        # A requested query that has not started yet; joined by new requests.
        self._waiting: dict[str, _Pending] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = False
        self._unsub_flags = async_dispatcher_connect(
            hass, alarm_flag_signal(entry_id), self._flag_changed
        )

    # ----- schedule

    def device_imported(self, client_id: str) -> None:
        """Points of the device were imported: ask soon."""
        self._schedule(client_id, ALARM_FIRST_RUN_SECONDS)

    def reset(self, client_id: str) -> None:
        """The device has new firmware or is back: it may offer the service
        now; ask soon."""
        device = self._devices.get(client_id)
        if device is not None:
            device.supported = None
            device.retry_delay = ALARM_POLL_SECONDS
        self._schedule(client_id, ALARM_FIRST_RUN_SECONDS)

    @callback
    def _flag_changed(self, client_id: str) -> None:
        async_dispatcher_send(self._hass, alarm_signal(self._entry_id, client_id))
        device = self._devices.get(client_id)
        # A device that does not answer keeps its backoff.
        if device is None or (
            device.supported is not False and device.retry_delay <= ALARM_POLL_SECONDS
        ):
            self._schedule(client_id, ALARM_TRIGGER_SECONDS)

    def _schedule(self, client_id: str, delay: float, *, replace: bool = False) -> None:
        """Run in ``delay`` seconds unless a run is due earlier (or, with
        ``replace``, in any case)."""
        due = self._due.get(client_id)
        if self._stopped or (not replace and due is not None and due <= self._clock() + delay):
            return
        unsub = self._timers.pop(client_id, None)
        if unsub is not None:
            unsub()
        self._due[client_id] = self._clock() + delay
        self._timers[client_id] = async_call_later(
            self._hass, delay, partial(self._timer_due, client_id)
        )

    @callback
    def _timer_due(self, client_id: str, _now: Any) -> None:
        self._timers.pop(client_id, None)
        self._due.pop(client_id, None)
        self.request(client_id)

    def request(
        self, client_id: str, cls: RequestClass = RequestClass.POLL
    ) -> asyncio.Task[None] | None:
        """Query the device; a query that waits for the running one is
        joined. None once stopped."""
        if self._stopped:
            return None
        waiting = self._waiting.get(client_id)
        if waiting is not None and waiting.task is not None:
            return waiting.task
        # The task may start right away (eagerly) and leave the waiting
        # state before create_logged_task returns.
        pending = self._waiting[client_id] = _Pending()
        pending.task = create_logged_task(
            self._hass,
            self._run(client_id, cls, pending),
            logger=_LOGGER,
            message=f"Alarm query of {client_id}",
            task_set=self._tasks,
        )
        return pending.task

    def stop(self) -> None:
        self._stopped = True
        self._unsub_flags()
        for unsub in self._timers.values():
            unsub()
        self._timers.clear()
        self._due.clear()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._waiting.clear()
        store = self._hass.data.get(DOMAIN, {}).get(KEY_ALARM_MONITOR, {})
        if store.get(self._entry_id) is self:
            del store[self._entry_id]

    # ----- queries

    async def _run(self, client_id: str, cls: RequestClass, pending: _Pending) -> None:
        lock = self._locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            if self._waiting.get(client_id) is pending:
                del self._waiting[client_id]
            if self._stopped:
                return
            device = self._devices.setdefault(client_id, _Device())
            if device.supported is False:
                return
            device.runs += 1
            device.last_run = self._clock()
            # The next query, also after an unexpected failure; none for a
            # device without the service.
            next_run: float | None = ALARM_POLL_SECONDS
            backoff = False
            try:
                summaries, complete = await self._read(client_id, cls)
                device.supported = True
                device.retry_delay = ALARM_POLL_SECONDS
                self._apply(client_id, device, summaries, complete)
            except EventInformationUnsupported:
                next_run = None
                device.supported = False
                device.summaries.clear()
                _LOGGER.info(
                    "%s does not report its alarms (GetEventInformation); "
                    "only the in-alarm flags of its points count",
                    self._device_label(client_id),
                )
            except AlarmsNotRead:
                device.failed_runs += 1
                next_run = device.retry_delay
                device.retry_delay = min(next_run * 2, ALARM_BACKOFF_MAX_SECONDS)
                # Also over a flag change during the query.
                backoff = True
                _LOGGER.debug("Alarms of %s not read: no answer", client_id)
            finally:
                if next_run is not None:
                    self._schedule(client_id, next_run, replace=backoff)
                # Also without an answer: the points' in-alarm flags may have
                # changed since the entities last looked.
                async_dispatcher_send(self._hass, alarm_signal(self._entry_id, client_id))

    def _target(self, client_id: str) -> tuple[Any, str] | None:
        server = self._hass.data.get(DOMAIN, {}).get("servers", {}).get(self._entry_id)
        app = getattr(server, "app", None)
        address = next(
            (
                text
                for point in _client_points_get(self._hass, self._entry_id, client_id).values()
                if (text := _safe_text((point or {}).get("client_address")))
            ),
            None,
        )
        return None if app is None or address is None else (app, address)

    async def _read(
        self, client_id: str, cls: RequestClass
    ) -> tuple[list[EventSummary], bool]:
        target = self._target(client_id)
        if target is None:
            raise AlarmsNotRead
        app, address = target
        try:
            with request_class(cls):
                return await read_event_information(app, address)
        except EventInformationUnsupported:
            raise
        except (PeerSilentError, RequestDropped, ErrorRejectAbortNack, TimeoutError, TypeError) as err:
            # TypeError: an answer of another kind than the ACK.
            raise AlarmsNotRead from err

    def _apply(
        self, client_id: str, device: _Device, summaries: list[EventSummary], complete: bool
    ) -> None:
        """Take the answer and fire an event for each changed object."""
        new = {
            str(summary.object_identifier): summary
            for summary in summaries
            if summary.event_state != NORMAL or summary.unacknowledged
        }
        if not complete:
            # An object the answer does not list may lie beyond its last
            # page: it is not known to be normal.
            for key, summary in device.summaries.items():
                new.setdefault(key, summary)
        old = device.summaries
        if device.answered:
            for key in sorted(set(old) | set(new)):
                before, after = old.get(key), new.get(key)
                if _event_key(before) != _event_key(after):
                    self._fire(client_id, key, before, after)
        device.summaries = new
        device.complete = complete
        device.answered = True
        offnormal = {key: state for key, state in device.offnormal.items() if key in new}
        for key, summary in new.items():
            if summary.event_state not in (NORMAL, FAULT):
                offnormal[key] = summary.event_state
        device.offnormal = offnormal

    def _fire(
        self,
        client_id: str,
        key: str,
        before: EventSummary | None,
        after: EventSummary | None,
    ) -> None:
        alarm = _alarm(after) if after is not None else Alarm(key, NORMAL)
        point = self._points_by_object(client_id).get(key)
        registry_device = _registry_device(
            dr.async_get(self._hass), (DOMAIN, client_id), self._entry_id
        )
        self._hass.bus.async_fire(
            EVENT_ALARM,
            {
                "device_id": registry_device.id if registry_device else None,
                "device_instance": self._instance(client_id),
                **self._alarm_data(client_id, alarm, point),
                "previous_event_state": before.event_state if before is not None else NORMAL,
            },
        )

    # ----- views

    def _instance(self, client_id: str) -> int:
        return _client_instance_for({}, client_id)

    def _device_label(self, client_id: str) -> str:
        name = _client_cache_get(self._hass, self._entry_id, client_id).get("name")
        return str(name or client_display_name(self._instance(client_id)))

    def _points_by_object(self, client_id: str) -> dict[str, dict[str, Any]]:
        points: dict[str, dict[str, Any]] = {}
        for point in _client_points_get(self._hass, self._entry_id, client_id).values():
            point = point or {}
            key = _point_object(point)
            if key is not None and not point.get(POINT_MISSING_KEY):
                points[key] = point
        return points

    def _alarm_data(
        self, client_id: str, alarm: Alarm, point: dict[str, Any] | None
    ) -> dict[str, Any]:
        entity_id = name = None
        if point is not None:
            name = _safe_text(point.get("description")) or _safe_text(point.get("object_name"))
            entity_id = er.async_get(self._hass).async_get_entity_id(
                _point_platform(point),
                DOMAIN,
                _point_unique_id(
                    self._entry_id,
                    client_id,
                    str(point.get("type_slug") or ""),
                    int(point.get("object_instance") or 0),
                ),
            )
        return {
            "object": alarm.object,
            "entity_id": entity_id,
            "name": name,
            "event_state": alarm.event_state,
            "unacknowledged": list(alarm.unacknowledged),
            "time": alarm.time,
            "priority": alarm.priority,
        }

    def alarms(self, client_id: str) -> list[Alarm]:
        """The device's alarms: what it answered, and the points whose
        in-alarm flag is set but that it did not list (yet). Active ones
        first, then by priority (lower is more urgent)."""
        device = self._devices.get(client_id)
        listed = {} if device is None else {key: _alarm(s) for key, s in device.summaries.items()}
        for key, point in self._points_by_object(client_id).items():
            if key not in listed and point_in_alarm(point):
                listed[key] = Alarm(key, None)
        return sorted(
            listed.values(),
            key=lambda alarm: (
                not alarm.active,
                alarm.priority is None,
                alarm.priority or 0,
                alarm.object,
            ),
        )

    def alarm_attributes(self, client_id: str) -> list[dict[str, Any]]:
        points = self._points_by_object(client_id)
        return [
            self._alarm_data(client_id, alarm, points.get(alarm.object))
            for alarm in self.alarms(client_id)[:MAX_LISTED_ALARMS]
        ]

    def snapshot(self, client_id: str) -> dict[str, Any]:
        device = self._devices.get(client_id) or _Device()
        alarms = self.alarms(client_id)
        now = self._clock()
        due = self._due.get(client_id)
        return {
            "supported": device.supported,
            "runs": device.runs,
            "failed_runs": device.failed_runs,
            "last_run_seconds_ago": None
            if device.last_run is None
            else round(now - device.last_run),
            "next_run_in_seconds": None if due is None else round(max(0.0, due - now)),
            "complete": device.complete,
            "active": sum(alarm.active for alarm in alarms),
            "unacknowledged": sum(bool(alarm.unacknowledged) for alarm in alarms),
        }

    # ----- acknowledgment

    async def async_acknowledge(
        self, client_id: str, objects: list[str] | None
    ) -> dict[str, Any]:
        """Acknowledge every unacknowledged transition of the objects (of
        all objects of the device for None), then query the device again.

        The device's current timestamps are read first: AcknowledgeAlarm
        names the transition by its timestamp. Life-safety alarms are never
        acknowledged; naming one fails the call, the device-wide call skips
        them. Each transition gets exactly one request; calls for the same
        device run one after the other, so two calls cannot both send it.
        ``complete`` is False when the device listed more alarms than the
        hub reads.
        """
        label = self._device_label(client_id)
        if objects is not None:
            objects = list(dict.fromkeys(objects))
            refused = sorted(key for key in objects if key.split(",")[0] in LIFE_SAFETY_TYPES)
            if refused:
                raise _life_safety_refused(refused)
        async with self._ack_locks.setdefault(client_id, asyncio.Lock()):
            outcome, failures = await self._acknowledge_device(client_id, label, objects)
        if outcome["acknowledged"]:
            task = self.request(client_id, RequestClass.INTERACTIVE)
            if task is not None:
                await asyncio.shield(task)
        if failures:
            raise HomeAssistantError("; ".join(str(failure) for failure in failures)) from (
                failures[0]
            )
        return outcome

    async def _acknowledge_device(
        self, client_id: str, label: str, objects: list[str] | None
    ) -> tuple[dict[str, Any], list[HomeAssistantError]]:
        self._check_running(label)
        target = self._target(client_id)
        if target is None:
            raise _device_failure("alarms_not_read", device=label)
        app, address = target
        # Under the query lock: the answer updates the entities as a query
        # does, in order.
        async with self._locks.setdefault(client_id, asyncio.Lock()):
            try:
                with request_class(RequestClass.INTERACTIVE):
                    summaries, complete = await read_event_information(app, address)
            except EventInformationUnsupported as err:
                raise _device_failure("alarms_unsupported", device=label) from err
            except (PeerSilentError, RequestDropped, ErrorRejectAbortNack, TimeoutError, TypeError) as err:
                raise _device_failure("alarms_not_read", device=label) from err
            self._check_running(label)
            device = self._devices.setdefault(client_id, _Device())
            if device.supported is False:
                # It answered after all: query it again from now on.
                self.reset(client_id)
            self._apply(client_id, device, summaries, complete)
            async_dispatcher_send(self._hass, alarm_signal(self._entry_id, client_id))
        by_object = {str(summary.object_identifier): summary for summary in summaries}
        if objects is None:
            chosen = list(by_object.values())
        else:
            chosen = [by_object[key] for key in objects if key in by_object]
            refused = sorted(str(s.object_identifier) for s in chosen if is_life_safety(s))
            if refused:
                raise _life_safety_refused(refused)
        offnormal = device.offnormal
        pid = self._process_identifier()
        acknowledged: list[str] = []
        skipped: list[str] = []
        failures: list[HomeAssistantError] = []
        for summary in chosen:
            key = str(summary.object_identifier)
            if is_life_safety(summary):
                if summary.unacknowledged:
                    skipped.append(key)
                continue
            for transition, acked in enumerate(summary.acknowledged):
                if acked:
                    continue
                # The entry may unload meanwhile: send nothing more then.
                self._check_running(label)
                name = f"{key} {TRANSITIONS[transition]}"
                failure = await self._acknowledge(
                    app, address, summary, transition, name, pid, offnormal.get(key)
                )
                if failure is None:
                    acknowledged.append(name)
                    _LOGGER.debug("Acknowledged %s of %s", name, client_id)
                else:
                    _LOGGER.warning("BACnet alarm acknowledgment failed on %s: %s", label, failure)
                    failures.append(failure)
        outcome = {"acknowledged": acknowledged, "skipped": skipped, "complete": complete}
        return outcome, failures

    @staticmethod
    async def _acknowledge(
        app: Any,
        address: str,
        summary: EventSummary,
        transition: int,
        name: str,
        pid: int,
        offnormal_state: str | None,
    ) -> HomeAssistantError | None:
        """Send one AcknowledgeAlarm; the failure, or None."""
        if summary.timestamps[transition] is None:
            return _device_failure("alarm_ack_rejected", target=name, reason="no timestamp")
        try:
            with request_class(RequestClass.INTERACTIVE):
                await acknowledge_alarm(
                    app,
                    address,
                    summary,
                    transition,
                    process_identifier=pid,
                    source=ACK_SOURCE,
                    offnormal_state=offnormal_state,
                )
        except (PeerSilentError, RequestDropped, ErrorRejectAbortNack, TimeoutError) as err:
            # classify: no answer for the throttle's refusals as well.
            if classify(err) is FailureKind.NO_ANSWER:
                return _device_failure("alarm_ack_no_answer", target=name)
            return _device_failure("alarm_ack_rejected", target=name, reason=str(err))
        except (TypeError, ValueError):
            # The request could not be encoded; nothing was sent.
            return _device_failure("alarm_ack_rejected", target=name, reason="not encodable")
        return None

    def _check_running(self, label: str) -> None:
        if self._stopped:
            raise HomeAssistantError(f"{label}: BACnet hub not running")

    def _process_identifier(self) -> int:
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        merged = {**(entry.data or {}), **(entry.options or {})} if entry is not None else {}
        return _cov_process_identifier(merged.get(CONF_INSTANCE))


def _life_safety_refused(objects: list[str]) -> ServiceValidationError:
    return ServiceValidationError(
        f"{', '.join(objects)}: life-safety alarms are acknowledged at the "
        "alarm system, not from Home Assistant"
    )


def _event_key(summary: EventSummary | None) -> tuple[str, tuple[str, ...]]:
    if summary is None:
        return NORMAL, ()
    return summary.event_state, summary.unacknowledged


# ----- entities


class _DeviceAlarmEntity(Entity):
    """Alarm entity of an imported device."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        key: str,
        domain: str,
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._client_id = client_id
        self._client_instance = int(client_instance)
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}-{client_id}-{key.replace('_', '-')}"
        self.entity_id = _doi_entity_id(self._client_instance, key, network=False, domain=domain)

    @property
    def device_info(self) -> DeviceInfo:
        return _client_device_info(self.hass, self._entry_id, self._client_id, self._client_instance)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, alarm_signal(self._entry_id, self._client_id), self._handle_alarms
            )
        )
        self._apply()

    @callback
    def _handle_alarms(self) -> None:
        self._apply()
        self.async_write_ha_state()

    def _monitor(self) -> AlarmMonitor | None:
        # Lives from the setup of the sensor platform until the entry is
        # unloaded, after its entities are removed.
        return alarm_monitor(self.hass, self._entry_id)

    def _apply(self) -> None:
        raise NotImplementedError


class BacnetDeviceAlarm(_DeviceAlarmEntity, BinarySensorEntity):
    """On while an object of the device is not normal."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int) -> None:
        super().__init__(hass, entry_id, client_id, client_instance, ALARM_KEY, "binary_sensor")

    def _apply(self) -> None:
        monitor = self._monitor()
        alarms = monitor.alarms(self._client_id) if monitor is not None else []
        self._attr_is_on = any(alarm.active for alarm in alarms)


class BacnetDeviceActiveAlarms(_DeviceAlarmEntity, SensorEntity):
    """Number of objects of the device that are not normal; the alarms,
    with those waiting for an acknowledgment, as attributes."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:alarm-light-outline"
    _unrecorded_attributes = frozenset({"alarms"})

    def __init__(self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int) -> None:
        super().__init__(hass, entry_id, client_id, client_instance, ACTIVE_ALARMS_KEY, "sensor")

    def _apply(self) -> None:
        monitor = self._monitor()
        alarms = monitor.alarms(self._client_id) if monitor is not None else []
        self._attr_native_value = sum(alarm.active for alarm in alarms)
        self._attr_extra_state_attributes = {
            "alarms": monitor.alarm_attributes(self._client_id) if monitor is not None else [],
            "unacknowledged": sum(bool(alarm.unacknowledged) for alarm in alarms),
        }
