"""Reconciliation of the imported points' metadata.

Names, descriptions, units, state texts, limits and commandability can
change on a device without a change of its object list, which is all a
rescan looks at. Once an hour, and when the device's button is pressed, the
hub reads them again (ReadPropertyMultiple with the bulk request class, see
protocol.reads) and updates the points in place: the entities show the
changes without a reload. The first run comes after five minutes when a
point was imported without its objectName.

A property the device does not answer keeps its known value; a limit of NaN
counts as not reported, one of infinity as no limit on that side. A change of commandability is applied only while
the point keeps its platform; a change that would move it to another one
waits for the next import, so a run never changes an entity ID.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from functools import partial
from typing import Any

from bacpypes3.primitivedata import ObjectIdentifier
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .client_runtime import (
    IMPORT_READ_BATCH,
    _client_point_signal,
    _client_points_get,
    _fallback_object_name,
    _limit_float,
    _point_has_priority_array,
    _point_is_writable,
    _point_platform,
    _safe_text,
    _state_texts,
    _to_float,
    _to_int,
)
from .const import DOMAIN, POINT_MISSING_KEY
from .helpers.tasks import create_logged_task
from .protocol.reads import PropertyError, ReadResult, device_reader
from .protocol.throttle import PeerSilentError, RequestClass, RequestDropped, request_class
from .protocol.values import parse_priority_array

_LOGGER = logging.getLogger(__name__)

METADATA_SECONDS = 3600.0
# First run after an import that left a point without its objectName.
FIRST_RUN_SECONDS = 300.0

_COMMON = ("objectName", "description")
_ANALOG = ("units", "minPresValue", "maxPresValue", "resolution")
_BINARY = ("activeText", "inactiveText")
_MULTI_STATE = ("stateText", "numberOfStates")
_COMMAND = ("priorityArray",)
# Metadata read per point type: the import's properties without the values
# (presentValue, statusFlags, relinquishDefault), which COV and the poller
# keep current.
METADATA_PROPERTIES: dict[str, tuple[str, ...]] = {
    "ai": _COMMON + _ANALOG,
    "ao": _COMMON + _ANALOG + _COMMAND,
    "av": _COMMON + _ANALOG + _COMMAND,
    "bi": _COMMON + _BINARY,
    "bo": _COMMON + _BINARY + _COMMAND,
    "bv": _COMMON + _BINARY + _COMMAND,
    "mi": _COMMON + _MULTI_STATE,
    "mo": _COMMON + _MULTI_STATE + _COMMAND,
    "mv": _COMMON + _MULTI_STATE + _COMMAND,
    "csv": _COMMON + _COMMAND,
}
_TEXTS = {
    "objectName": "object_name",
    "description": "description",
    "units": "unit",
    "activeText": "active_text",
    "inactiveText": "inactive_text",
}
_LIMITS = {
    "minPresValue": "min_pres_value",
    "maxPresValue": "max_pres_value",
    "resolution": "resolution",
}

# hass.data[DOMAIN] key: entry id -> MetadataSync
KEY_METADATA_SYNC = "metadata_sync"


class MetadataNotRead(Exception):
    """The device answered none of the metadata reads."""


def metadata_sync(hass: HomeAssistant, entry_id: str) -> MetadataSync | None:
    return hass.data.get(DOMAIN, {}).get(KEY_METADATA_SYNC, {}).get(entry_id)


def name_missing(point: dict[str, Any]) -> bool:
    """The import could not read the point's objectName."""
    return point.get("object_name") == _fallback_object_name(
        point.get("object_type"), point.get("object_instance")
    )


def commandable_answer(answer: Any) -> bool | None:
    """Commandability from the answer for priorityArray: a value makes the
    point commandable, unknown-property not. None without an answer and for
    other errors (access denied, abort, undecodable), which prove nothing."""
    if isinstance(answer, PropertyError):
        return False if answer.reason.endswith(":unknown-property") else None
    return None if answer is None else True


def metadata_updates(
    point: dict[str, Any], values: dict[str, Any], commandable: bool | None
) -> dict[str, Any]:
    """Changes of the cached point from the answered metadata."""
    new: dict[str, Any] = {}
    for prop, key in _TEXTS.items():
        text = _safe_text(values.get(prop))
        if text is not None:
            new[key] = text
    for prop, key in _LIMITS.items():
        if prop in values and _to_float(values[prop]) is not None:
            new[key] = _limit_float(values[prop])
    texts = _state_texts(values.get("stateText"))
    if texts:
        new["state_text"] = texts
    count = _to_int(values.get("numberOfStates"))
    if count is not None:
        new["number_of_states"] = count
    if commandable is not None and commandable != _point_has_priority_array(point):
        changed = {**point, "has_priority_array": commandable}
        if _point_platform(changed) == _point_platform(point):
            new["has_priority_array"] = commandable
            new["writable_from_ha"] = _point_is_writable(changed)
            if commandable:
                new["priority_array"] = parse_priority_array(values.get("priorityArray"))
            else:
                new["priority_array"] = None
                new["relinquish_default"] = None
        else:
            _LOGGER.debug(
                "Commandability of %s changed; applied with the next import",
                point.get("object_identifier"),
            )
    return {key: value for key, value in new.items() if point.get(key) != value}


class MetadataSync:
    """Runs of one config entry, per device: hourly, after an import and on
    request; at most one at a time per device."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._clock = clock
        self._timers: dict[str, Callable[[], None]] = {}
        self._due: dict[str, float] = {}
        self._runs: dict[str, asyncio.Task[int]] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._stopped = False

    # ----- schedule

    def device_imported(self, client_id: str) -> None:
        """Points of the device were imported: run after five minutes if one
        lacks its name, otherwise within the hour."""
        points = _client_points_get(self._hass, self._entry_id, client_id)
        delay = (
            FIRST_RUN_SECONDS
            if any(name_missing(point or {}) for point in points.values())
            else METADATA_SECONDS
        )
        self._schedule(client_id, delay)

    def _schedule(self, client_id: str, delay: float) -> None:
        """Run in ``delay`` seconds unless a run is due earlier."""
        due = self._due.get(client_id)
        if due is None or self._clock() + delay < due:
            self._arm(client_id, delay)

    def _arm(self, client_id: str, delay: float) -> None:
        if self._stopped:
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
        create_logged_task(
            self._hass,
            self._timed_run(client_id),
            logger=_LOGGER,
            message=f"Metadata run of {client_id}",
        )

    async def _timed_run(self, client_id: str) -> None:
        try:
            await self.async_refresh(client_id)
        except MetadataNotRead:
            pass  # counted; the device's connection entity tells why

    def stop(self) -> None:
        self._stopped = True
        for unsub in self._timers.values():
            unsub()
        self._timers.clear()
        self._due.clear()
        for task in self._runs.values():
            task.cancel()
        self._runs.clear()
        store = self._hass.data.get(DOMAIN, {}).get(KEY_METADATA_SYNC, {})
        if store.get(self._entry_id) is self:
            del store[self._entry_id]

    # ----- runs

    async def async_refresh(self, client_id: str) -> int:
        """Read the device's metadata now; returns the number of changed
        points. A run in progress is joined instead of starting another.
        Raises MetadataNotRead when the device answered nothing."""
        if self._stopped:
            return 0  # unloaded; a timer's run may still have been queued
        task = self._runs.get(client_id)
        if task is None or task.done():
            task = self._runs[client_id] = self._hass.async_create_background_task(
                self._run(client_id), f"bacnet_hub metadata {client_id}"
            )
            # Retrieved here as well, for a caller that was cancelled.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(task)

    async def _run(self, client_id: str) -> int:
        stats = self._stats.setdefault(client_id, {"runs": 0, "failed_runs": 0})
        stats["runs"] += 1
        stats["last_run"] = self._clock()
        try:
            changed = await self._read(client_id)
        except MetadataNotRead:
            stats["failed_runs"] += 1
            _LOGGER.debug("Metadata of %s not read: no answer", client_id)
            raise
        finally:
            # An import during the run may have asked for an earlier one.
            self._schedule(client_id, METADATA_SECONDS)
        stats["last_changed_points"] = changed
        _LOGGER.debug("Metadata of %s read: %d point(s) changed", client_id, changed)
        return changed

    async def _read(self, client_id: str) -> int:
        cache = _client_points_get(self._hass, self._entry_id, client_id)
        groups: dict[str, list[tuple[ObjectIdentifier, str]]] = {}
        address = None
        for point_key, point in cache.items():
            point = point or {}
            if point.get(POINT_MISSING_KEY):
                continue
            props = METADATA_PROPERTIES.get(str(point.get("type_slug") or ""))
            if props is None:
                continue
            try:
                objid = ObjectIdentifier(
                    (str(point.get("object_type")), int(point.get("object_instance")))
                )
            except (TypeError, ValueError):
                continue
            groups.setdefault(str(point["type_slug"]), []).append((objid, str(point_key)))
            address = address or _safe_text(point.get("client_address"))
        if not groups:
            return 0
        server = self._hass.data.get(DOMAIN, {}).get("servers", {}).get(self._entry_id)
        app = getattr(server, "app", None)
        if app is None or not address:
            raise MetadataNotRead
        reader = device_reader(app, address)
        answered = False
        changed = 0
        for type_slug, members in groups.items():
            props = METADATA_PROPERTIES[type_slug]
            for start in range(0, len(members), IMPORT_READ_BATCH):
                batch = members[start : start + IMPORT_READ_BATCH]
                try:
                    with request_class(RequestClass.BULK):
                        result = await reader.read([objid for objid, _ in batch], props)
                except (PeerSilentError, RequestDropped) as err:
                    raise MetadataNotRead from err
                batch_answered, batch_changed = self._apply(client_id, batch, props, result)
                answered |= batch_answered
                changed += batch_changed
                await asyncio.sleep(0)
        if not answered:
            raise MetadataNotRead
        return changed

    def _apply(
        self,
        client_id: str,
        batch: list[tuple[ObjectIdentifier, str]],
        props: tuple[str, ...],
        result: ReadResult,
    ) -> tuple[bool, int]:
        """Merge one batch into the cache; each changed point gets its own
        signal. Returns whether the device answered anything, and the number
        of changed points."""
        cache = _client_points_get(self._hass, self._entry_id, client_id)
        answered = False
        changed = 0
        for objid, point_key in batch:
            values = result.values(objid)
            commandable = (
                commandable_answer(result.get(objid, "priorityArray"))
                if "priorityArray" in props
                else None
            )
            if values or commandable is not None:
                answered = True
            point = cache.get(point_key)
            if not point:
                continue  # removed meanwhile
            updates = metadata_updates(point, values, commandable)
            if not updates:
                continue
            cache[point_key] = {**point, **updates}
            changed += 1
            async_dispatcher_send(
                self._hass, _client_point_signal(self._entry_id, client_id, point_key)
            )
        return answered, changed

    def snapshot(self, client_id: str) -> dict[str, Any]:
        stats = self._stats.get(client_id, {})
        now = self._clock()
        last = stats.get("last_run")
        due = self._due.get(client_id)
        return {
            "runs": stats.get("runs", 0),
            "failed_runs": stats.get("failed_runs", 0),
            "last_changed_points": stats.get("last_changed_points"),
            "last_run_seconds_ago": None if last is None else round(now - last),
            "next_run_in_seconds": None if due is None else round(max(0.0, due - now)),
        }
