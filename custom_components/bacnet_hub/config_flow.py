from __future__ import annotations

import logging
import re
import socket
from typing import Any, Dict, Iterable, Optional

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector as sel

from .const import (
    CONF_BBMD_ADDRESS,
    CONF_DEBUG_BACPYPES,
    CONF_DEVICE_DESCRIPTION,
    CONF_DEVICE_NAME,
    CONF_FOREIGN_TTL,
    CONF_IMPORT_AREAS,
    CONF_IMPORT_LABEL,
    CONF_IMPORT_LABELS,
    CONF_NETWORK_MODE,
    CONF_POINT_OVERRIDES,
    CONF_PUBLISH_MODE,
    CONF_WRITE_PRIORITY,
    DEFAULT_BACNET_DEVICE_DESCRIPTION,
    DEFAULT_BACNET_OBJECT_NAME,
    DEFAULT_IMPORT_LABEL_COLOR,
    DEFAULT_IMPORT_LABEL_ICON,
    DEFAULT_IMPORT_LABEL_NAME,
    DEFAULT_WRITE_PRIORITY,
    DOMAIN,
    MAX_FOREIGN_TTL,
    MIN_FOREIGN_TTL,
    NETWORK_MODE_FOREIGN,
    NETWORK_MODE_LOCAL,
    NETWORK_MODES,
    POINT_MISSING_KEY,
    POINT_OVERRIDES_KEY,
    PUBLISH_MODE_LABELS,
    WRITE_PRIORITY_OPTIONS,
    client_display_name,
)
from .client_runtime import (
    CLIENT_POINT_SUPPORTED_TYPES,
    _client_cache_get,
    _client_instance_for,
    _entry_client_points,
    _point_is_commandable,
    _point_platform,
    _point_platform_choices,
    _point_unique_id,
    _safe_text,
)
from .discovery import label_choices
from .helpers.bacnet import foreign_device_settings, normalize_bbmd_address
from .point_overrides import (
    COV,
    PLATFORM,
    STATE_CLASS,
    STATE_CLASS_AUTO,
    STATE_CLASS_NONE,
    WRITE_TARGET,
    WRITE_TARGET_PRESENT_VALUE,
    WRITE_TARGET_RELINQUISH_DEFAULT,
    entry_overrides,
    override_key,
)
from .units import allowed_state_classes, point_unit

_LOGGER = logging.getLogger(__name__)

# Limits / Defaults
DEFAULT_INSTANCE = 8123
MIN_INSTANCE = 0
MAX_INSTANCE = 4_194_302
DEFAULT_PREFIX = 24
DEFAULT_PORT = 47808

_ADDR_RE = re.compile(
    r"^\s*(?P<ip>(\d{1,3}\.){3}\d{1,3})"
    r"(?:/(?P<prefix>\d{1,2}))?"
    r"(?::(?P<port>\d{1,5}))?\s*$"
)


def _as_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except Exception:
        return fallback


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _normalized_text(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return text or fallback


def _detect_local_ip() -> Optional[str]:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        socket.inet_aton(ip)
        return ip
    except Exception as err:
        _LOGGER.debug("Could not detect local IP: %s", err)
        return None


def _adapter_get(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(key, default)
    return getattr(entry, key, default)


def _iter_adapter_ipv4(adapters: Iterable[Any]) -> Iterable[tuple[str, int, bool]]:
    for adapter in adapters:
        is_default = bool(_adapter_get(adapter, "default", False))
        ipv4_entries = _adapter_get(adapter, "ipv4", []) or []
        for ip_entry in ipv4_entries:
            address = str(_adapter_get(ip_entry, "address", "")).strip()
            if not address:
                continue
            try:
                socket.inet_aton(address)
            except OSError:
                continue
            if address.startswith("127."):
                continue

            prefix_raw = _adapter_get(ip_entry, "network_prefix", DEFAULT_PREFIX)
            try:
                prefix = int(prefix_raw)
            except Exception:
                prefix = DEFAULT_PREFIX
            if prefix < 0 or prefix > 32:
                prefix = DEFAULT_PREFIX
            yield address, prefix, is_default


async def _async_detect_local_ipv4_and_prefix(
    hass: HomeAssistant,
) -> tuple[Optional[str], Optional[int]]:
    routed_ip = _detect_local_ip()

    adapters: list[Any] = []
    try:
        from homeassistant.components.network import async_get_adapters

        adapters = list(await async_get_adapters(hass))
    except Exception:
        _LOGGER.debug("Could not read network adapters from Home Assistant", exc_info=True)

    first_candidate: Optional[tuple[str, int]] = None
    default_candidate: Optional[tuple[str, int]] = None

    for ip, prefix, is_default in _iter_adapter_ipv4(adapters):
        if first_candidate is None:
            first_candidate = (ip, prefix)
        if is_default and default_candidate is None:
            default_candidate = (ip, prefix)
        if routed_ip and ip == routed_ip:
            return ip, prefix

    if routed_ip:
        if default_candidate:
            return routed_ip, default_candidate[1]
        return routed_ip, DEFAULT_PREFIX

    if default_candidate:
        return default_candidate
    if first_candidate:
        return first_candidate
    return None, None


async def _async_default_address(hass: HomeAssistant) -> str:
    ip, prefix = await _async_detect_local_ipv4_and_prefix(hass)
    if not ip:
        ip = "0.0.0.0"
    if prefix is None:
        prefix = DEFAULT_PREFIX
    return f"{ip}/{prefix}:{DEFAULT_PORT}"


def _validate_bacnet_address(addr: str) -> Optional[str]:
    if not addr or not isinstance(addr, str):
        return "invalid_address"

    match = _ADDR_RE.match(addr)
    if not match:
        return "invalid_address"

    ip = match.group("ip")
    try:
        parts = [int(x) for x in ip.split(".")]
        if any(p < 0 or p > 255 for p in parts):
            return "invalid_address"
    except Exception:
        return "invalid_address"

    prefix = match.group("prefix")
    if prefix is not None:
        try:
            prefix_int = int(prefix)
            if prefix_int < 0 or prefix_int > 32:
                return "invalid_address"
        except Exception:
            return "invalid_address"

    port = match.group("port")
    if port is not None:
        try:
            port_int = int(port)
            if port_int < 1 or port_int > 65535:
                return "invalid_address"
        except Exception:
            return "invalid_address"

    return None


def _label_entry_id(entry: Any) -> str:
    return str(getattr(entry, "label_id", None) or getattr(entry, "id", None) or "")


def _label_entry_name(entry: Any) -> str:
    return str(getattr(entry, "name", None) or "")


def _label_entries(hass: HomeAssistant) -> tuple[Any, Any, list[Any]]:
    try:
        from homeassistant.helpers import label_registry as lr
    except Exception:
        return None, None, []

    try:
        reg = lr.async_get(hass)
    except Exception:
        return lr, None, []

    entries: list[Any] = []
    try:
        if hasattr(lr, "async_list_labels"):
            entries = list(lr.async_list_labels(reg))
        elif hasattr(lr, "async_entries"):
            entries = list(lr.async_entries(reg))
        elif hasattr(reg, "labels"):
            labels_obj = getattr(reg, "labels")
            if isinstance(labels_obj, dict):
                entries = list(labels_obj.values())
            elif hasattr(labels_obj, "values"):
                entries = list(labels_obj.values())
    except Exception:
        entries = []

    return lr, reg, entries


async def _async_ensure_default_label(hass: HomeAssistant) -> str:
    lr_mod, label_reg, entries = _label_entries(hass)
    if not lr_mod or not label_reg:
        return ""

    wanted = DEFAULT_IMPORT_LABEL_NAME.strip().lower()
    for entry in entries:
        if _label_entry_name(entry).strip().lower() == wanted:
            return _label_entry_id(entry)

    create_attempts = (
        {
            "name": DEFAULT_IMPORT_LABEL_NAME,
            "icon": DEFAULT_IMPORT_LABEL_ICON,
            "color": DEFAULT_IMPORT_LABEL_COLOR,
        },
        {
            "name": DEFAULT_IMPORT_LABEL_NAME,
            "icon": DEFAULT_IMPORT_LABEL_ICON,
        },
        {
            "name": DEFAULT_IMPORT_LABEL_NAME,
        },
    )

    for kwargs in create_attempts:
        for fn_name in ("async_create", "async_create_label"):
            fn = getattr(label_reg, fn_name, None)
            if not callable(fn):
                continue
            try:
                created = fn(**kwargs)
                created_id = _label_entry_id(created)
                if created_id:
                    _LOGGER.info("Created default label '%s' (%s)", DEFAULT_IMPORT_LABEL_NAME, created_id)
                    return created_id
            except TypeError:
                continue
            except Exception:
                _LOGGER.debug("Could not create label via %s(%s)", fn_name, kwargs, exc_info=True)

    # Final fallback: refresh and search by name again.
    _, _, refreshed = _label_entries(hass)
    for entry in refreshed:
        if _label_entry_name(entry).strip().lower() == wanted:
            return _label_entry_id(entry)

    return ""


# Selector translation keys of the point settings
_SELECTOR_PLATFORM = "point_platform"
_SELECTOR_STATE_CLASS = "point_state_class"
_SELECTOR_WRITE_TARGET = "point_write_target"
# Point list order: by object type as the import knows them, then instance.
_TYPE_ORDER = {slug: index for index, (slug, _) in enumerate(CLIENT_POINT_SUPPORTED_TYPES.values())}
_ANALOG_SLUGS = frozenset({"ai", "ao", "av"})


def _point_label(point: Dict[str, Any], customized: bool) -> str:
    """e.g. "Room temperature (AI 1)"; customized points are marked."""
    type_slug = str(point.get("type_slug") or "")
    name = _safe_text(point.get("description")) or _safe_text(point.get("object_name"))
    ident = f"{type_slug.upper()} {point.get('object_instance')}"
    label = f"{name} ({ident})" if name else ident
    return f"✎ {label}" if customized else label


def _move_point_entity(
    registry: er.EntityRegistry,
    entry: Any,
    unique_id: str,
    old_domain: str,
    new_domain: str,
) -> None:
    """Carry a point's entity over to the platform chosen for it.

    The old domain's registry entry goes; the name, icon, area, labels and
    aliases it was given and whether it is disabled or hidden move to the
    new domain's entry, which keeps the object id, so only the domain part
    of the entity ID changes.
    """
    old_entity_id = registry.async_get_entity_id(old_domain, DOMAIN, unique_id)
    if old_entity_id is None:
        return
    old = registry.async_get(old_entity_id)
    registry.async_remove(old_entity_id)
    new = registry.async_get_or_create(
        new_domain,
        DOMAIN,
        unique_id,
        suggested_object_id=split_entity_id(old_entity_id)[1],
        config_entry=entry,
        device_id=old.device_id,
    )
    registry.async_update_entity(
        new.entity_id,
        name=old.name,
        icon=old.icon,
        area_id=old.area_id,
        labels=set(old.labels),
        aliases=old.aliases,
        disabled_by=old.disabled_by,
        hidden_by=old.hidden_by,
    )


def _current_labels_from_store(store: Dict[str, Any]) -> list[str]:
    labels = _as_string_list(store.get(CONF_IMPORT_LABELS))
    if labels:
        return labels

    legacy = str(store.get(CONF_IMPORT_LABEL) or "").strip()
    return [legacy] if legacy else []


class BacnetHubConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        errors: Dict[str, str] = {}
        default_address = await _async_default_address(self.hass)
        placeholders = {
            "min": f"{MIN_INSTANCE}",
            "max": "4194302",
            "default": f"{DEFAULT_INSTANCE}",
            "addr_hint": "e.g. 192.168.31.36/24:47808",
        }

        if user_input is not None:
            try:
                inst = int(user_input.get("instance", DEFAULT_INSTANCE))
                if inst < MIN_INSTANCE or inst > MAX_INSTANCE:
                    raise ValueError
            except Exception:
                errors["instance"] = "invalid_int"
                inst = DEFAULT_INSTANCE

            addr = (user_input.get("address") or "").strip()
            if not addr:
                addr = default_address
            err = _validate_bacnet_address(addr)
            if err:
                errors["address"] = err

            object_name = _normalized_text(
                user_input.get(CONF_DEVICE_NAME), DEFAULT_BACNET_OBJECT_NAME
            )
            device_description = _normalized_text(
                user_input.get(CONF_DEVICE_DESCRIPTION), DEFAULT_BACNET_DEVICE_DESCRIPTION
            )

            if not errors:
                default_label_id = await _async_ensure_default_label(self.hass)
                default_labels = [default_label_id] if default_label_id else []
                data: Dict[str, Any] = {
                    "instance": inst,
                    "address": addr,
                    CONF_DEVICE_NAME: object_name,
                    CONF_DEVICE_DESCRIPTION: device_description,
                    CONF_PUBLISH_MODE: PUBLISH_MODE_LABELS,
                    CONF_IMPORT_LABELS: default_labels,
                    "published": [],
                    "counters": {
                        "analogValue": 0,
                        "binaryValue": 0,
                        "multiStateValue": 0,
                    },
                }
                if default_labels:
                    data[CONF_IMPORT_LABEL] = default_labels[0]

                return self.async_create_entry(
                    title="BACnet - Hub",
                    data=data,
                )

        schema = vol.Schema(
            {
                vol.Required("instance", default=DEFAULT_INSTANCE): sel.NumberSelector(
                    sel.NumberSelectorConfig(
                        min=MIN_INSTANCE,
                        max=MAX_INSTANCE,
                        step=1,
                        mode=sel.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required("address", default=default_address): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_DEVICE_NAME, default=DEFAULT_BACNET_OBJECT_NAME): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_DEVICE_DESCRIPTION, default=DEFAULT_BACNET_DEVICE_DESCRIPTION
                ): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_import(self, user_input: Dict) -> ConfigFlowResult:
        return await self.async_step_user(user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return BacnetHubOptionsFlow(config_entry)


class BacnetHubOptionsFlow(OptionsFlow):
    def __init__(self, config_entry) -> None:
        self._entry = config_entry
        self._opts: Dict[str, Any] = dict(config_entry.options or {})
        entry_data = dict(config_entry.data or {})

        for key in (
            "instance",
            "address",
            CONF_DEVICE_NAME,
            CONF_DEVICE_DESCRIPTION,
            "published",
            "counters",
            CONF_PUBLISH_MODE,
            CONF_IMPORT_LABELS,
            CONF_IMPORT_LABEL,
        ):
            if key not in self._opts and key in entry_data:
                self._opts[key] = entry_data[key]

        self._opts.pop("ui_mode", None)
        self._opts.pop("show_technical_ids", None)
        self._opts.pop("label_template", None)
        self._opts.pop("_edit_index", None)
        self._previous_mode = str(self._opts.get(CONF_PUBLISH_MODE) or "").strip().lower()
        self._previous_labels = set(_current_labels_from_store(self._opts))
        # Point settings being edited, and the device and point the steps
        # work on.
        self._overrides: Dict[str, Dict[str, Any]] = entry_overrides(config_entry.options)
        self._client_id: str | None = None
        self._point_key: str | None = None

    async def async_step_init(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["device", "points"])

    # ----- point settings

    def _devices(self) -> Dict[str, str]:
        """Devices with imported points: client id -> label."""
        devices: Dict[str, str] = {}
        for client_id, points in _entry_client_points(self.hass, self._entry.entry_id).items():
            listed = [point for point in points.values() if point and not point.get(POINT_MISSING_KEY)]
            if not listed:
                continue
            instance = _client_instance_for(listed[0], str(client_id))
            name = _client_cache_get(self.hass, self._entry.entry_id, str(client_id)).get("name")
            devices[str(client_id)] = f"{name or client_display_name(instance)} ({instance})"
        return dict(sorted(devices.items(), key=lambda item: item[1].casefold()))

    def _points(self) -> Dict[str, Dict[str, Any]]:
        """The chosen device's listed points, without their stored settings."""
        points = _entry_client_points(self.hass, self._entry.entry_id).get(self._client_id or "", {})
        listed = {
            str(point_key): {key: value for key, value in point.items() if key != POINT_OVERRIDES_KEY}
            for point_key, point in points.items()
            if point and not point.get(POINT_MISSING_KEY)
        }
        return dict(
            sorted(
                listed.items(),
                key=lambda item: (
                    _TYPE_ORDER.get(str(item[1].get("type_slug")), len(_TYPE_ORDER)),
                    int(item[1].get("object_instance") or 0),
                ),
            )
        )

    def _override_key(self, point: Dict[str, Any]) -> str:
        return override_key(_client_instance_for(point, self._client_id or ""), self._point_key or "")

    async def async_step_points(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        """Choose the device; skipped when there is only one."""
        devices = self._devices()
        if not devices:
            return self.async_abort(reason="no_points")
        if user_input is not None and user_input.get("device") in devices:
            self._client_id = str(user_input["device"])
            return await self.async_step_point_select()
        if user_input is None and len(devices) == 1:
            self._client_id = next(iter(devices))
            return await self.async_step_point_select()
        schema = vol.Schema(
            {
                vol.Required(
                    "device",
                    default=self._client_id if self._client_id in devices else next(iter(devices)),
                ): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=[
                            sel.SelectOptionDict(value=client_id, label=label)
                            for client_id, label in devices.items()
                        ],
                        mode=sel.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="points", data_schema=schema)

    async def async_step_point_select(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        points = self._points()
        if not points:
            return self.async_abort(reason="no_points")
        if user_input is not None and user_input.get("point") in points:
            self._point_key = str(user_input["point"])
            return await self.async_step_point()
        options = []
        for point_key, point in points.items():
            customized = override_key(_client_instance_for(point, self._client_id or ""), point_key)
            options.append(
                sel.SelectOptionDict(
                    value=point_key, label=_point_label(point, customized in self._overrides)
                )
            )
        default = self._point_key if self._point_key in points else next(iter(points))
        schema = vol.Schema(
            {
                vol.Required("point", default=default): sel.SelectSelector(
                    sel.SelectSelectorConfig(options=options, mode=sel.SelectSelectorMode.DROPDOWN)
                ),
            }
        )
        return self.async_show_form(
            step_id="point_select",
            data_schema=schema,
            description_placeholders={"device": self._devices().get(self._client_id or "", "")},
        )

    async def async_step_point(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        """Settings of one point; only deviations from its defaults are kept."""
        point = self._points().get(self._point_key or "")
        if point is None:
            return await self.async_step_point_select()
        key = self._override_key(point)
        current = self._overrides.get(key, {})
        platforms = _point_platform_choices(point)
        state_classes: list[str] = []
        if str(point.get("type_slug")) in _ANALOG_SLUGS and "sensor" in platforms:
            state_classes = [STATE_CLASS_AUTO, STATE_CLASS_NONE] + [
                str(state_class)
                for state_class in allowed_state_classes(point_unit(point.get("unit")).device_class)
            ]
        # Commandable points shown writable by default (number, switch, select)
        write_targets: list[str] = []
        if _point_is_commandable(point) and len(platforms) > 1:
            write_targets = [WRITE_TARGET_PRESENT_VALUE, WRITE_TARGET_RELINQUISH_DEFAULT]

        if user_input is not None:
            chosen: Dict[str, Any] = {}
            platform = user_input.get(PLATFORM)
            if platform in platforms[1:]:
                chosen[PLATFORM] = platform
            if user_input.get(COV, True) is False:
                chosen[COV] = False
            state_class = user_input.get(STATE_CLASS)
            if (
                state_class in state_classes
                and state_class != STATE_CLASS_AUTO
                and chosen.get(PLATFORM, platforms[0]) == "sensor"
            ):
                chosen[STATE_CLASS] = state_class
            if user_input.get(WRITE_TARGET) == WRITE_TARGET_RELINQUISH_DEFAULT and write_targets:
                chosen[WRITE_TARGET] = WRITE_TARGET_RELINQUISH_DEFAULT
            if chosen:
                self._overrides[key] = chosen
            else:
                self._overrides.pop(key, None)
            menu = ["point_select", "points_save"]
            if len(self._devices()) > 1:
                menu.insert(1, "points")
            return self.async_show_menu(step_id="point_done", menu_options=menu)

        fields: Dict[Any, Any] = {}
        if len(platforms) > 1:
            default_platform = current.get(PLATFORM)
            if default_platform not in platforms:
                default_platform = platforms[0]
            fields[vol.Required(PLATFORM, default=default_platform)] = sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=platforms,
                    mode=sel.SelectSelectorMode.DROPDOWN,
                    translation_key=_SELECTOR_PLATFORM,
                )
            )
        fields[vol.Required(COV, default=current.get(COV, True))] = sel.BooleanSelector()
        if state_classes:
            default_state_class = current.get(STATE_CLASS, STATE_CLASS_AUTO)
            if default_state_class not in state_classes:
                default_state_class = STATE_CLASS_AUTO
            fields[vol.Required(STATE_CLASS, default=default_state_class)] = sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=state_classes,
                    mode=sel.SelectSelectorMode.DROPDOWN,
                    translation_key=_SELECTOR_STATE_CLASS,
                )
            )
        if write_targets:
            fields[
                vol.Required(WRITE_TARGET, default=current.get(WRITE_TARGET, WRITE_TARGET_PRESENT_VALUE))
            ] = sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=write_targets,
                    mode=sel.SelectSelectorMode.DROPDOWN,
                    translation_key=_SELECTOR_WRITE_TARGET,
                )
            )
        return self.async_show_form(
            step_id="point",
            data_schema=vol.Schema(fields),
            description_placeholders={"point": _point_label(point, False)},
        )

    async def async_step_points_save(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        """Store the point settings; entities whose platform changes move
        before the reload creates them on the new one."""
        before = entry_overrides(self._entry.options)
        registry = er.async_get(self.hass)
        for client_id, points in _entry_client_points(self.hass, self._entry.entry_id).items():
            for point_key, raw in points.items():
                if not raw:
                    continue
                point = {key: value for key, value in raw.items() if key != POINT_OVERRIDES_KEY}
                key = override_key(_client_instance_for(point, str(client_id)), str(point_key))
                if before.get(key) == self._overrides.get(key):
                    continue
                old_platform = _point_platform({**point, POINT_OVERRIDES_KEY: before.get(key, {})})
                new_platform = _point_platform({**point, POINT_OVERRIDES_KEY: self._overrides.get(key, {})})
                if old_platform == new_platform:
                    continue
                unique_id = _point_unique_id(
                    self._entry.entry_id,
                    str(client_id),
                    str(point.get("type_slug") or ""),
                    int(point.get("object_instance") or 0),
                )
                _move_point_entity(registry, self._entry, unique_id, old_platform, new_platform)
        options = dict(self._entry.options or {})
        if self._overrides:
            options[CONF_POINT_OVERRIDES] = self._overrides
        else:
            options.pop(CONF_POINT_OVERRIDES, None)
        return self.async_create_entry(title="", data=options)

    async def async_step_device(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        detected_default = await _async_default_address(self.hass)
        current_instance = _as_int(self._opts.get("instance", DEFAULT_INSTANCE), DEFAULT_INSTANCE)
        current_address = str(self._opts.get("address") or detected_default)
        current_object_name = _normalized_text(
            self._opts.get(CONF_DEVICE_NAME), DEFAULT_BACNET_OBJECT_NAME
        )
        current_device_description = _normalized_text(
            self._opts.get(CONF_DEVICE_DESCRIPTION), DEFAULT_BACNET_DEVICE_DESCRIPTION
        )
        current_write_priority = _as_int(
            self._opts.get(CONF_WRITE_PRIORITY, DEFAULT_WRITE_PRIORITY), DEFAULT_WRITE_PRIORITY
        )
        if current_write_priority not in WRITE_PRIORITY_OPTIONS:
            current_write_priority = DEFAULT_WRITE_PRIORITY
        # Defaults follow what the server runs with, including hand-set
        # "foreign"/"ttl" keys of older versions.
        current_bbmd, current_ttl = foreign_device_settings(
            {**(self._entry.data or {}), **self._opts}
        )
        current_network_mode = NETWORK_MODE_FOREIGN if current_bbmd else NETWORK_MODE_LOCAL
        current_bbmd_text = current_bbmd or str(self._opts.get(CONF_BBMD_ADDRESS) or "")
        current_ttl = max(MIN_FOREIGN_TTL, current_ttl)

        default_label_id = await _async_ensure_default_label(self.hass)
        label_options = label_choices(self.hass)
        available_ids = {label_id for label_id, _ in label_options}

        current_labels = [
            item for item in _current_labels_from_store(self._opts) if item in available_ids
        ]
        if not current_labels and default_label_id and default_label_id in available_ids:
            current_labels = [default_label_id]

        placeholders = {
            "min": f"{MIN_INSTANCE}",
            "max": "4194302",
            "current": f"{current_instance}",
            "addr_hint": "e.g. 192.168.31.36/24:47808",
        }

        errors: Dict[str, str] = {}
        if user_input is not None:
            inst = _as_int(user_input.get("instance"), current_instance)
            if inst < MIN_INSTANCE or inst > MAX_INSTANCE:
                errors["instance"] = "invalid_int"

            addr = (user_input.get("address") or "").strip()
            if not addr:
                addr = current_address or detected_default
            err = _validate_bacnet_address(addr)
            if err:
                errors["address"] = err

            object_name = _normalized_text(
                user_input.get(CONF_DEVICE_NAME), current_object_name
            )
            device_description = _normalized_text(
                user_input.get(CONF_DEVICE_DESCRIPTION), current_device_description
            )

            selected_labels = _as_string_list(user_input.get(CONF_IMPORT_LABELS))
            selected_labels = [label_id for label_id in selected_labels if label_id in available_ids]
            if not selected_labels:
                errors[CONF_IMPORT_LABELS] = "invalid_label_selection"

            write_priority = _as_int(user_input.get(CONF_WRITE_PRIORITY), current_write_priority)
            if write_priority not in WRITE_PRIORITY_OPTIONS:
                errors[CONF_WRITE_PRIORITY] = "invalid_write_priority"

            network_mode = str(user_input.get(CONF_NETWORK_MODE) or NETWORK_MODE_LOCAL)
            if network_mode not in NETWORK_MODES:
                network_mode = NETWORK_MODE_LOCAL
            bbmd_text = str(user_input.get(CONF_BBMD_ADDRESS) or "").strip()
            bbmd_address = normalize_bbmd_address(bbmd_text)
            if (bbmd_text or network_mode == NETWORK_MODE_FOREIGN) and bbmd_address is None:
                errors[CONF_BBMD_ADDRESS] = "invalid_bbmd_address"
            foreign_ttl = _as_int(user_input.get(CONF_FOREIGN_TTL), current_ttl)
            if not MIN_FOREIGN_TTL <= foreign_ttl <= MAX_FOREIGN_TTL:
                errors[CONF_FOREIGN_TTL] = "invalid_foreign_ttl"

            if not errors:
                self._opts["instance"] = inst
                self._opts["address"] = addr
                self._opts[CONF_DEVICE_NAME] = object_name
                self._opts[CONF_DEVICE_DESCRIPTION] = device_description
                self._opts[CONF_WRITE_PRIORITY] = write_priority
                self._opts[CONF_NETWORK_MODE] = network_mode
                self._opts[CONF_BBMD_ADDRESS] = bbmd_address or ""
                self._opts[CONF_FOREIGN_TTL] = foreign_ttl
                self._opts[CONF_DEBUG_BACPYPES] = bool(
                    user_input.get(CONF_DEBUG_BACPYPES, False)
                )
                return await self.async_step_labels()

        schema = vol.Schema(
            {
                vol.Required("instance", default=current_instance): sel.NumberSelector(
                    sel.NumberSelectorConfig(
                        min=MIN_INSTANCE,
                        max=MAX_INSTANCE,
                        step=1,
                        mode=sel.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required("address", default=current_address): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_NETWORK_MODE, default=current_network_mode): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=NETWORK_MODES,
                        mode=sel.SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_NETWORK_MODE,
                    )
                ),
                vol.Optional(
                    CONF_BBMD_ADDRESS, description={"suggested_value": current_bbmd_text}
                ): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_FOREIGN_TTL, default=current_ttl): sel.NumberSelector(
                    sel.NumberSelectorConfig(
                        min=MIN_FOREIGN_TTL,
                        max=MAX_FOREIGN_TTL,
                        step=1,
                        mode=sel.NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(CONF_DEVICE_NAME, default=current_object_name): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_DEVICE_DESCRIPTION, default=current_device_description
                ): sel.TextSelector(
                    sel.TextSelectorConfig(multiline=False, type=sel.TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_WRITE_PRIORITY, default=str(current_write_priority)
                ): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=[
                            sel.SelectOptionDict(
                                value=str(priority),
                                label=f"{priority} (Manual Operator)" if priority == 8 else str(priority),
                            )
                            for priority in WRITE_PRIORITY_OPTIONS
                        ],
                        mode=sel.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_IMPORT_LABELS, default=current_labels): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=[
                            sel.SelectOptionDict(value=label_id, label=label_name)
                            for label_id, label_name in label_options
                        ],
                        mode=sel.SelectSelectorMode.DROPDOWN,
                        multiple=True,
                    )
                ),
                vol.Optional(
                    CONF_DEBUG_BACPYPES,
                    default=bool(self._opts.get(CONF_DEBUG_BACPYPES, False)),
                ): sel.BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="device",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_labels(self, user_input: Optional[Dict] = None) -> ConfigFlowResult:
        default_label_id = await _async_ensure_default_label(self.hass)
        label_options = label_choices(self.hass)
        available_ids = {label_id for label_id, _ in label_options}

        current_labels = [
            item for item in _current_labels_from_store(self._opts) if item in available_ids
        ]
        if not current_labels and default_label_id and default_label_id in available_ids:
            current_labels = [default_label_id]

        errors: Dict[str, str] = {}
        if user_input is not None:
            selected_labels = _as_string_list(user_input.get(CONF_IMPORT_LABELS))
            selected_labels = [label_id for label_id in selected_labels if label_id in available_ids]
            if not selected_labels:
                errors[CONF_IMPORT_LABELS] = "invalid_label_selection"
            else:
                new_labels = set(selected_labels)
                self._opts[CONF_PUBLISH_MODE] = PUBLISH_MODE_LABELS
                self._opts[CONF_IMPORT_LABELS] = selected_labels
                self._opts[CONF_IMPORT_LABEL] = selected_labels[0]
                self._opts.pop(CONF_IMPORT_AREAS, None)

                if self._previous_mode != PUBLISH_MODE_LABELS or self._previous_labels != new_labels:
                    self._opts["published"] = []
                    self._opts["counters"] = {
                        "analogValue": 0,
                        "binaryValue": 0,
                        "multiStateValue": 0,
                    }

                return self.async_create_entry(title="", data=self._opts)

        schema = vol.Schema(
            {
                vol.Required(CONF_IMPORT_LABELS, default=current_labels): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=[
                            sel.SelectOptionDict(value=label_id, label=label_name)
                            for label_id, label_name in label_options
                        ],
                        mode=sel.SelectSelectorMode.DROPDOWN,
                        multiple=True,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="labels",
            data_schema=schema,
            errors=errors,
        )
