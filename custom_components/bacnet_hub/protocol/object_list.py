"""Reading a device's object list."""

from __future__ import annotations

import logging
from typing import Any

from bacpypes3.apdu import AbortPDU, ErrorRejectAbortNack

from .reads import read_property

_LOGGER = logging.getLogger(__name__)

# Only the first entries of a device's object list are imported as points.
POINT_SCAN_LIMIT = 128


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except Exception:
        return None


async def _read_object_list_elements(
    app: Any, address: str, device_obj: str
) -> tuple[list[Any], int]:
    """The first POINT_SCAN_LIMIT object-list entries, one read each,
    and the length of the whole list.

    Any element that cannot be read is raised instead of being skipped.
    """

    async def _element(index: int) -> Any:
        return await read_property(
            app, address, device_obj, "objectList", array_index=index
        )

    length = _to_int(await _element(0))
    if length is None or length < 0:
        raise ValueError(f"{device_obj} reports no object-list length")
    entries = [await _element(index) for index in range(1, min(length, POINT_SCAN_LIMIT) + 1)]
    return entries, length


async def read_object_list(app: Any, address: str, device_obj: str) -> tuple[list[Any], int]:
    """A device's object-list entries and the length of the whole list.

    A failed read is raised.
    """
    try:
        raw_list = list(await app.read_object_list(address, device_obj))
        return raw_list, len(raw_list)
    except ErrorRejectAbortNack as err:
        # bacpypes3 falls back to element reads only for the Abort reasons
        # the standard prescribes (segmentation not supported, buffer
        # overflow). Some devices refuse the whole array with an Error or a
        # Reject instead; an Abort such as no-response means the device is
        # not answering at all, so it is raised.
        if isinstance(err, AbortPDU):
            raise
        _LOGGER.debug(
            "Object list of %s (%s) refused as a whole (%s); reading it element by element",
            device_obj,
            address,
            err,
        )
        return await _read_object_list_elements(app, address, device_obj)
