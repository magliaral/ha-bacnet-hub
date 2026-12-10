"""Updates of a device's imported points: polling and the COV fallback.

One ``ClientPointUpdates`` per device runs the device's ``Poller``
(protocol.poller): point entities register when they are added to Home
Assistant and unregister when they are removed, so disabled entities are
never polled. A timer starts a cycle when the next stream is due; a cycle
reads with the POLL request class and writes only changed values to the
point cache, with the point's own signal.

COV stays the preferred update. A point whose subscription the device
declines (no resources, not supported, refused) is read every
``POLL_SECONDS`` instead and stays available while it answers. A probe
subscribes the polled points again, one at a time, as soon as the device
accepts; nothing limits the number of points.

Points whose COV the user switched off in their settings are polled the
same way, but never subscribed and never probed.

Read-backs after writes and the priorityArray reconciliation after a COV
presentValue change do not wait for a cycle; the entities send them as
interactive requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .client_runtime import (
    _client_point_signal,
    _client_points_get,
    _client_points_set,
    _point_updates,
    _safe_text,
)
from .const import (
    DOMAIN,
    POINT_MISSING_KEY,
    POINT_UNAVAILABLE_KEY,
    POINT_UNAVAILABLE_REASON_KEY,
)
from .helpers.tasks import create_logged_task
from .protocol.errors import FailureKind
from .protocol.poller import POLL_SECONDS, Poller, Stream
from .protocol.reads import ReadResult, device_reader
from .protocol.throttle import RequestClass, request_class

_LOGGER = logging.getLogger(__name__)

# hass.data[DOMAIN] key: entry id -> client id -> ClientPointUpdates
KEY_CLIENT_UPDATES = "client_updates"

# Answers to SubscribeCOV that move a point to polling; a missing answer
# does not, the device may only be busy or offline.
COV_REFUSALS: dict[FailureKind, str] = {
    FailureKind.CAPACITY: "no resources",
    FailureKind.UNSUPPORTED: "not supported",
    FailureKind.REJECTED: "refused",
}
# Subscriptions in flight per device. Each one checks the device's last
# answers right before it is sent, so a full COV table or an object type
# without COV costs a handful of requests, not one per point.
SUBSCRIBE_SLOTS = 4
# "Not supported" answers for an object type without any accepted
# subscription of that type, after which its remaining points are polled
# without asking.
TYPE_REFUSALS = 4
# First probe after a refusal; without success the delay doubles up to the
# maximum, a probe that subscribed anything comes back after the first.
PROBE_SECONDS = 300.0
PROBE_MAX_SECONDS = 3600.0
# Changes of the polled points are logged once they settled.
LOG_DEBOUNCE_SECONDS = 30.0


def client_updates(
    hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int
) -> ClientPointUpdates:
    """The device's updates, created with its first registered point."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(KEY_CLIENT_UPDATES, {})
    per_entry = store.setdefault(entry_id, {})
    updates = per_entry.get(client_id)
    if updates is None:
        updates = per_entry[client_id] = ClientPointUpdates(
            hass, entry_id, client_id, client_instance
        )
    return updates


def entry_client_updates(hass: HomeAssistant, entry_id: str) -> dict[str, ClientPointUpdates]:
    """The entry's updates per client id; empty if no point is registered."""
    return hass.data.get(DOMAIN, {}).get(KEY_CLIENT_UPDATES, {}).get(entry_id, {})


class ClientPointUpdates:
    """Poll schedule, cycles and COV fallback of one device's points."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client_id: str,
        client_instance: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._client_id = client_id
        self._client_instance = int(client_instance)
        self._clock = clock
        self._poller = Poller(self._read, clock=clock)
        # registered points -> their entity's COV (re-)subscription, and
        # their object type
        self._points: dict[str, Callable[[], Awaitable[None]]] = {}
        self._types: dict[str, str] = {}
        self._stopped = False
        self._timer_unsub: Callable[[], None] | None = None
        self._timer_due: float | None = None
        self._cycle_task: asyncio.Task | None = None
        # COV fallback: polled points by the device's refusal, in the order
        # the probe tries them
        self._polled: dict[str, FailureKind] = {}
        # Points with COV switched off in their settings
        self._cov_off: set[str] = set()
        self._slots = asyncio.Semaphore(SUBSCRIBE_SLOTS)
        self._accepted_types: set[str] = set()
        self._unsupported_types: Counter[str] = Counter()
        self._full = False
        self._probing: str | None = None
        self._probe_delay = PROBE_SECONDS
        self._probe_unsub: Callable[[], None] | None = None
        self._probe_task: asyncio.Task | None = None
        self._log_unsub: Callable[[], None] | None = None
        self._logged: set[str] = set()
        self._warned = 0

    # ----- registration (point entities)

    def register(
        self, point_key: str, object_type: str, subscribe: Callable[[], Awaitable[None]]
    ) -> None:
        """Add a point; ``subscribe`` (re-)subscribes it for the probe and
        handles its own failures."""
        self._points[point_key] = subscribe
        self._types[point_key] = object_type

    def unregister(self, point_key: str) -> None:
        self._points.pop(point_key, None)
        self._types.pop(point_key, None)
        self._cov_off.discard(point_key)
        self._poller.cancel(point_key)
        # Removed without a log line; the next one counts without it.
        self._polled.pop(point_key, None)
        self._logged.discard(point_key)
        if not self._points:
            self.stop()
            per_entry = entry_client_updates(self._hass, self._entry_id)
            if per_entry.get(self._client_id) is self:
                del per_entry[self._client_id]

    def poll(self, point_key: str, objid: Any, intervals: Mapping[Stream, float]) -> None:
        """Poll the listed streams of a registered point at their intervals
        and stop the others; an unchanged interval keeps its schedule."""
        if point_key not in self._points:
            return
        for stream in Stream:
            if stream in intervals:
                self._poller.schedule(point_key, objid, stream, intervals[stream])
            else:
                self._poller.cancel(point_key, stream)
        self._arm()

    def touch(self, point_key: str, streams: Iterable[Stream] = tuple(Stream)) -> None:
        """The point's data was updated (COV, read-back): an answer of the
        cycle in flight for these streams may be older and is dropped."""
        self._poller.touch(point_key, streams)

    def poll_interval(self, point_key: str, stream: Stream) -> float | None:
        return self._poller.interval(point_key, stream)

    def snapshot(self) -> dict[str, Any]:
        return {
            **self._poller.snapshot(),
            "cov_declined": dict(Counter(COV_REFUSALS[kind] for kind in self._polled.values())),
            "cov_off": len(self._cov_off),
            "cov_accepted_types": sorted(self._accepted_types),
            "cov_full": self._full,
            "probe_delay_seconds": int(self._probe_delay),
        }

    def stop(self) -> None:
        """Stop for good: no further cycle, probe or log line."""
        self._stopped = True
        for unsub in (self._timer_unsub, self._probe_unsub, self._log_unsub):
            if unsub is not None:
                unsub()
        self._timer_unsub = self._probe_unsub = self._log_unsub = None
        self._timer_due = None
        for task in (self._cycle_task, self._probe_task):
            if task is not None and not task.done():
                task.cancel()
        self._cycle_task = self._probe_task = None

    # ----- COV fallback

    def in_poll_mode(self, point_key: str) -> bool:
        """The point is polled: the device declined its subscription, or its
        COV is switched off."""
        return point_key in self._polled or point_key in self._cov_off

    def switch_cov_off(self, point_key: str) -> None:
        """Poll a registered point for good: COV is off in its settings."""
        if point_key in self._points:
            self._cov_off.add(point_key)

    @contextlib.asynccontextmanager
    async def subscribe_slot(self, point_key: str) -> AsyncIterator[FailureKind | None]:
        """Hold one of the device's subscription slots for the point.

        Yields the refusal to assume instead of asking the device: its COV
        table is full, or it declined the service without accepting anything.
        None means subscribe. The point the probe tries is always asked.
        """
        async with self._slots:
            yield self._assumed_refusal(point_key)

    def _assumed_refusal(self, point_key: str) -> FailureKind | None:
        if point_key == self._probing:
            return None
        if self._full:
            return FailureKind.CAPACITY
        object_type = self._types.get(point_key)
        if (
            object_type not in self._accepted_types
            and self._unsupported_types[object_type] >= TYPE_REFUSALS
        ):
            return FailureKind.UNSUPPORTED
        return None

    def cov_result(self, point_key: str, kind: FailureKind | None) -> None:
        """Outcome of the point's SubscribeCOV: None when it was accepted."""
        if point_key not in self._points:
            return
        object_type = self._types[point_key]
        if kind is None:
            self._accepted_types.add(object_type)
            self._full = False
            self._leave_poll_mode(point_key)
            return
        if kind is FailureKind.MISSING:
            self._leave_poll_mode(point_key)
            return
        if kind not in COV_REFUSALS:
            return  # no answer: the point keeps its mode
        if kind is FailureKind.CAPACITY:
            self._full = True
        elif kind is FailureKind.UNSUPPORTED:
            self._unsupported_types[object_type] += 1
        # (Re-)inserted at the end: the probe tries the others first.
        self._polled.pop(point_key, None)
        self._polled[point_key] = kind
        self._log_soon()
        self._arm_probe()

    def reset_cov(self) -> None:
        """Forget the device's COV answers (firmware change, device back)
        and probe the polled points right away."""
        self._accepted_types.clear()
        self._unsupported_types.clear()
        self._full = False
        self._probe_delay = PROBE_SECONDS
        if self._probe_unsub is not None:
            self._probe_unsub()
            self._probe_unsub = None
        self._arm_probe(0.0)

    def _leave_poll_mode(self, point_key: str) -> None:
        if self._polled.pop(point_key, None) is not None:
            self._log_soon()

    def _arm_probe(self, delay: float | None = None) -> None:
        if self._stopped or not self._polled or self._probe_unsub is not None:
            return
        if self._probe_task is not None and not self._probe_task.done():
            return
        self._probe_unsub = async_call_later(
            self._hass, self._probe_delay if delay is None else delay, self._probe_due
        )

    @callback
    def _probe_due(self, _now: Any) -> None:
        self._probe_unsub = None
        self._probe_task = create_logged_task(
            self._hass,
            self._probe(),
            logger=_LOGGER,
            message=f"COV probe of client {self._client_instance}",
        )

    async def _probe(self) -> None:
        """Subscribe polled points one at a time, per object type, until the
        device declines or does not answer for that type: a device may
        support COV for some object types only."""
        subscribed = False
        for object_type in dict.fromkeys(self._types.get(key) for key in self._polled):
            for point_key in [key for key in self._polled if self._types.get(key) == object_type]:
                subscribe = self._points.get(point_key)
                if subscribe is None or point_key not in self._polled:
                    continue
                self._probing = point_key
                try:
                    await subscribe()
                finally:
                    self._probing = None
                if point_key in self._polled:
                    kind = self._polled.pop(point_key)
                    self._polled[point_key] = kind  # tried last next time
                    break
                if point_key in self._points:
                    subscribed = True
        self._probe_task = None
        self._probe_delay = (
            PROBE_SECONDS if subscribed else min(self._probe_delay * 2, PROBE_MAX_SECONDS)
        )
        self._arm_probe()

    def _log_soon(self) -> None:
        if self._log_unsub is None and not self._stopped:
            self._log_unsub = async_call_later(self._hass, LOG_DEBOUNCE_SECONDS, self._log_due)

    @callback
    def _log_due(self, _now: Any) -> None:
        """One line per device: a warning when more points than ever
        warned about are polled, otherwise info."""
        self._log_unsub = None
        polled = set(self._polled)
        if polled == self._logged:
            return
        self._logged = polled
        count = len(polled)
        if count == 0:
            self._warned = 0
            _LOGGER.info(
                "BACnet device %s accepts COV subscriptions for all points again",
                self._client_instance,
            )
            return
        reasons = Counter(self._polled.values())
        log = _LOGGER.warning if count > self._warned else _LOGGER.info
        self._warned = max(self._warned, count)
        log(
            "BACnet device %s declined COV subscriptions for %d point(s) (%s); "
            "they are read every %d s instead and subscribed again later",
            self._client_instance,
            count,
            ", ".join(
                f"{label}: {reasons[kind]}" for kind, label in COV_REFUSALS.items() if reasons[kind]
            ),
            int(POLL_SECONDS),
        )

    # ----- cycles

    def _arm(self) -> None:
        """Start the timer for the next due stream; a running cycle arms it
        when it ends."""
        # Background tasks start eagerly: a cycle with nothing to read ends
        # before its task is stored, so a stored task may already be done.
        if self._stopped or (self._cycle_task is not None and not self._cycle_task.done()):
            return
        due = self._poller.next_due()
        if due is None:
            return
        if self._timer_unsub is not None:
            if self._timer_due is not None and self._timer_due <= due:
                return
            self._timer_unsub()
        self._timer_due = due
        self._timer_unsub = async_call_later(
            self._hass, max(0.0, due - self._clock()), self._due
        )

    @callback
    def _due(self, _now: Any) -> None:
        self._timer_unsub = None
        self._timer_due = None
        self._cycle_task = create_logged_task(
            self._hass,
            self._cycle(),
            logger=_LOGGER,
            message=f"Poll cycle of client {self._client_instance}",
        )

    async def _cycle(self) -> None:
        try:
            self._apply(await self._poller.run_cycle())
        finally:
            self._cycle_task = None
            if self._points:
                self._arm()

    async def _read(self, objects: list[Any], properties: tuple[str, ...]) -> ReadResult:
        server = self._hass.data.get(DOMAIN, {}).get("servers", {}).get(self._entry_id)
        app = getattr(server, "app", None) if server is not None else None
        address = self._address()
        if app is None or not address:
            raise RuntimeError("BACnet app or device address unavailable")
        with request_class(RequestClass.POLL):
            return await device_reader(app, address).read(objects, properties)

    def _address(self) -> str | None:
        cache = _client_points_get(self._hass, self._entry_id, self._client_id)
        for point_key in self._points:
            address = _safe_text((cache.get(point_key) or {}).get("client_address"))
            if address:
                return address
        return None

    def _apply(self, polled: dict[str, dict[str, Any]]) -> None:
        """Write changed values to the cache; each changed point gets its
        own signal. A polled point is available while it answers with a
        presentValue."""
        cache = _client_points_get(self._hass, self._entry_id, self._client_id)
        for point_key, values in polled.items():
            point = cache.get(point_key)
            if point is None or point_key not in self._points:
                continue
            updated = {**point, **_point_updates(values)}
            if (
                self.in_poll_mode(point_key)
                and "presentValue" in values
                and not point.get(POINT_MISSING_KEY)
            ):
                if values["presentValue"] is None:
                    updated[POINT_UNAVAILABLE_KEY] = True
                    updated[POINT_UNAVAILABLE_REASON_KEY] = "poll_failed"
                else:
                    updated[POINT_UNAVAILABLE_KEY] = False
                    updated.pop(POINT_UNAVAILABLE_REASON_KEY, None)
            if updated == point:
                continue
            _client_points_set(self._hass, self._entry_id, self._client_id, {point_key: updated})
            async_dispatcher_send(
                self._hass, _client_point_signal(self._entry_id, self._client_id, point_key)
            )
