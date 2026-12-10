from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List

import voluptuous as vol

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration

from homeassistant.helpers import target as target_helper

from .helpers.bacnet import prefix_to_netmask as _prefix_to_netmask
from .const import (
    CONF_ADDRESS,
    CONF_IMPORT_LABEL,
    CONF_IMPORT_LABELS,
    CONF_INSTANCE,
    CONF_PUBLISH_MODE,
    DEFAULT_PUBLISH_MODE,
    DOMAIN,
    KEY_CLIENT_COV_UNSUPPORTED,
    KEY_CLIENT_POINT_ENTITIES,
    POINT_MISSING_KEY,
    hub_display_name,
    PUBLISH_MODE_LABELS,
    published_entity_id,
    published_observer_platform,
    published_observer_unique_id,
)
from .client_runtime import _hub_device_id_set, _point_platform, _point_unique_id
from .device_health import async_clear_device_health
from .client_updates import KEY_CLIENT_UPDATES
from .discovery import (
    entity_mapping_candidates,
    entity_exists,
    entity_ids_for_labels,
    mapping_friendly_name,
    mapping_key,
)

_LOGGER = logging.getLogger(__name__)

KEY_SERVERS = "servers"
KEY_LOCKS = "locks"
KEY_PUBLISHED_CACHE = "published"
KEY_SUPPRESS_RELOAD = "suppress_reload"
KEY_SYNC_UNSUB = "sync_unsub"
KEY_EVENT_SYNC_TASKS = "event_sync_tasks"
KEY_RELOAD_LOCKS = "reload_locks"
KEY_LAST_RELOAD_FP = "last_reload_fingerprint"
KEY_CLIENT_IAM_CACHE = "client_iam_cache"
KEY_FRONTEND_REGISTERED = "frontend_registered"

FRONTEND_SCRIPT_URL = "/bacnet_hub/bacnet-release-feature.js"

SERVICE_RELEASE = "release"
ATTR_PRIORITY = "priority"
# 8 = "Manual Operator" per the BACnet priority table.
DEFAULT_RELEASE_PRIORITY = 8
SERVICE_RELEASE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional(ATTR_PRIORITY, default=DEFAULT_RELEASE_PRIORITY): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=16)
        )
    }
)
SERVICE_SET_OUT_OF_SERVICE = "set_out_of_service"
ATTR_OUT_OF_SERVICE = "out_of_service"
SERVICE_SET_OUT_OF_SERVICE_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_OUT_OF_SERVICE): cv.boolean}
)
SERVICE_SET_PRESENT_VALUE = "set_present_value"
SERVICE_REMOVE_MISSING_POINTS = "remove_missing_points"
ATTR_VALUE = "value"
# The value is interpreted per object type by the entity (number, on/off,
# state number or text); accept the raw scalar here.
SERVICE_SET_PRESENT_VALUE_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_VALUE): vol.Any(bool, int, float, str)}
)

EVENT_ENTITY_REGISTRY_UPDATED = "entity_registry_updated"
EVENT_DEVICE_REGISTRY_UPDATED = "device_registry_updated"
EVENT_LABEL_REGISTRY_UPDATED = "label_registry_updated"
EVENT_AREA_REGISTRY_UPDATED = "area_registry_updated"
EVENT_SYNC_DEBOUNCE_SECONDS = 2.0

PLATFORMS: List[str] = ["sensor", "number", "switch", "select", "text", "binary_sensor"]

# Optional: if True, we write the updated friendly_names
# back to entry.options (once). We then suppress the reload.
PERSIST_FRIENDLY_ON_START = True


def _ensure_domain(hass: HomeAssistant) -> Dict[str, Any]:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(KEY_SERVERS, {})
    hass.data[DOMAIN].setdefault(KEY_LOCKS, {})
    hass.data[DOMAIN].setdefault(KEY_PUBLISHED_CACHE, {})
    hass.data[DOMAIN].setdefault(KEY_SYNC_UNSUB, {})
    hass.data[DOMAIN].setdefault(KEY_EVENT_SYNC_TASKS, {})
    hass.data[DOMAIN].setdefault(KEY_RELOAD_LOCKS, {})
    hass.data[DOMAIN].setdefault(KEY_LAST_RELOAD_FP, {})
    hass.data[DOMAIN].setdefault(KEY_CLIENT_IAM_CACHE, {})
    return hass.data[DOMAIN]


def _normalize_publish_mode(value: Any) -> str:
    mode = str(value or DEFAULT_PUBLISH_MODE).strip().lower()
    if mode == PUBLISH_MODE_LABELS:
        return mode
    return PUBLISH_MODE_LABELS


def _as_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return fallback


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        txt = value.strip()
        return [txt] if txt else []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _adapter_get(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(key, default)
    return getattr(entry, key, default)


def _normalize_mac(value: Any) -> str | None:
    raw = str(value or "").strip().lower().replace("-", ":")
    if not raw:
        return None
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", raw):
        return None
    return raw


async def _async_network_adapter_for_ip(hass: HomeAssistant, ip_address: str) -> dict[str, Any]:
    details: dict[str, Any] = {
        "mac_address": None,
        "interface": None,
        "network_prefix": None,
    }
    ip_address = str(ip_address or "").strip()

    try:
        from homeassistant.components.network import async_get_adapters
    except Exception:
        return details

    try:
        adapters = list(await async_get_adapters(hass))
    except Exception:
        _LOGGER.debug("Could not read network adapters from Home Assistant", exc_info=True)
        return details

    default_candidate: dict[str, Any] | None = None
    first_candidate: dict[str, Any] | None = None

    for adapter in adapters:
        is_default = bool(_adapter_get(adapter, "default", False))
        interface = str(_adapter_get(adapter, "name", "")).strip() or None
        adapter_mac = _normalize_mac(_adapter_get(adapter, "mac_address"))
        ipv4_entries = _adapter_get(adapter, "ipv4", []) or []
        for ip_entry in ipv4_entries:
            addr = str(_adapter_get(ip_entry, "address", "")).strip()
            prefix_raw = _adapter_get(ip_entry, "network_prefix", None)
            prefix: int | None = None
            try:
                maybe_prefix = int(prefix_raw)
                if 0 <= maybe_prefix <= 32:
                    prefix = maybe_prefix
            except Exception:
                pass

            candidate = {
                "mac_address": adapter_mac,
                "interface": interface,
                "network_prefix": prefix,
            }

            if first_candidate is None:
                first_candidate = candidate
            if is_default and default_candidate is None:
                default_candidate = candidate

            if ip_address and addr == ip_address:
                return candidate

    if default_candidate:
        return default_candidate
    if first_candidate:
        return first_candidate
    return details


def _options_fingerprint(options: Dict[str, Any]) -> str:
    """Stable fingerprint to suppress duplicate reloads for identical options."""
    try:
        return json.dumps(options or {}, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    except Exception:
        return repr(options or {})


def _refresh_friendly_names_inplace(hass: HomeAssistant, published: List[Dict[str, Any]]) -> bool:
    """Update friendly_name in-place from current HA state.

    An entity without a state (not loaded yet while Home Assistant starts, or
    removed) keeps its stored name instead of falling back to its entity ID.
    """
    changed = False
    for mapping in (published or []):
        entity_id = mapping.get("entity_id")
        if not entity_id:
            continue
        if mapping.get("friendly_name") and hass.states.get(entity_id) is None:
            continue
        new_name = mapping_friendly_name(hass, mapping)
        old_name = mapping.get("friendly_name")
        if new_name and new_name != old_name:
            mapping["friendly_name"] = new_name
            changed = True
    return changed


def _save_options_without_reload(
    hass: HomeAssistant, entry: ConfigEntry, new_options: Dict[str, Any]
) -> bool:
    """Save options that need no reload, such as synchronized friendly names.

    The update listener skips one call while KEY_SUPPRESS_RELOAD is set, but
    Home Assistant only calls it when the options really changed, and only
    once it is registered at the end of async_setup_entry. A flag left behind
    would swallow the next real options change, for example one made in the
    options flow, so it is set only when a listener call will consume it.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    listener_registered = bool(getattr(entry, "update_listeners", None))
    if listener_registered:
        domain_data[KEY_SUPPRESS_RELOAD] = True
    if hass.config_entries.async_update_entry(entry, options=new_options):
        return True
    domain_data.pop(KEY_SUPPRESS_RELOAD, None)
    return False


def _copy_published(published: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copies of the published mappings, so a change to them never reaches
    the dicts inside entry.options (Home Assistant compares old and new
    options to decide whether anything changed)."""
    return [dict(mapping) if isinstance(mapping, dict) else mapping for mapping in published]


def _entry_by_id(hass: HomeAssistant, entry_id: str) -> ConfigEntry | None:
    getter = getattr(hass.config_entries, "async_get_entry", None)
    if callable(getter):
        return getter(entry_id)

    entries = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        if entry.entry_id == entry_id:
            return entry
    return None


def _ensure_counter_floor(counters: Dict[str, int], published: List[Dict[str, Any]]) -> bool:
    changed = False
    max_by_type: Dict[str, int] = {}
    for mapping in published:
        if not isinstance(mapping, dict):
            continue
        object_type = str(mapping.get("object_type") or "")
        if not object_type:
            continue
        instance = _as_int(mapping.get("instance"), -1)
        if instance < 0:
            continue
        prev = max_by_type.get(object_type, -1)
        if instance > prev:
            max_by_type[object_type] = instance

    for object_type, max_instance in max_by_type.items():
        floor = max_instance + 1
        current = _as_int(counters.get(object_type), 0)
        if current < floor:
            counters[object_type] = floor
            changed = True
    return changed


def _next_higher_instance(
    object_type: str,
    counters: Dict[str, int],
    published: List[Dict[str, Any]],
) -> int:
    max_instance = -1
    for mapping in published:
        if mapping.get("object_type") != object_type:
            continue
        inst = _as_int(mapping.get("instance"), -1)
        if inst > max_instance:
            max_instance = inst

    floor = max_instance + 1
    return max(_as_int(counters.get(object_type), 0), floor)


def _allocate_instance(
    object_type: str,
    counters: Dict[str, int],
    published: List[Dict[str, Any]],
    preferred: int | None = None,
) -> int:
    used: set[int] = set()
    for mapping in published:
        if mapping.get("object_type") != object_type:
            continue
        inst = _as_int(mapping.get("instance"), -1)
        if inst >= 0:
            used.add(inst)

    if preferred is not None and preferred >= 0 and preferred not in used:
        instance = preferred
    else:
        instance = _next_higher_instance(object_type, counters, published)

    counters[object_type] = max(_as_int(counters.get(object_type), 0), instance + 1)
    return instance


def _instance_hint_key(map_key: str, object_type: str) -> str:
    return f"{map_key}|{object_type}"


def _expected_unique_ids(entry: ConfigEntry, published: List[Dict[str, Any]]) -> set[str]:
    expected: set[str] = set()
    merged = {**(entry.data or {}), **(entry.options or {})}
    hub_instance = merged.get(CONF_INSTANCE, 0)
    hub_address = merged.get(CONF_ADDRESS, "")

    for mapping in published:
        if not isinstance(mapping, dict):
            continue
        obj_type = str(mapping.get("object_type") or "")
        inst = _as_int(mapping.get("instance"), -1)
        if inst < 0:
            continue
        entity_domain = published_observer_platform(mapping)
        expected.add(
            published_observer_unique_id(
                hub_instance=hub_instance,
                hub_address=hub_address,
                object_type=obj_type,
                object_instance=inst,
                entity_domain=entity_domain,
            )
        )
    return expected


def _is_managed_published_unique_id(unique_id: str) -> bool:
    # Supported formats:
    # - bacnet_hub:hub:<hub_key>:<type-slug>:<instance>
    # - bacnet_hub:hub:<hub_key>:<type-slug>:<instance>:<entity-domain>
    parts = unique_id.split(":")
    if len(parts) < 5:
        return False
    if parts[0] != DOMAIN or parts[1] != "hub":
        return False
    managed_types = {"analog-value", "binary-value", "multi-state-value"}
    if parts[-2] in managed_types:
        return True
    if len(parts) >= 6 and parts[-3] in managed_types:
        return True
    return False


def _cleanup_removed_entities(hass: HomeAssistant, entry: ConfigEntry) -> int:
    """Drop registry entries of entity kinds this integration no longer creates.

    2.0 replaced the per-point release buttons with the bacnet_hub.release
    service and the per-device write-priority select with a global option;
    their registry entries would otherwise linger as "no longer provided".
    """
    registry = er.async_get(hass)
    removed = 0
    for reg_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        unique_id = str(reg_entry.unique_id or "")
        stale = (reg_entry.domain == "select" and unique_id.endswith("-write-priority")) or (
            reg_entry.domain == "button" and unique_id.endswith("-release")
        )
        if not stale:
            continue
        registry.async_remove(reg_entry.entity_id)
        removed += 1
    return removed


def _enable_integration_disabled_points(hass: HomeAssistant, entry: ConfigEntry) -> int:
    """Re-enable client point entities that only the integration had disabled.

    Up to 2.0 imported points were registered disabled by default, so every
    point had to be enabled by hand. Entries whose ``disabled_by`` is
    ``integration`` are switched on here; points a user disabled deliberately
    (``disabled_by == user``) are left alone.
    """
    registry = er.async_get(hass)
    enabled = 0
    for reg_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if reg_entry.disabled_by != er.RegistryEntryDisabler.INTEGRATION:
            continue
        if "-point-" not in str(reg_entry.unique_id or ""):
            continue
        try:
            registry.async_update_entity(reg_entry.entity_id, disabled_by=None)
            enabled += 1
        except Exception:
            _LOGGER.debug("Could not enable %s", reg_entry.entity_id, exc_info=True)
    return enabled


def _cleanup_orphan_published_entities(
    hass: HomeAssistant, entry: ConfigEntry, published: List[Dict[str, Any]]
) -> int:
    """Delete stale BACnet entities no longer present in published mappings."""
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    expected = _expected_unique_ids(entry, published)
    removed = 0

    for reg_entry in entries:
        unique_id = str(getattr(reg_entry, "unique_id", "") or "")
        entity_id = getattr(reg_entry, "entity_id", None)
        if not _is_managed_published_unique_id(unique_id):
            continue
        if unique_id in expected:
            continue
        if not entity_id:
            continue
        try:
            registry.async_remove(entity_id)
            removed += 1
        except Exception:
            _LOGGER.debug("Could not remove stale entity %s", entity_id, exc_info=True)

    return removed


def _remove_entry_registry_entities(hass: HomeAssistant, entry_id: str) -> int:
    """Remove all entity-registry entries bound to a config entry."""
    registry = er.async_get(hass)
    entries = list(er.async_entries_for_config_entry(registry, entry_id))
    removed = 0
    for reg_entry in entries:
        entity_id = getattr(reg_entry, "entity_id", None)
        if not entity_id:
            continue
        try:
            registry.async_remove(entity_id)
            removed += 1
        except Exception:
            _LOGGER.debug("Could not remove entity registry entry %s", entity_id, exc_info=True)
        try:
            hass.states.async_remove(entity_id)
        except Exception:
            pass
    return removed


def _remove_entry_registry_devices(hass: HomeAssistant, entry_id: str) -> int:
    """Remove all device-registry entries bound to a config entry."""
    registry = dr.async_get(hass)
    entries = list(dr.async_entries_for_config_entry(registry, entry_id))
    removed = 0
    for dev_entry in entries:
        device_id = getattr(dev_entry, "id", None)
        if not device_id:
            continue
        try:
            if registry.async_remove_device(device_id):
                removed += 1
        except Exception:
            _LOGGER.debug("Could not remove device registry entry %s", device_id, exc_info=True)
    return removed


def _hard_cleanup_entry_registries(hass: HomeAssistant, entry_id: str) -> tuple[int, int]:
    """Best-effort cleanup for stale registry artifacts of a config entry."""
    removed_entities = _remove_entry_registry_entities(hass, entry_id)
    removed_devices = _remove_entry_registry_devices(hass, entry_id)
    return removed_entities, removed_devices


def _normalize_published_entity_ids(
    hass: HomeAssistant, entry: ConfigEntry, published: List[Dict[str, Any]]
) -> int:
    """Force deterministic entity_ids for published points based on type+instance."""
    registry = er.async_get(hass)
    merged = {**(entry.data or {}), **(entry.options or {})}
    hub_instance = merged.get(CONF_INSTANCE, 0)
    hub_address = merged.get(CONF_ADDRESS, "")
    renamed = 0

    for mapping in published:
        if not isinstance(mapping, dict):
            continue
        object_type = str(mapping.get("object_type") or "")
        instance = _as_int(mapping.get("instance"), -1)
        if instance < 0:
            continue

        entity_domain = published_observer_platform(mapping)
        if entity_domain not in {"sensor", "binary_sensor", "number", "switch", "select", "text"}:
            continue

        unique_id = published_observer_unique_id(
            hub_instance=hub_instance,
            hub_address=hub_address,
            object_type=object_type,
            object_instance=instance,
            entity_domain=entity_domain,
        )
        wanted_entity_id = published_entity_id(
            entity_domain,
            object_type,
            instance,
            hub_instance,
        )
        current_entity_id = registry.async_get_entity_id(entity_domain, DOMAIN, unique_id)
        if not current_entity_id or current_entity_id == wanted_entity_id:
            continue

        try:
            registry.async_update_entity(current_entity_id, new_entity_id=wanted_entity_id)
            renamed += 1
        except Exception:
            _LOGGER.debug(
                "Could not rename %s to %s", current_entity_id, wanted_entity_id, exc_info=True
            )

    return renamed


def _auto_target_entity_ids(hass: HomeAssistant, options: Dict[str, Any], mode: str) -> set[str]:
    if mode != PUBLISH_MODE_LABELS:
        return set()

    label_ids = set(_as_string_list(options.get(CONF_IMPORT_LABELS)))
    if not label_ids:
        legacy_label = str(options.get(CONF_IMPORT_LABEL) or "").strip()
        if legacy_label:
            label_ids.add(legacy_label)

    if not label_ids:
        return set()

    return entity_ids_for_labels(hass, label_ids)


async def _async_sync_auto_mappings(hass: HomeAssistant, entry_id: str) -> bool:
    entry = _entry_by_id(hass, entry_id)
    if not entry:
        return False

    # Read from merged data/options so first setup works before options are explicitly saved.
    current_options = dict(entry.data or {})
    current_options.update(dict(entry.options or {}))
    had_legacy_ui_keys = any(
        key in current_options for key in ("ui_mode", "show_technical_ids", "label_template")
    )
    options = dict(current_options)
    # Migrate removed UI keys on next save/update.
    options.pop("ui_mode", None)
    options.pop("show_technical_ids", None)
    options.pop("label_template", None)

    had_legacy_mapping_keys = False

    mode = _normalize_publish_mode(options.get(CONF_PUBLISH_MODE, DEFAULT_PUBLISH_MODE))
    if mode != PUBLISH_MODE_LABELS:
        options[CONF_PUBLISH_MODE] = PUBLISH_MODE_LABELS
        mode = PUBLISH_MODE_LABELS
        had_legacy_mapping_keys = True

    label_ids = _as_string_list(options.get(CONF_IMPORT_LABELS))
    if not label_ids:
        legacy_label = str(options.get(CONF_IMPORT_LABEL) or "").strip()
        if legacy_label:
            options[CONF_IMPORT_LABELS] = [legacy_label]
            label_ids = [legacy_label]
            had_legacy_mapping_keys = True
    else:
        # Keep legacy single value aligned for compatibility.
        first_label = str(label_ids[0]).strip()
        if str(options.get(CONF_IMPORT_LABEL) or "").strip() != first_label:
            options[CONF_IMPORT_LABEL] = first_label
            had_legacy_mapping_keys = True

    published: List[Dict[str, Any]] = list(options.get("published", []))
    counters: Dict[str, int] = dict(options.get("counters", {}))
    instance_hints: Dict[str, int] = dict(options.get("instance_hints", {}))
    original_published = list(published)
    original_counters = dict(counters)
    original_instance_hints = dict(instance_hints)

    _ensure_counter_floor(counters, published)
    targets = _auto_target_entity_ids(hass, options, mode)
    startup_lenient = not hass.is_running

    kept: List[Dict[str, Any]] = []
    existing_mapping_keys: set[str] = set()
    removed_count = 0

    for mapping in published:
        if not isinstance(mapping, dict):
            continue
        current = dict(mapping)
        if "writable" in current:
            current.pop("writable", None)
            had_legacy_mapping_keys = True
        if (
            str(current.get("source_attr") or "").strip().lower() == "temperature"
            and str(current.get("write_action") or "").strip() == "climate_temperature"
        ):
            current["source_attr"] = "set_temperature"
            current["read_attr"] = "temperature"
            if current.get("cov_increment") is None:
                current["cov_increment"] = 0.1
            had_legacy_mapping_keys = True

        entity_id = str(current.get("entity_id") or "")
        if not entity_id:
            removed_count += 1
            continue
        if not entity_exists(hass, entity_id):
            removed_count += 1
            continue

        key = mapping_key(current)
        current_object_type = str(current.get("object_type") or "")
        current_instance = _as_int(current.get("instance"), -1)
        if current_object_type and current_instance >= 0:
            instance_hints[_instance_hint_key(key, current_object_type)] = current_instance
        if key in existing_mapping_keys:
            removed_count += 1
            continue

        is_auto = bool(current.get("auto", False))
        if not is_auto:
            # Manual mappings are no longer part of the simplified labels-only model.
            removed_count += 1
            continue

        auto_mode = str(current.get("auto_mode") or "")
        if auto_mode and auto_mode != mode:
            removed_count += 1
            continue
        if entity_id not in targets:
            if startup_lenient:
                kept.append(current)
                existing_mapping_keys.add(key)
                continue
            removed_count += 1
            continue

        candidates = entity_mapping_candidates(hass, entity_id)
        candidate_by_key = {mapping_key(spec): spec for spec in candidates}
        candidate = candidate_by_key.get(key)
        if not candidate:
            if startup_lenient:
                kept.append(current)
                existing_mapping_keys.add(key)
                continue
            removed_count += 1
            continue

        # Keep stable instance unless object type changed.
        old_object_type = str(current.get("object_type") or "")
        new_object_type = str(candidate.get("object_type") or "")
        if old_object_type != new_object_type:
            current["object_type"] = new_object_type
            preferred = _as_int(instance_hints.get(_instance_hint_key(key, new_object_type)), -1)
            current["instance"] = _allocate_instance(
                new_object_type,
                counters,
                kept,
                preferred=preferred if preferred >= 0 else None,
            )
        else:
            current["object_type"] = new_object_type
            instance_hints[_instance_hint_key(key, new_object_type)] = _as_int(
                current.get("instance"), 0
            )
        current["units"] = candidate.get("units")
        current["friendly_name"] = str(
            candidate.get("friendly_name") or mapping_friendly_name(hass, current)
        )
        if candidate.get("source_attr"):
            current["source_attr"] = candidate.get("source_attr")
        else:
            current.pop("source_attr", None)
        if candidate.get("read_attr"):
            current["read_attr"] = candidate.get("read_attr")
        else:
            current.pop("read_attr", None)
        if candidate.get("write_action"):
            current["write_action"] = candidate.get("write_action")
        else:
            current.pop("write_action", None)
        if candidate.get("mv_states"):
            current["mv_states"] = list(candidate.get("mv_states") or [])
        else:
            current.pop("mv_states", None)
        if candidate.get("hvac_on_mode"):
            current["hvac_on_mode"] = candidate.get("hvac_on_mode")
        else:
            current.pop("hvac_on_mode", None)
        if candidate.get("hvac_off_mode"):
            current["hvac_off_mode"] = candidate.get("hvac_off_mode")
        else:
            current.pop("hvac_off_mode", None)
        if candidate.get("cov_increment") is not None:
            current["cov_increment"] = float(candidate.get("cov_increment"))
        else:
            current.pop("cov_increment", None)

        kept.append(current)
        existing_mapping_keys.add(key)

    added_count = 0
    for entity_id in sorted(targets):
        if not entity_exists(hass, entity_id):
            continue
        if startup_lenient and hass.states.get(entity_id) is None:
            continue
        for candidate in entity_mapping_candidates(hass, entity_id):
            key = mapping_key(candidate)
            if key in existing_mapping_keys:
                continue

            object_type = str(candidate.get("object_type") or "").strip()
            if not object_type:
                continue

            preferred = _as_int(instance_hints.get(_instance_hint_key(key, object_type)), -1)
            instance = _allocate_instance(
                object_type,
                counters,
                kept,
                preferred=preferred if preferred >= 0 else None,
            )
            instance_hints[_instance_hint_key(key, object_type)] = instance
            new_map = {
                "entity_id": entity_id,
                "object_type": object_type,
                "instance": instance,
                "units": candidate.get("units"),
                "friendly_name": str(
                    candidate.get("friendly_name") or mapping_friendly_name(hass, candidate)
                ),
                "auto": True,
                "auto_mode": mode,
            }
            if candidate.get("source_attr"):
                new_map["source_attr"] = candidate.get("source_attr")
            if candidate.get("read_attr"):
                new_map["read_attr"] = candidate.get("read_attr")
            if candidate.get("write_action"):
                new_map["write_action"] = candidate.get("write_action")
            if candidate.get("mv_states"):
                new_map["mv_states"] = list(candidate.get("mv_states") or [])
            if candidate.get("hvac_on_mode"):
                new_map["hvac_on_mode"] = candidate.get("hvac_on_mode")
            if candidate.get("hvac_off_mode"):
                new_map["hvac_off_mode"] = candidate.get("hvac_off_mode")
            if candidate.get("cov_increment") is not None:
                new_map["cov_increment"] = float(candidate.get("cov_increment"))

            kept.append(new_map)
            existing_mapping_keys.add(key)
            added_count += 1

    changed = (
        (kept != original_published)
        or (counters != original_counters)
        or (instance_hints != original_instance_hints)
        or had_legacy_ui_keys
        or had_legacy_mapping_keys
    )
    if not changed:
        return False

    # Persist merged settings in options so subsequent sync cycles rely on one source of truth.
    new_options = dict(current_options)
    new_options.pop("ui_mode", None)
    new_options.pop("show_technical_ids", None)
    new_options.pop("label_template", None)
    new_options["published"] = kept
    new_options["counters"] = counters
    new_options["instance_hints"] = instance_hints
    # The update listener waits for the reload this update triggers, which
    # Home Assistant only does when the stored options actually change.
    if not hass.config_entries.async_update_entry(entry, options=new_options):
        return False
    _LOGGER.info(
        "Auto mapping sync updated entry %s (mode=%s, added=%d, removed=%d)",
        entry_id,
        mode,
        added_count,
        removed_count,
    )
    return True


def _cancel_event_sync_task(hass: HomeAssistant, entry_id: str) -> None:
    data = _ensure_domain(hass)
    tasks: dict[str, asyncio.Task] = data[KEY_EVENT_SYNC_TASKS]
    task = tasks.pop(entry_id, None)
    if task and not task.done():
        task.cancel()


def _schedule_event_sync(
    hass: HomeAssistant,
    entry_id: str,
    reason: str,
) -> None:
    data = _ensure_domain(hass)
    tasks: dict[str, asyncio.Task] = data[KEY_EVENT_SYNC_TASKS]

    prev = tasks.get(entry_id)
    if prev and not prev.done():
        prev.cancel()

    async def _run() -> None:
        try:
            await asyncio.sleep(EVENT_SYNC_DEBOUNCE_SECONDS)
            await _async_sync_auto_mappings(hass, entry_id)
            _LOGGER.debug("Event-driven sync executed for %s (%s)", entry_id, reason)
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOGGER.debug(
                "Event-driven sync failed for %s (%s)", entry_id, reason, exc_info=True
            )
        finally:
            if tasks.get(entry_id) is task:
                tasks.pop(entry_id, None)

    task = hass.async_create_background_task(
        _run(), name=f"{DOMAIN} event sync {entry_id}"
    )
    tasks[entry_id] = task


def _is_bacnet_generated_entity_id(entity_id: str) -> bool:
    if not entity_id or "." not in entity_id:
        return False
    object_id = entity_id.split(".", 1)[1]
    return object_id.startswith("bacnet_doi_") or object_id.startswith("bacnet_hub_")


def _start_event_sync(
    hass: HomeAssistant,
    entry_id: str,
):
    relevant_actions = {"create", "remove", "update"}

    @callback
    def _on_entity_registry_updated(event) -> None:
        event_data = event.data or {}
        action = str(event_data.get("action") or "").strip().lower()
        if action and action not in relevant_actions:
            return
        entity_id = str(event_data.get("entity_id") or "").strip()
        if _is_bacnet_generated_entity_id(entity_id):
            return
        if action == "update":
            changes = event_data.get("changes")
            if isinstance(changes, dict):
                relevant_change_keys = {"labels", "area_id", "device_id", "disabled_by", "hidden_by"}
                if not any(key in changes for key in relevant_change_keys):
                    return
        _schedule_event_sync(
            hass,
            entry_id,
            f"{EVENT_ENTITY_REGISTRY_UPDATED}:{action or 'n/a'}",
        )

    @callback
    def _on_device_registry_updated(event) -> None:
        event_data = event.data or {}
        action = str(event_data.get("action") or "").strip().lower()
        if action and action not in relevant_actions:
            return
        if action == "update":
            changes = event_data.get("changes")
            if isinstance(changes, dict):
                relevant_change_keys = {"labels", "area_id", "disabled_by"}
                if not any(key in changes for key in relevant_change_keys):
                    return
        _schedule_event_sync(
            hass,
            entry_id,
            f"{EVENT_DEVICE_REGISTRY_UPDATED}:{action or 'n/a'}",
        )

    @callback
    def _on_label_registry_updated(event) -> None:
        action = str((event.data or {}).get("action") or "").strip().lower()
        if action and action not in relevant_actions:
            return
        _schedule_event_sync(
            hass,
            entry_id,
            f"{EVENT_LABEL_REGISTRY_UPDATED}:{action or 'n/a'}",
        )

    @callback
    def _on_area_registry_updated(event) -> None:
        action = str((event.data or {}).get("action") or "").strip().lower()
        if action and action not in relevant_actions:
            return
        _schedule_event_sync(
            hass,
            entry_id,
            f"{EVENT_AREA_REGISTRY_UPDATED}:{action or 'n/a'}",
        )

    unsubs = [
        hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_registry_updated),
        hass.bus.async_listen(EVENT_DEVICE_REGISTRY_UPDATED, _on_device_registry_updated),
        hass.bus.async_listen(EVENT_LABEL_REGISTRY_UPDATED, _on_label_registry_updated),
        hass.bus.async_listen(EVENT_AREA_REGISTRY_UPDATED, _on_area_registry_updated),
    ]

    def _unsub() -> None:
        for unsub in unsubs:
            try:
                unsub()
            except Exception:
                pass

    return _unsub


def _start_sync_triggers(hass: HomeAssistant, entry_id: str):
    event_unsub = _start_event_sync(hass, entry_id)

    def _unsub_all() -> None:
        for unsub in (event_unsub,):
            try:
                unsub()
            except Exception:
                pass
        _cancel_event_sync_task(hass, entry_id)

    return _unsub_all


async def _async_extract_target_entity_ids(hass: HomeAssistant, call: ServiceCall) -> set[str]:
    """Resolve a service call's entity/device/area/label targets to entity ids."""
    selected = target_helper.async_extract_referenced_entity_ids(
        hass, target_helper.TargetSelection(call.data)
    )
    return set(selected.referenced) | set(selected.indirectly_referenced)


async def _async_call_point_targets(
    hass: HomeAssistant, entity_ids: set[str], action: Callable[[Any], Awaitable[None]]
) -> None:
    """Run an action on every target point entity.

    Errors are collected per entity and raised as one bundled exception at
    the end instead of aborting on the first failure.
    """
    if not entity_ids:
        raise ServiceValidationError("No target entities given")

    entities: dict = hass.data.get(DOMAIN, {}).get(KEY_CLIENT_POINT_ENTITIES, {})
    errors: list[Exception] = []
    messages: list[str] = []
    for entity_id in sorted(entity_ids):
        entity = entities.get(entity_id)
        if entity is None:
            err: Exception = ServiceValidationError(
                f"{entity_id}: not a loaded BACnet Hub point"
            )
            errors.append(err)
            messages.append(str(err))
            continue
        try:
            await action(entity)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            errors.append(err)
            messages.append(str(err))

    if not errors:
        return
    bundled = "; ".join(messages)
    if all(isinstance(err, ServiceValidationError) for err in errors):
        raise ServiceValidationError(bundled)
    raise HomeAssistantError(bundled)


async def _async_release_targets(
    hass: HomeAssistant, entity_ids: set[str], priority: int
) -> None:
    """Release the priority slot on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_release(int(priority))
    )


async def _async_set_out_of_service_targets(
    hass: HomeAssistant, entity_ids: set[str], enabled: bool
) -> None:
    """Write outOfService on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_set_out_of_service(bool(enabled))
    )


def _remove_missing_points(hass: HomeAssistant) -> list[str]:
    """Remove entities and cache entries of points their device no longer lists.

    Only points flagged as missing (by the import or an unknown-object
    answer) are touched. Returns the removed entity ids; registry entries of
    points without a loaded entity are removed by unique id.
    """
    data = hass.data.get(DOMAIN, {})
    registry = er.async_get(hass)
    loaded: dict = data.get(KEY_CLIENT_POINT_ENTITIES, {})
    removed: list[str] = []
    for entry_id, clients in list(data.get("client_point_cache", {}).items()):
        # Registry entries of points that are not in the cache at all: left
        # over from objects that vanished before a restart rebuilt the cache.
        # Only clients with an imported cache are considered, so an offline
        # device does not lose its entities.
        # Keyed by (platform, unique id): the same object may have been
        # imported on another platform earlier (e.g. as binary_sensor while
        # it had no priorityArray); that stale twin must go as well.
        known: set[tuple[str, str]] = set()
        client_prefixes: list[str] = []
        for client_id, points in clients.items():
            if not points:
                continue
            client_prefixes.append(f"{entry_id}-{client_id}-point-")
            for point in points.values():
                point = point or {}
                known.add(
                    (
                        _point_platform(point),
                        _point_unique_id(
                            entry_id,
                            client_id,
                            str(point.get("type_slug") or ""),
                            int(point.get("object_instance") or 0),
                        ),
                    )
                )
        for reg in list(er.async_entries_for_config_entry(registry, entry_id)):
            unique_id = str(reg.unique_id or "")
            if (reg.domain, unique_id) in known or not any(
                unique_id.startswith(prefix) for prefix in client_prefixes
            ):
                continue
            try:
                registry.async_remove(reg.entity_id)
                removed.append(reg.entity_id)
            except Exception:
                _LOGGER.debug("Could not remove %s", reg.entity_id, exc_info=True)
        for client_id, points in list(clients.items()):
            for point_key, point in list(points.items()):
                if not (point or {}).get(POINT_MISSING_KEY):
                    continue
                entity_id = next(
                    (
                        eid
                        for eid, entity in loaded.items()
                        if getattr(entity, "_entry_id", None) == entry_id
                        and getattr(entity, "_client_id", None) == client_id
                        and getattr(entity, "_point_key", None) == point_key
                    ),
                    None,
                )
                if entity_id is None:
                    unique_id = _point_unique_id(
                        entry_id,
                        client_id,
                        str(point.get("type_slug") or ""),
                        int(point.get("object_instance") or 0),
                    )
                    entity_id = next(
                        (
                            reg.entity_id
                            for reg in er.async_entries_for_config_entry(registry, entry_id)
                            if reg.unique_id == unique_id
                        ),
                        None,
                    )
                if entity_id is not None:
                    try:
                        registry.async_remove(entity_id)
                        removed.append(entity_id)
                    except Exception:
                        _LOGGER.debug("Could not remove %s", entity_id, exc_info=True)
                points.pop(point_key, None)
    return removed


async def _async_set_present_value_targets(
    hass: HomeAssistant, entity_ids: set[str], value: Any
) -> None:
    """Write presentValue on every target entity."""
    await _async_call_point_targets(
        hass, entity_ids, lambda entity: entity.async_set_present_value(value)
    )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    data = _ensure_domain(hass)

    async def _svc_reload(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        servers: dict = data[KEY_SERVERS]
        if not entry_id:
            if len(servers) != 1:
                _LOGGER.error(
                    "Reload service called without entry_id, but %d entries exist.",
                    len(servers),
                )
                return
            entry_id = next(iter(servers.keys()))
        _LOGGER.info("Service reload for entry %s", entry_id)
        await hass.config_entries.async_reload(entry_id)

    async def _svc_release(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_release_targets(hass, entity_ids, int(call.data[ATTR_PRIORITY]))

    async def _svc_set_out_of_service(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_set_out_of_service_targets(
            hass, entity_ids, bool(call.data[ATTR_OUT_OF_SERVICE])
        )

    hass.services.async_register(DOMAIN, "reload", _svc_reload)
    hass.services.async_register(
        DOMAIN, SERVICE_RELEASE, _svc_release, schema=SERVICE_RELEASE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_OUT_OF_SERVICE,
        _svc_set_out_of_service,
        schema=SERVICE_SET_OUT_OF_SERVICE_SCHEMA,
    )

    async def _svc_set_present_value(call: ServiceCall) -> None:
        entity_ids = await _async_extract_target_entity_ids(hass, call)
        await _async_set_present_value_targets(hass, entity_ids, call.data[ATTR_VALUE])

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PRESENT_VALUE,
        _svc_set_present_value,
        schema=SERVICE_SET_PRESENT_VALUE_SCHEMA,
    )

    async def _svc_remove_missing_points(call: ServiceCall) -> ServiceResponse:
        removed = _remove_missing_points(hass)
        _LOGGER.info("Removed %d missing BACnet points: %s", len(removed), removed)
        return {"removed": len(removed), "entity_ids": removed}

    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_MISSING_POINTS,
        _svc_remove_missing_points,
        supports_response=SupportsResponse.OPTIONAL,
    )

    # Serve the bundled tile feature once per HA start (guarded for safety);
    # the manifest version acts as a cache buster so browsers pick up updates.
    if not data.get(KEY_FRONTEND_REGISTERED):
        integration = await async_get_integration(hass, DOMAIN)
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    FRONTEND_SCRIPT_URL,
                    str(Path(__file__).parent / "www" / "bacnet-release-feature.js"),
                    True,
                )
            ]
        )
        frontend.add_extra_js_url(
            hass, f"{FRONTEND_SCRIPT_URL}?v={integration.version}"
        )
        data[KEY_FRONTEND_REGISTERED] = True

    return True


async def _async_start_server(hass: HomeAssistant, entry_id: str, server: Any) -> None:
    """Start the hub's BACnet server.

    A port another program holds raises ConfigEntryNotReady, so Home
    Assistant retries the setup with a growing delay, and a repair issue
    says why; the issue goes once the server runs.
    """
    from .server import PORT_IN_USE_ERRNOS

    issue_id = f"port_in_use_{entry_id}"
    try:
        await server.start()
    except Exception as err:
        if getattr(server, "app", None) is not None:
            # Failed after binding: free the port for the next attempt.
            try:
                await server.stop()
            except Exception:
                _LOGGER.debug("Stopping the half-started server failed", exc_info=True)
        if not isinstance(err, OSError) or err.errno not in PORT_IN_USE_ERRNOS:
            raise
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="port_in_use",
            translation_placeholders={"port": str(server.udp_port)},
        )
        raise ConfigEntryNotReady(f"UDP port {server.udp_port} is in use") from err
    ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .server import BacnetHubServer

    data = _ensure_domain(hass)
    servers: dict[str, BacnetHubServer] = data[KEY_SERVERS]
    locks: dict[str, asyncio.Lock] = data[KEY_LOCKS]
    sync_unsubs: dict[str, Any] = data[KEY_SYNC_UNSUB]

    prev = servers.get(entry.entry_id)
    if prev is not None:
        _LOGGER.warning("Existing instance found for %s - stopping before re-setup.", entry.entry_id)
        try:
            await prev.stop()
        except Exception:
            _LOGGER.exception("Error stopping old instance.")
        finally:
            servers.pop(entry.entry_id, None)

    prev_unsub = sync_unsubs.pop(entry.entry_id, None)
    if prev_unsub:
        try:
            prev_unsub()
        except Exception:
            pass

    # Run one sync before startup so first install already has imported mappings
    # without requiring an extra manual reload.
    try:
        if await _async_sync_auto_mappings(hass, entry.entry_id):
            refreshed = _entry_by_id(hass, entry.entry_id)
            if refreshed is not None:
                entry = refreshed
    except Exception:
        _LOGGER.debug("Initial auto sync before setup failed for entry %s", entry.entry_id, exc_info=True)

    merged_config: Dict[str, Any] = {**(entry.data or {}), **(entry.options or {})}
    _LOGGER.debug("Merged options for %s (%s): %s", DOMAIN, entry.entry_id, merged_config)

    # The friendly-name sync below changes these mappings; working on copies
    # keeps entry.options untouched until the change is saved through
    # async_update_entry. Server, publisher and cache share these copies.
    published: List[Dict[str, Any]] = _copy_published(merged_config.get("published") or [])
    merged_config["published"] = published
    removed_stale_entities = _cleanup_orphan_published_entities(hass, entry, published)
    removed_stale_entities += _cleanup_removed_entities(hass, entry)
    if removed_stale_entities:
        _LOGGER.info(
            "Removed %d stale BACnet entities for entry %s",
            removed_stale_entities,
            entry.entry_id,
        )
    enabled_points = _enable_integration_disabled_points(hass, entry)
    if enabled_points:
        _LOGGER.info(
            "Enabled %d imported BACnet points for entry %s that were disabled by default",
            enabled_points,
            entry.entry_id,
        )

    updated_now = _refresh_friendly_names_inplace(hass, published)
    _LOGGER.debug(
        "Initial friendly_name sync: %d names updated",
        sum(1 for item in published if item.get("friendly_name")),
    )

    data[KEY_PUBLISHED_CACHE][entry.entry_id] = published

    if PERSIST_FRIENDLY_ON_START and updated_now:
        try:
            new_options = dict(entry.options or {})
            new_options["published"] = _copy_published(published)
            if _save_options_without_reload(hass, entry, new_options):
                _LOGGER.info("friendly_name updated in options (Entry %s).", entry.entry_id)
        except Exception:
            _LOGGER.exception("Could not update options (friendly_name sync).")

    async def _late_sync(_):
        try:
            late_published = list(hass.data[DOMAIN][KEY_PUBLISHED_CACHE].get(entry.entry_id, published))
            if _refresh_friendly_names_inplace(hass, late_published):
                hass.data[DOMAIN][KEY_PUBLISHED_CACHE][entry.entry_id] = late_published
                if PERSIST_FRIENDLY_ON_START:
                    new_options = dict(entry.options or {})
                    new_options["published"] = _copy_published(late_published)
                    if _save_options_without_reload(hass, entry, new_options):
                        _LOGGER.info("friendly_name updated again after start (Entry %s).", entry.entry_id)

                server = hass.data[DOMAIN][KEY_SERVERS].get(entry.entry_id)
                if server and server.publisher:
                    await server.publisher.update_descriptions()
                    _LOGGER.debug("BACnet descriptions updated after friendly_name sync")
        except Exception:
            _LOGGER.debug("Late friendly_name sync failed.", exc_info=True)

    server = BacnetHubServer(hass, merged_config, entry_id=entry.entry_id)
    lock = locks.setdefault(entry.entry_id, asyncio.Lock())

    async with lock:
        await _async_start_server(hass, entry.entry_id, server)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _late_sync)
    servers[entry.entry_id] = server
    adapter_details = await _async_network_adapter_for_ip(hass, server.ip_address)
    if adapter_details.get("mac_address"):
        server.mac_address = str(adapter_details["mac_address"])
    if adapter_details.get("interface"):
        server.network_interface = str(adapter_details["interface"])
    if isinstance(adapter_details.get("network_prefix"), int):
        server.network_prefix = int(adapter_details["network_prefix"])
        server.subnet_mask = _prefix_to_netmask(server.network_prefix)

    dev_reg = dr.async_get(hass)
    device_kwargs: dict[str, Any] = {
        "config_entry_id": entry.entry_id,
        "identifiers": {
            (DOMAIN, entry.entry_id),
            (DOMAIN, f"device-instance-{server.instance}"),
        },
        "manufacturer": server.vendor_name or "magliaral",
        "model": server.model_name or "BACnet Hub",
        "name": hub_display_name(server.instance),
        "sw_version": server.application_software_version or "unknown",
        "hw_version": None,
        "serial_number": None,
        "configuration_url": "https://github.com/magliaral/ha-bacnet-hub",
    }
    if server.mac_address:
        device_kwargs["connections"] = {(dr.CONNECTION_NETWORK_MAC, server.mac_address)}

    device_entry = dev_reg.async_get_or_create(**device_kwargs)
    # Client devices link to the hub via via_device_id (registry id), so the
    # id must be known before any client entity builds its DeviceInfo.
    _hub_device_id_set(hass, entry.entry_id, device_entry.id)
    try:
        dev_reg.async_update_device(
            device_entry.id,
            serial_number=None,
            hw_version=None,
        )
    except Exception:
        _LOGGER.debug("Could not clear hub serial/hardware fields", exc_info=True)

    # Keep deterministic creation order: diagnostics sensors first, then writable points, then binary sensors.
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    await hass.config_entries.async_forward_entry_setups(entry, ["number"])
    await hass.config_entries.async_forward_entry_setups(entry, ["switch"])
    await hass.config_entries.async_forward_entry_setups(entry, ["select"])
    await hass.config_entries.async_forward_entry_setups(entry, ["text"])
    await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
    renamed_entities = _normalize_published_entity_ids(hass, entry, published)
    if renamed_entities:
        _LOGGER.info(
            "Normalized %d published entity IDs for entry %s",
            renamed_entities,
            entry.entry_id,
        )

    sync_unsubs[entry.entry_id] = _start_sync_triggers(hass, entry.entry_id)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # Avoid an immediate self-reload loop during HA startup.
    # Dynamic mapping updates are still handled by event-driven sync triggers.
    _LOGGER.info("%s started (Entry %s)", DOMAIN, entry.entry_id)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting client devices from the device registry.

    Refused only for the hub device itself (it represents this config entry
    and is recreated on every setup). Every other device on this entry is a
    discovered BACnet client: deleting one is always safe - a client that is
    still on the network simply reappears with its next I-Am / rescan, while
    stale clients (powered off, renumbered, test devices) finally go away.
    """
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        ident = str(identifier)
        if ident == entry.entry_id or ident.startswith("device-instance-"):
            return False
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = _ensure_domain(hass)
    servers: dict[str, Any] = data[KEY_SERVERS]
    locks: dict[str, asyncio.Lock] = data[KEY_LOCKS]
    sync_unsubs: dict[str, Any] = data[KEY_SYNC_UNSUB]
    event_sync_tasks: dict[str, asyncio.Task] = data[KEY_EVENT_SYNC_TASKS]
    reload_locks: dict[str, asyncio.Lock] = data[KEY_RELOAD_LOCKS]
    reload_fp: dict[str, str] = data[KEY_LAST_RELOAD_FP]

    unsub = sync_unsubs.pop(entry.entry_id, None)
    if unsub:
        try:
            unsub()
        except Exception:
            pass

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        removed_entities, removed_devices = _hard_cleanup_entry_registries(hass, entry.entry_id)
        _LOGGER.warning(
            "Platform unload returned False for entry %s. Fallback cleanup removed %d entities and %d devices.",
            entry.entry_id,
            removed_entities,
            removed_devices,
        )

    server = servers.pop(entry.entry_id, None)
    lock = locks.setdefault(entry.entry_id, asyncio.Lock())

    data[KEY_PUBLISHED_CACHE].pop(entry.entry_id, None)
    data.setdefault("client_diag_cache", {}).pop(entry.entry_id, None)
    data.setdefault("client_point_cache", {}).pop(entry.entry_id, None)
    data[KEY_CLIENT_IAM_CACHE].pop(entry.entry_id, None)
    data.setdefault(KEY_CLIENT_COV_UNSUPPORTED, {}).pop(entry.entry_id, None)
    # The entities unregistered from their pollers on unload; whatever is
    # left (failed platform unload) must not keep polling.
    for updates in data.setdefault(KEY_CLIENT_UPDATES, {}).pop(entry.entry_id, {}).values():
        updates.stop()
    pending = event_sync_tasks.pop(entry.entry_id, None)
    if pending and not pending.done():
        pending.cancel()
    reload_locks.pop(entry.entry_id, None)
    reload_fp.pop(entry.entry_id, None)

    if server is None:
        _LOGGER.debug("No running server for entry %s - nothing to unload.", entry.entry_id)
        return unload_ok

    async with lock:
        try:
            await server.stop()
        except Exception:
            _LOGGER.exception("Error stopping %s (Entry %s).", DOMAIN, entry.entry_id)

    _LOGGER.info("%s stopped (Entry %s)", DOMAIN, entry.entry_id)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Cleanup registry artifacts when a config entry is deleted."""
    data = _ensure_domain(hass)
    data[KEY_PUBLISHED_CACHE].pop(entry.entry_id, None)
    data.setdefault("client_diag_cache", {}).pop(entry.entry_id, None)
    data.setdefault("client_point_cache", {}).pop(entry.entry_id, None)
    data[KEY_CLIENT_IAM_CACHE].pop(entry.entry_id, None)
    # An entry removed while its setup was retrying was never unloaded.
    ir.async_delete_issue(hass, DOMAIN, f"port_in_use_{entry.entry_id}")
    async_clear_device_health(hass, entry.entry_id)

    removed_entities, removed_devices = _hard_cleanup_entry_registries(hass, entry.entry_id)
    if removed_entities or removed_devices:
        _LOGGER.info(
            "Removed registry leftovers for deleted entry %s (entities=%d, devices=%d).",
            entry.entry_id,
            removed_entities,
            removed_devices,
        )


@callback
async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    data = _ensure_domain(hass)
    reload_locks: dict[str, asyncio.Lock] = data[KEY_RELOAD_LOCKS]
    reload_fp: dict[str, str] = data[KEY_LAST_RELOAD_FP]
    reload_lock = reload_locks.setdefault(entry.entry_id, asyncio.Lock())

    async with reload_lock:
        if hass.data.get(DOMAIN, {}).pop(KEY_SUPPRESS_RELOAD, False):
            _LOGGER.debug("Reload suppressed (friendly names synchronized).")
            return

        try:
            changed = await _async_sync_auto_mappings(hass, entry.entry_id)
            if changed:
                # async_update_entry triggered another listener call that will do the reload.
                _LOGGER.debug(
                    "Auto sync adjusted options for %s (Entry %s); waiting for follow-up reload.",
                    DOMAIN,
                    entry.entry_id,
                )
                return
        except Exception:
            _LOGGER.debug("Auto sync before reload failed for entry %s", entry.entry_id, exc_info=True)

        current_entry = _entry_by_id(hass, entry.entry_id)
        if not current_entry:
            return

        options_fp = _options_fingerprint(dict(current_entry.options or {}))
        if reload_fp.get(entry.entry_id) == options_fp:
            _LOGGER.debug(
                "Skipping duplicate reload for %s (Entry %s): options unchanged.",
                DOMAIN,
                entry.entry_id,
            )
            return

        try:
            current_published: List[Dict[str, Any]] = list(
                (current_entry.options or {}).get("published", [])
            )
            removed = _cleanup_orphan_published_entities(hass, current_entry, current_published)
            if removed:
                _LOGGER.info(
                    "Removed %d stale BACnet entities for entry %s before reload",
                    removed,
                    entry.entry_id,
                )
        except Exception:
            _LOGGER.debug(
                "Orphan cleanup before reload failed for entry %s", entry.entry_id, exc_info=True
            )

        _LOGGER.debug("Options update for %s (Entry %s) - starting reload.", DOMAIN, entry.entry_id)
        await hass.config_entries.async_reload(entry.entry_id)
        reload_fp[entry.entry_id] = options_fp

