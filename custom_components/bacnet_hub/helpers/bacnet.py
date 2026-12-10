from __future__ import annotations

import ipaddress
import re
from typing import Any

from ..const import (
    CONF_BBMD_ADDRESS,
    CONF_FOREIGN_TTL,
    CONF_NETWORK_MODE,
    DEFAULT_FOREIGN_TTL,
    MAX_FOREIGN_TTL,
    NETWORK_MODE_FOREIGN,
)

_DEFAULT_PREFIX = 24
_INSTANCE_SUFFIX_RE = re.compile(r"(?:,|:)\s*(\d+)\s*$")


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except Exception:
        return None


def device_instance_from_identifier(value: Any) -> int | None:
    """Extract BACnet device instance from tuple/object/text forms."""
    if isinstance(value, tuple) and len(value) == 2:
        return _to_int(value[1])

    for attr in ("instance", "objectInstance", "instanceNumber"):
        try:
            inst = _to_int(getattr(value, attr, None))
        except Exception:
            inst = None
        if inst is not None:
            return inst

    text = str(value or "").strip()
    if not text:
        return None

    match = _INSTANCE_SUFFIX_RE.search(text)
    if match:
        return _to_int(match.group(1))

    return _to_int(text)


def prefix_to_netmask(prefix: int) -> str:
    """Convert IPv4 prefix length (0..32) to dotted netmask."""
    try:
        parsed = int(prefix)
    except Exception:
        parsed = _DEFAULT_PREFIX

    if parsed < 0 or parsed > 32:
        parsed = _DEFAULT_PREFIX

    if parsed <= 0:
        return "0.0.0.0"
    if parsed >= 32:
        return "255.255.255.255"

    mask = (0xFFFFFFFF << (32 - parsed)) & 0xFFFFFFFF
    return ".".join(str((mask >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _ascii_number(text: str, max_digits: int) -> int | None:
    if not (text.isascii() and text.isdigit()) or len(text) > max_digits:
        return None
    return int(text)


def normalize_bbmd_address(value: Any) -> str | None:
    """A BBMD address as ``ip`` or ``ip:port``; None unless it is an IPv4
    literal with an optional port (bacpypes3 resolves no host names).

    A network prefix (``ip/24``), which bacpypes3's HostNPort accepted and
    ignored, is dropped.
    """
    text = str(value or "").strip()
    host, sep, port_text = text.partition(":")
    host, slash, prefix_text = host.partition("/")
    if slash:
        prefix = _ascii_number(prefix_text, 2)
        if prefix is None or prefix > 32:
            return None
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return None
    if not sep:
        return str(ip)
    port = _ascii_number(port_text, 5)
    if port is None or not 1 <= port <= 65535:
        return None
    return f"{ip}:{port}"


def configured_bbmd_address(config: dict[str, Any]) -> Any:
    """The BBMD address as configured, before validation; None when the hub
    is no foreign device.

    Once the network mode is saved in the device settings it decides;
    before that the hand-set key "foreign" of older versions applies, unless
    a hand-set "bbmd" key makes the hub a BBMD, which took precedence before.
    """
    mode = config.get(CONF_NETWORK_MODE)
    if mode == NETWORK_MODE_FOREIGN:
        return config.get(CONF_BBMD_ADDRESS)
    if mode is None and config.get("bbmd") is None:
        return config.get("foreign")
    return None


def foreign_device_settings(config: dict[str, Any]) -> tuple[str | None, int]:
    """BBMD address (None: no foreign device registration) and TTL, from the
    device settings or the hand-set "ttl" key of older versions. Without a
    TTL the registration lasts DEFAULT_FOREIGN_TTL seconds.
    """
    mode = config.get(CONF_NETWORK_MODE)
    address = normalize_bbmd_address(configured_bbmd_address(config))
    ttl = _to_int(config.get(CONF_FOREIGN_TTL) if mode is not None else config.get("ttl"))
    if ttl is None or ttl <= 0:
        ttl = DEFAULT_FOREIGN_TTL
    return address, min(ttl, MAX_FOREIGN_TTL)
