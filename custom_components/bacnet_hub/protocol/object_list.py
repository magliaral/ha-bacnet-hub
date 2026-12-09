"""Reading a device's object list.

bacpypes3's ``read_object_list`` reads the whole array and falls back to
reading it element by element only for the Abort reasons the standard
prescribes (buffer-overflow, segmentation-not-supported). Devices also
refuse the whole array with an Error, a Reject, or an Abort apdu-too-long or
out-of-resources; for those the list is read element by element here, with
``WORKERS`` reads in flight.

When bacpypes3's own element reads end with an Error, the elements are read
once more here. That double read is rare and accepted: telling it apart
would mean reimplementing bacpypes3's fallback.

The whole list is returned or an exception is raised; a partial list never
reaches the caller, which flags imported objects the list lacks as removed.
Nothing limits the length of the list.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from bacpypes3.apdu import AbortPDU, AbortReason, ErrorPDU, ErrorRejectAbortNack, RejectPDU
from bacpypes3.primitivedata import ObjectIdentifier

_LOGGER = logging.getLogger(__name__)

WORKERS = 4
"""Element reads in flight per object list."""

_ELEMENT_FALLBACK_ABORTS = frozenset({AbortReason.apduTooLong, AbortReason.outOfResources})


class InvalidObjectListError(ValueError):
    """The device answered with something that is not an object list."""


def _reads_elements_after(err: ErrorRejectAbortNack) -> bool:
    if isinstance(err, (ErrorPDU, RejectPDU)):
        return True
    return isinstance(err, AbortPDU) and err.apduAbortRejectReason in _ELEMENT_FALLBACK_ABORTS


async def _read_elements(app: Any, address: str, device_id: ObjectIdentifier) -> list[Any]:
    async def _element(index: int) -> Any:
        value = await app.read_property(address, device_id, "objectList", array_index=index)
        if isinstance(value, ErrorRejectAbortNack):
            raise value  # bacpypes3 may return the answer instead of raising it
        return value

    length = await _element(0)
    if isinstance(length, bool) or not isinstance(length, int) or length < 0:
        raise InvalidObjectListError(f"{device_id} reports no object-list length")
    results: list[Any] = [None] * length
    indexes = iter(range(length))

    async def _worker() -> None:
        for index in indexes:
            results[index] = await _element(index + 1)

    tasks = [asyncio.ensure_future(_worker()) for _ in range(min(WORKERS, length))]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return results


async def read_object_list(app: Any, address: str, device_instance: int) -> list[ObjectIdentifier]:
    """Every entry of a device's object list, in device order.

    Raises the device's answer or the missing answer, and
    ``InvalidObjectListError`` when an entry is no object identifier.
    """
    device_id = ObjectIdentifier(("device", int(device_instance)))
    try:
        entries = list(await app.read_object_list(address, device_id))
    except ErrorRejectAbortNack as err:
        # An Abort such as no-response means the device is not answering.
        if not _reads_elements_after(err):
            raise
        _LOGGER.debug(
            "Object list of %s (%s) refused as a whole (%s); reading it element by element",
            device_id,
            address,
            err,
        )
        entries = await _read_elements(app, address, device_id)
    for entry in entries:
        if not isinstance(entry, ObjectIdentifier):
            raise InvalidObjectListError(f"{device_id} lists {entry!r}")
    return entries
