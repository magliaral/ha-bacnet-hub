from __future__ import annotations

import re
from typing import Any

DOMAIN = "bacnet_hub"
DEFAULT_NAME = "BACnet Hub"

# hass.data[DOMAIN] key mapping entity_id -> live client point entity, used by
# the bacnet_hub.release service to resolve its targets across platforms.
KEY_CLIENT_POINT_ENTITIES = "client_point_entities"
# hass.data[DOMAIN] key holding, per entry and client, the
# "<object-type>:<property>" pairs a device declined or never answered for
# SubscribeCOVProperty; they are not requested again until the next start.
KEY_CLIENT_COV_UNSUPPORTED = "client_cov_unsupported"
# Point-cache flag: the device no longer lists the object (set by the import
# and by an unknown-object answer; cleared when the object is listed again).
POINT_MISSING_KEY = "_object_missing"
# Point-cache flag and reason: the point's entity is unavailable.
POINT_UNAVAILABLE_KEY = "_cov_unavailable"
POINT_UNAVAILABLE_REASON_KEY = "_cov_unavailable_reason"
# Per-point settings chosen in the options flow (see point_overrides): kept
# in the entry options under CONF_POINT_OVERRIDES, copied into the point
# cache under POINT_OVERRIDES_KEY by the import.
CONF_POINT_OVERRIDES = "point_overrides"
POINT_OVERRIDES_KEY = "_overrides"
DEFAULT_BACNET_OBJECT_NAME = "HA-BACnet-Hub"
DEFAULT_BACNET_DEVICE_DESCRIPTION = "BACnet Hub - Home Assistant Custom Integration"

CONF_ADDRESS = "address"
CONF_PORT = "port"
CONF_INSTANCE = "instance"
CONF_DEVICE_NAME = "device_name"
CONF_DEVICE_DESCRIPTION = "device_description"
CONF_OBJECTS_YAML = "objects_yaml"

CONF_DEBUG_BACPYPES = "debug_bacpypes"

# BACnet write priority used for commandable client points, configured once
# in the hub's device settings. 8 is "Manual Operator" per the BACnet
# priority table: writes from HA override the controller's own program until
# the slot is released again; 16 is the lowest priority.
CONF_WRITE_PRIORITY = "write_priority"
DEFAULT_WRITE_PRIORITY = 8
WRITE_PRIORITY_OPTIONS: list[int] = list(range(8, 17))

# Network mode of the hub's BACnet/IP port. As a foreign device the hub
# registers with a BBMD (ASHRAE 135 Annex J) and reaches devices of other
# subnets through it. Before these options are saved the hand-set entry keys
# "foreign" (BBMD address) and "ttl" of older versions apply.
CONF_NETWORK_MODE = "network_mode"
NETWORK_MODE_LOCAL = "local"
NETWORK_MODE_FOREIGN = "foreign"
NETWORK_MODES: list[str] = [NETWORK_MODE_LOCAL, NETWORK_MODE_FOREIGN]
CONF_BBMD_ADDRESS = "bbmd_address"
CONF_FOREIGN_TTL = "foreign_ttl"
DEFAULT_FOREIGN_TTL = 900
# fdSubscriptionLifetime is an Unsigned16; below 30 s the renewals only add
# traffic.
MIN_FOREIGN_TTL = 30
MAX_FOREIGN_TTL = 65535

CONF_PUBLISH_MODE = "publish_mode"
CONF_IMPORT_LABEL = "import_label"
CONF_IMPORT_LABELS = "import_labels"
CONF_IMPORT_AREAS = "import_areas"

PUBLISH_MODE_CLASSIC = "classic"
PUBLISH_MODE_LABELS = "labels"
PUBLISH_MODE_AREAS = "areas"

DEFAULT_PUBLISH_MODE = PUBLISH_MODE_LABELS
DEFAULT_IMPORT_LABEL_NAME = "BACnet"
DEFAULT_IMPORT_LABEL_ICON = "mdi:server-network-outline"
DEFAULT_IMPORT_LABEL_COLOR = "light-green"

MIRRORED_STATE_ATTRIBUTE_EXCLUDE = frozenset(
    {
        # Core entity presentation attributes managed by the mirror entity itself.
        "friendly_name",
        "icon",
        "unit_of_measurement",
        "device_class",
        "state_class",
        "entity_category",
    }
)


def _as_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return fallback


def _slug_part(value: Any, fallback: str = "unknown") -> str:
    text = str(value or "").strip().lower()
    if not text:
        return fallback
    slug = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return slug or fallback


def object_type_slug(object_type: str) -> str:
    text = str(object_type or "").strip()
    if not text:
        return "obj"
    # Convert BACnet style camelCase names to kebab-case (e.g. analogValue -> analog-value).
    return re.sub(r"(?<!^)(?=[A-Z])", "-", text).lower()


def stable_hub_key(instance: Any, address: Any) -> str:
    inst = _as_int(instance, 0)
    addr = _slug_part(address, fallback="addr_unknown")
    return f"inst_{inst}_{addr}"


def published_unique_id(
    *,
    hub_instance: Any,
    hub_address: Any,
    object_type: str,
    object_instance: Any,
) -> str:
    type_slug = object_type_slug(object_type)
    inst = _as_int(object_instance, 0)
    return f"{DOMAIN}:hub:{stable_hub_key(hub_instance, hub_address)}:{type_slug}:{inst}"


def published_suggested_object_id(
    object_type: str,
    object_instance: Any,
    hub_instance: Any | None = None,
) -> str:
    # Entity object IDs must be underscore-safe; HA entity_id does not keep hyphens.
    object_type_key = str(object_type or "").strip()
    if object_type_key == "analogValue":
        point_slug = "av"
    elif object_type_key == "binaryValue":
        point_slug = "bv"
    else:
        point_slug = object_type_slug(object_type_key).replace("-", "_")
    hub_inst = _as_int(hub_instance, 0)
    inst = _as_int(object_instance, 0)
    return f"bacnet_doi_{hub_inst}_{point_slug}_{inst}"


def published_entity_id(
    entity_domain: str,
    object_type: str,
    object_instance: Any,
    hub_instance: Any | None = None,
) -> str:
    return (
        f"{entity_domain}."
        f"{published_suggested_object_id(object_type, object_instance, hub_instance)}"
    )


def published_observer_platform(mapping: dict[str, Any]) -> str:
    object_type = str(mapping.get("object_type") or "").strip()
    # Published observers are intentionally read-only.
    # Use non-interactive platforms to avoid confusing UI toggles/sliders.
    if object_type == "binaryValue":
        return "binary_sensor"
    if object_type in {"analogValue", "multiStateValue"}:
        return "sensor"

    return "sensor"


def published_observer_is_config(mapping: dict[str, Any]) -> bool:
    source_attr = str(mapping.get("source_attr") or "").strip().lower()
    write_action = str(mapping.get("write_action") or "").strip().lower()
    if write_action in {"climate_hvac_mode", "climate_temperature"}:
        return True
    if source_attr in {"hvac_mode", "set_temperature", "temperature"}:
        return True
    return False


def published_observer_unique_id(
    *,
    hub_instance: Any,
    hub_address: Any,
    object_type: str,
    object_instance: Any,
    entity_domain: str,
) -> str:
    base = published_unique_id(
        hub_instance=hub_instance,
        hub_address=hub_address,
        object_type=object_type,
        object_instance=object_instance,
    )
    if entity_domain in {"sensor", "binary_sensor"}:
        return base
    return f"{base}:{entity_domain}"


def mirrored_state_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in (attrs or {}).items()
        if key not in MIRRORED_STATE_ATTRIBUTE_EXCLUDE
    }


def hub_display_name(instance: Any) -> str:
    return f"BACnet Hub ({_as_int(instance, 0)})"


def client_display_name(instance: Any, object_name: Any | None = None) -> str:
    inst = _as_int(instance, 0)
    name = str(object_name or "").strip()
    if name:
        return f"{name} ({inst})"
    return f"BACnet Client {inst}"


def client_iam_signal(entry_id: str) -> str:
    return f"{DOMAIN}_client_iam_{entry_id}"
