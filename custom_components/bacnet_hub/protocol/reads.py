"""Reading properties of many objects with ReadPropertyMultiple.

``DeviceReader`` reads properties of a device's objects in as few requests
as the device allows and keeps what it learns about the device:

* Objects per request, per property list. The first size follows from the
  device's I-Am (maxAPDULengthAccepted, segmentation), else
  ``DEFAULT_BLOCK_OBJECTS``. It is halved only when an answer does not fit
  (``FailureKind.TOO_LARGE`` or ``CAPACITY``); a single object then has its
  properties split, down to ReadProperty.
* An Error or Reject for a whole request, or an answer bacpypes3 cannot
  decode (a Null where the property type has none), is split in halves until
  the failing object is isolated. Isolated objects are read with
  ReadProperty until ``reset_quarantine`` (the next point import).
* RPM is switched off for ``RPM_OFF_SECONDS`` when the device does not
  implement it, or after ``RPM_TIMEOUTS_TO_OFF`` RPM timeouts while
  ReadProperty answers; afterwards it is tried again.

Results are kept per (object, property, array index); a property the device
answered with an error holds a ``PropertyError`` and never stands in for a
value. Properties without any answer are left out. Requests are admitted
with the caller's request class (see protocol.throttle); one read keeps at
most ``WORKERS`` requests in flight. Block sizes and worker counts only
split the work; nothing limits the number of objects.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from bacpypes3.apdu import ErrorPDU, ErrorRejectAbortNack
from bacpypes3.basetypes import ErrorType, PropertyIdentifier, Segmentation
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier

from .errors import FailureKind, classify
from .throttle import PeerSilentError, RequestDropped, answer_timeout

WORKERS = 4
DEFAULT_BLOCK_OBJECTS = 20
"""Objects per request when the device's I-Am is unknown."""
# Estimated answer size: per object (identifier, list tags) and per property
# (identifier, tags, a typical value). Only the start: a size error halves.
OBJECT_BYTES = 8
PROPERTY_BYTES = 24
# A device that can send segmented answers gets more than one frame; its own
# segment limit is not announced in the I-Am.
SEGMENTED_BUDGET_FACTOR = 4
RPM_ANSWER_SECONDS = 6.0
"""Wait this long for an RPM answer after the request went out, then read the
properties singly: some devices drop the service silently while they answer
ReadProperty. The transaction itself lasts until bacpypes3 ends it."""
RPM_OFF_SECONDS = 3600.0
RPM_TIMEOUTS_TO_OFF = 2

_STOP = (PeerSilentError, RequestDropped)
"""Not sent or withdrawn: the device may not be asked now, so the read ends."""
_NO_TYPE_MARKERS = frozenset({"-no object class-", "-no property type-"})
_SEGMENTED_ANSWERS = frozenset({Segmentation.segmentedBoth, Segmentation.segmentedTransmit})


@dataclass(frozen=True, slots=True)
class PropertyError:
    """The device answered the property with an error, or bacpypes3 has no
    type to decode it."""

    reason: str


def property_name(value: Any) -> str:
    """camelCase name of a property identifier, e.g. ``presentValue``."""
    try:
        name = PropertyIdentifier(value).attr
    except (TypeError, ValueError):
        name = None
    return str(name or value)


class ReadResult:
    """Answers per object, keyed by (property name, array index)."""

    def __init__(self) -> None:
        self._objects: dict[ObjectIdentifier, dict[tuple[str, int | None], Any]] = {}

    def set(self, objid: ObjectIdentifier, prop: str, index: int | None, value: Any) -> None:
        self._objects.setdefault(objid, {})[(prop, index)] = value

    def get(self, objid: Any, prop: str, index: int | None = None) -> Any:
        """The answer for one property: a value, a PropertyError or None."""
        return self._objects.get(ObjectIdentifier(objid), {}).get((property_name(prop), index))

    def values(self, objid: Any) -> dict[str, Any]:
        """Values of whole properties of one object; errors are left out."""
        answers = self._objects.get(ObjectIdentifier(objid), {})
        return {
            prop: value
            for (prop, index), value in answers.items()
            if index is None and not isinstance(value, PropertyError)
        }


def _rpm_value(value: Any) -> Any:
    if isinstance(value, ErrorType):
        return PropertyError(f"{value.errorClass}:{value.errorCode}")
    if value is None:  # bacpypes3 knows no type for the property
        return PropertyError("no-property-type")
    return value


def _single_value(value: Any) -> Any:
    if value is None or (isinstance(value, str) and value in _NO_TYPE_MARKERS):
        return PropertyError("no-property-type")
    return value


def _refusal(err: ErrorRejectAbortNack) -> PropertyError:
    if isinstance(err, ErrorPDU):
        return PropertyError(f"{err.errorClass}:{err.errorCode}")
    return PropertyError(str(getattr(err, "apduAbortRejectReason", None) or type(err).__name__))


async def _run_workers(worker: Callable[[], Coroutine[Any, Any, None]], count: int) -> None:
    tasks = [asyncio.ensure_future(worker()) for _ in range(count)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class DeviceReader:
    """Reads properties of one device's objects; see the module docstring."""

    def __init__(
        self, app: Any, address: Address, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._app = app
        self._address = address
        self._clock = clock
        self._block: dict[tuple[str, ...], int] = {}
        self._quarantine: set[ObjectIdentifier] = set()
        self._rpm_off_until = 0.0
        self._rpm_timeouts = 0

    # ----- state

    def reset_quarantine(self) -> None:
        self._quarantine.clear()

    def reset(self) -> None:
        """Forget everything learned, e.g. after a firmware change."""
        self._block.clear()
        self._quarantine.clear()
        self._rpm_off_until = 0.0
        self._rpm_timeouts = 0

    def snapshot(self) -> dict[str, Any]:
        off_for = max(0.0, self._rpm_off_until - self._clock())
        return {
            "rpm": off_for == 0.0,
            "rpm_retry_in_seconds": round(off_for),
            "rpm_timeouts": self._rpm_timeouts,
            "objects_per_request": {
                str(len(props)): size for props, size in sorted(self._block.items())
            },
            "quarantined_objects": len(self._quarantine),
        }

    def _rpm_usable(self) -> bool:
        return self._clock() >= self._rpm_off_until

    def _switch_rpm_off(self) -> None:
        self._rpm_off_until = self._clock() + RPM_OFF_SECONDS
        self._rpm_timeouts = 0

    async def _block_size(self, props: tuple[str, ...]) -> int:
        size = self._block.get(props)
        if size is None:
            size = self._block[props] = await self._start_size(len(props))
        return size

    async def _start_size(self, property_count: int) -> int:
        cache = getattr(self._app, "device_info_cache", None)
        info = None
        if cache is not None:
            try:
                info = await cache.get_device_info(self._address)
            except Exception:  # noqa: BLE001 - no I-Am data, use the default
                info = None
        budget = int(getattr(info, "max_apdu_length_accepted", 0) or 0)
        if budget <= 0:
            return DEFAULT_BLOCK_OBJECTS
        if getattr(info, "segmentation_supported", None) in _SEGMENTED_ANSWERS:
            budget *= SEGMENTED_BUDGET_FACTOR
        return max(1, budget // (OBJECT_BYTES + PROPERTY_BYTES * property_count))

    # ----- reading

    async def read(self, objects: Iterable[Any], properties: Sequence[Any]) -> ReadResult:
        """Read ``properties`` of every object in ``objects``.

        Raises ``PeerSilentError`` or ``RequestDropped`` when the device may
        not be asked; device errors end up in the result.
        """
        objs = list(dict.fromkeys(ObjectIdentifier(obj) for obj in objects))
        props = tuple(dict.fromkeys(property_name(prop) for prop in properties))
        result = ReadResult()
        if not objs or not props:
            return result
        if len(objs) == 1 and len(props) == 1:
            await self._read_singly(objs, props, result)
            return result
        isolated = [obj for obj in objs if obj in self._quarantine]
        batched = [obj for obj in objs if obj not in self._quarantine]
        if batched:
            await self._read_batched(batched, props, result)
        if isolated:
            await self._read_singly(isolated, props, result, WORKERS)
        return result

    async def _read_batched(
        self, objs: list[ObjectIdentifier], props: tuple[str, ...], result: ReadResult
    ) -> None:
        pending = deque(objs)

        async def _worker() -> None:
            while pending:
                size = await self._block_size(props)
                chunk = [pending.popleft() for _ in range(min(size, len(pending)))]
                if chunk:
                    await self._read_chunk(chunk, props, result)

        await _run_workers(_worker, min(WORKERS, len(pending)))

    async def _read_chunk(
        self, chunk: list[ObjectIdentifier], props: tuple[str, ...], result: ReadResult
    ) -> None:
        if not self._rpm_usable():
            await self._read_singly(chunk, props, result)
            return
        parameters: list[Any] = []
        identifiers = [PropertyIdentifier(prop) for prop in props]
        for objid in chunk:
            parameters.extend((objid, identifiers))
        try:
            with answer_timeout(RPM_ANSWER_SECONDS):
                raw = await self._app.read_property_multiple(self._address, parameters)
            if isinstance(raw, ErrorRejectAbortNack):
                raise raw  # bacpypes3 may return the answer instead of raising it
            if not isinstance(raw, list):
                raise TypeError(f"no ReadPropertyMultiple answer: {raw!r}")
            answers = [
                (ObjectIdentifier(objid), property_name(prop), index, _rpm_value(value))
                for objid, prop, index, value in raw
            ]
        except _STOP:
            raise
        except (ErrorRejectAbortNack, Exception) as err:
            await self._recover(chunk, props, result, err)
            return
        self._rpm_timeouts = 0
        for objid, prop, index, value in answers:
            result.set(objid, prop, index, value)

    async def _recover(
        self,
        chunk: list[ObjectIdentifier],
        props: tuple[str, ...],
        result: ReadResult,
        err: BaseException,
    ) -> None:
        # Anything but a device answer or a timeout is an answer bacpypes3
        # could not decode.
        kind = classify(err) if isinstance(err, (ErrorRejectAbortNack, TimeoutError)) else None
        if kind in (FailureKind.TOO_LARGE, FailureKind.CAPACITY):
            if len(chunk) > 1:
                half = len(chunk) // 2
                self._block[props] = min(self._block.get(props, half), half)
                await self._read_chunk(chunk[:half], props, result)
                await self._read_chunk(chunk[half:], props, result)
            elif len(props) > 1:
                half = len(props) // 2
                await self._read_chunk(chunk, props[:half], result)
                await self._read_chunk(chunk, props[half:], result)
            else:
                await self._read_singly(chunk, props, result)
        elif kind is FailureKind.UNSUPPORTED:
            self._switch_rpm_off()
            await self._read_singly(chunk, props, result)
        elif kind is FailureKind.NO_ANSWER:
            if await self._read_singly(chunk, props, result):
                self._rpm_timeouts += 1
                if self._rpm_timeouts >= RPM_TIMEOUTS_TO_OFF:
                    self._switch_rpm_off()
        elif len(chunk) > 1:
            half = len(chunk) // 2
            await self._read_chunk(chunk[:half], props, result)
            await self._read_chunk(chunk[half:], props, result)
        else:
            self._quarantine.add(chunk[0])
            await self._read_singly(chunk, props, result)

    async def _read_singly(
        self,
        objs: list[ObjectIdentifier],
        props: tuple[str, ...],
        result: ReadResult,
        workers: int = 1,
    ) -> int:
        """ReadProperty per property; returns how many the device answered.

        Inside a chunk worker one at a time, so a read never has more than
        WORKERS requests in flight.
        """
        pairs = deque((objid, prop) for objid in objs for prop in props)
        answered = 0

        async def _worker() -> None:
            nonlocal answered
            while pairs:
                objid, prop = pairs.popleft()
                try:
                    value = await self._app.read_property(self._address, objid, prop)
                    if isinstance(value, ErrorRejectAbortNack):
                        raise value
                except _STOP:
                    raise
                except ErrorRejectAbortNack as err:
                    if classify(err) is FailureKind.NO_ANSWER:
                        continue
                    value = _refusal(err)
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001 - undecodable answer
                    value = PropertyError("undecodable")
                else:
                    value = _single_value(value)
                answered += 1
                result.set(objid, prop, None, value)

        await _run_workers(_worker, min(workers, len(pairs)))
        return answered


def device_reader(app: Any, address: Any) -> DeviceReader:
    """The reader of the device at ``address``.

    The hub's application keeps one per device (``HubApp.device_readers``);
    any other application gets a fresh reader that learns nothing.
    """
    addr = address if isinstance(address, Address) else Address(str(address))
    readers = getattr(app, "device_readers", None)
    if not isinstance(readers, dict):
        return DeviceReader(app, addr)
    reader = readers.get(addr)
    if reader is None:
        reader = readers[addr] = DeviceReader(app, addr)
    return reader
