"""Reading properties of remote objects."""

from __future__ import annotations

import re
from typing import Any

from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.basetypes import ErrorType, PropertyIdentifier

from .throttle import answer_timeout

# Wait for a ReadPropertyMultiple answer this long after the request went
# out, then fall back to single reads: some devices drop the service
# silently while they answer ReadProperty. Every other request ends when
# bacpypes3 ends its transaction (apduTimeout x (retries + 1)).
RPM_ANSWER_SECONDS = 6.0


def property_slug(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "." in text:
        text = text.split(".")[-1]
    return re.sub(r"[^a-z0-9]+", "", text)


async def read_property(
    app: Any,
    address: str,
    objid: str,
    prop: str,
    array_index: int | None = None,
) -> Any:
    return await app.read_property(address, objid, prop, array_index=array_index)


def _property_identifier_name(value: Any) -> str:
    """Name of a bacpypes3 PropertyIdentifier (its str() is the number)."""
    name = getattr(value, "attr", None)
    if name:
        return str(name)
    try:
        name = getattr(PropertyIdentifier(value), "attr", None)
    except Exception:
        name = None
    return str(name or value)


def map_rpm_result(raw: Any, properties: list[str]) -> dict[str, Any] | None:
    """Map a ReadPropertyMultiple result onto the requested property names.

    bacpypes3 returns ``[(objid, propid, index, value), ...]`` with an
    ``ErrorType`` as value for properties the device does not have; a dict
    (test fakes, other wrappers) is accepted as is. Returns None when the
    result has neither shape.
    """
    if isinstance(raw, dict):
        return {prop: raw.get(prop) for prop in properties if prop in raw}
    if not isinstance(raw, (list, tuple)):
        return None
    by_slug = {property_slug(prop): prop for prop in properties}
    mapped: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 4:
            continue
        prop = by_slug.get(property_slug(_property_identifier_name(item[1])))
        if prop is None:
            continue
        value = item[3]
        mapped[prop] = None if isinstance(value, ErrorType) else value
    return mapped


async def read_properties(
    app: Any,
    address: str,
    objid: str,
    properties: list[str],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    unique_props: list[str] = []
    seen: set[str] = set()
    for prop in properties:
        key = str(prop).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        unique_props.append(key)

    rpm = getattr(app, "read_property_multiple", None)
    if callable(rpm):
        # bacpypes3 takes a flat list: object identifier, its property list,
        # next object identifier, ...
        try:
            with answer_timeout(RPM_ANSWER_SECONDS):
                raw = await rpm(address, [objid, unique_props])
        except (ErrorRejectAbortNack, Exception):
            raw = None
        mapped = map_rpm_result(raw, unique_props)
        if mapped is not None:
            result.update(mapped)
            if all(prop in result for prop in unique_props):
                return result

    for prop in unique_props:
        if prop in result:
            continue
        try:
            result[prop] = await read_property(app, address, objid, prop)
        except (ErrorRejectAbortNack, Exception):
            result[prop] = None
    return result


async def read_property_any_objid(
    app: Any,
    address: str,
    objids: list[str],
    prop: str,
) -> Any:
    last_err: BaseException | None = None
    for objid in objids:
        try:
            return await read_property(app, address, objid, prop)
        except (ErrorRejectAbortNack, Exception) as err:
            last_err = err
            continue
    if last_err:
        raise last_err
    return None
