"""Polling schedule for the points of one device.

A point has up to two streams:

* ``Stream.VALUE`` (presentValue, statusFlags): every ``POLL_SECONDS`` for a
  point without a COV subscription, every ``CONTROL_POLL_SECONDS`` as a
  control for a point whose subscription works.
* ``Stream.PRIORITY`` (priorityArray, relinquishDefault): every
  ``POLL_SECONDS`` for a commandable point without a priorityArray
  subscription. BACnet sends no COV for them.

``run_cycle`` reads every stream that is due now or within
``BUNDLE_SECONDS``, with one batched read per property list, so the streams
of a device converge on common cycles. A stream whose data was updated
after the cycle started (``touch``: COV notification, read-back) gets no
result from it: the poll answer may be older. Cycles never overlap, the
caller awaits one before it starts the next.

The intervals are constants; nothing limits the number of points.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

from bacpypes3.primitivedata import ObjectIdentifier

from .reads import ReadResult

POLL_SECONDS = 300.0
CONTROL_POLL_SECONDS = 900.0
BUNDLE_SECONDS = 30.0


class Stream(StrEnum):
    VALUE = "value"
    PRIORITY = "priority"


STREAM_PROPERTIES: dict[Stream, tuple[str, ...]] = {
    Stream.VALUE: ("presentValue", "statusFlags"),
    Stream.PRIORITY: ("priorityArray", "relinquishDefault"),
}

ReadFn = Callable[[list[ObjectIdentifier], tuple[str, ...]], Awaitable[ReadResult]]


@dataclass
class _Entry:
    interval: float
    due: float


@dataclass
class PollerStats:
    cycles: int = 0
    objects_read: int = 0
    failed_reads: int = 0
    stale_dropped: int = 0
    last_cycle_seconds: float | None = None


class Poller:
    """Schedule and cycle of one device; see the module docstring."""

    def __init__(self, read: ReadFn, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._read = read
        self._clock = clock
        self._objects: dict[str, ObjectIdentifier] = {}
        self._streams: dict[str, dict[Stream, _Entry]] = {}
        # Last touch per stream, numbered across the device so that a point
        # removed and added again during a cycle never repeats a number.
        self._seq: dict[tuple[str, Stream], int] = {}
        self._touches = 0
        self.stats = PollerStats()

    def schedule(self, key: str, objid: Any, stream: Stream, interval: float) -> None:
        """Poll ``stream`` of point ``key`` every ``interval`` seconds, the
        first time one interval from now. The same interval again keeps the
        running schedule."""
        self._objects[key] = ObjectIdentifier(objid)
        streams = self._streams.setdefault(key, {})
        entry = streams.get(stream)
        if entry is None or entry.interval != interval:
            streams[stream] = _Entry(interval, self._clock() + interval)

    def cancel(self, key: str, stream: Stream | None = None) -> None:
        """Stop polling one stream of a point, or the whole point."""
        streams = self._streams.get(key)
        if streams is not None and stream is not None:
            streams.pop(stream, None)
            self._seq.pop((key, stream), None)
        if stream is None or not streams:
            self._streams.pop(key, None)
            self._objects.pop(key, None)
            for each in Stream:
                self._seq.pop((key, each), None)

    def interval(self, key: str, stream: Stream) -> float | None:
        entry = self._streams.get(key, {}).get(stream)
        return None if entry is None else entry.interval

    def touch(self, key: str, streams: Iterable[Stream] = tuple(Stream)) -> None:
        """Newer data of these streams of the point arrived elsewhere."""
        polled = self._streams.get(key, {})
        for stream in streams:
            if stream in polled:
                self._touches += 1
                self._seq[(key, stream)] = self._touches

    def next_due(self) -> float | None:
        dues = [entry.due for streams in self._streams.values() for entry in streams.values()]
        return min(dues, default=None)

    def snapshot(self) -> dict[str, Any]:
        intervals: dict[str, int] = {}
        for streams in self._streams.values():
            for stream, entry in streams.items():
                label = f"{stream}_{int(entry.interval)}s"
                intervals[label] = intervals.get(label, 0) + 1
        return {"points": len(self._streams), "streams": intervals, **asdict(self.stats)}

    async def run_cycle(self) -> dict[str, dict[str, Any]]:
        """Read every stream due within ``BUNDLE_SECONDS``.

        Returns every property read per polled point, None where the device
        gave no value; streams touched or cancelled meanwhile are left out.
        """
        started = self._clock()
        horizon = started + BUNDLE_SECONDS
        due: dict[str, list[Stream]] = {}
        for key, streams in self._streams.items():
            for stream in Stream:
                entry = streams.get(stream)
                if entry is not None and entry.due <= horizon:
                    entry.due = started + entry.interval
                    due.setdefault(key, []).append(stream)
        seq = {(key, stream): self._seq.get((key, stream), 0) for key in due for stream in due[key]}
        objects = {key: self._objects[key] for key in due}
        groups: dict[tuple[str, ...], list[str]] = {}
        for key, streams in due.items():
            props = tuple(prop for stream in streams for prop in STREAM_PROPERTIES[stream])
            groups.setdefault(props, []).append(key)

        polled: dict[str, dict[str, Any]] = {
            key: dict.fromkeys(props) for props, keys in groups.items() for key in keys
        }
        for props, keys in groups.items():
            try:
                result = await self._read([objects[key] for key in keys], props)
            except Exception:  # noqa: BLE001 - device held back or app gone; next cycle
                self.stats.failed_reads += 1
                continue
            self.stats.objects_read += len(keys)
            for key in keys:
                values = result.values(objects[key])
                polled[key] = {prop: values.get(prop) for prop in props}

        for key, streams in due.items():
            for stream in streams:
                if stream not in self._streams.get(key, {}):
                    stale = False  # cancelled: no answer, not stale
                elif self._seq.get((key, stream), 0) != seq[(key, stream)]:
                    stale = True
                else:
                    continue
                if stale:
                    self.stats.stale_dropped += 1
                for prop in STREAM_PROPERTIES[stream]:
                    polled[key].pop(prop, None)
            if not polled[key]:
                del polled[key]
        self.stats.cycles += 1
        self.stats.last_cycle_seconds = round(self._clock() - started, 3)
        return polled
