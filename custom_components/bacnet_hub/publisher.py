from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from typing import Any, Callable, Dict, List, Optional, Tuple

from bacpypes3.basetypes import BinaryPV, EngineeringUnits
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.local.binary import BinaryValueObject
from bacpypes3.local.multistate import MultiStateValueObject
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from .discovery import mapping_friendly_name, mapping_source_key
from .helpers.tasks import cancel_tasks, create_logged_task

if TYPE_CHECKING:
    from homeassistant.core import State

SUPPORTED_TYPES = {"binaryValue", "analogValue", "multiStateValue"}

HA_UOM_TO_BACNET_ENUM_NAME: Dict[str, str] = {
    "\u00b0c": "degreesCelsius",
    "\u00b0f": "degreesFahrenheit",
    "k": "kelvin",
    "%": "percent",
    "w": "watts",
    "kw": "kilowatts",
    "v": "volts",
    "mv": "millivolts",
    "kv": "kilovolts",
    "a": "amperes",
    "ma": "milliamperes",
    "ka": "kiloamperes",
    "hz": "hertz",
    "khz": "kilohertz",
    "mhz": "megahertz",
    "pa": "pascals",
    "kpa": "kilopascals",
    "mbar": "millibars",
    "bar": "bars",
    "ppm": "partsPerMillion",
    "lx": "luxes",
    "m3/h": "cubicMetersPerHour",
    "m3/s": "cubicMetersPerSecond",
    "l/min": "litersPerMinute",
    "l/h": "litersPerHour",
    "wh": "wattHours",
    "kwh": "kilowattHours",
    "m": "meters",
    "cm": "centimeters",
    "mm": "millimeters",
    "m/s": "metersPerSecond",
    "km/h": "kilometersPerHour",
}

_LOGGER = logging.getLogger(__name__)


def entity_domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0] if "." in entity_id else ""


def object_name(entity_id: str, source_attr: Any) -> str:
    src = str(source_attr or "").strip()
    return entity_id if not src else f"{entity_id}.{src}"


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0

    text = str(value).strip().lower()
    if not text:
        return False

    if "inactive" in text:
        return False
    if "active" in text:
        return True

    if text in ("0", "false", "off", "closed"):
        return False
    return text in ("1", "true", "on", "open", "heat", "cool", "heating", "cooling")


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def source_value(state_obj: State, mapping: Dict[str, Any]) -> Any:
    read_attr = str(mapping.get("read_attr") or "").strip()
    source_attr = str(mapping.get("source_attr") or "").strip()
    attr_name = read_attr or source_attr
    if attr_name and attr_name != "__state__":
        attrs = getattr(state_obj, "attributes", {}) or {}
        value = attrs.get(attr_name)
        if value is None and attr_name == "hvac_mode":
            return getattr(state_obj, "state", None)
        return value
    return getattr(state_obj, "state", None)


async def apply_from_ha(obj: Any, value: Any, mapping: Optional[Dict[str, Any]] = None) -> None:
    """Write source state/attribute to BACnet object presentValue."""
    oid = getattr(obj, "objectIdentifier", None)
    if not isinstance(oid, tuple) or len(oid) != 2:
        return

    object_type = str((mapping or {}).get("object_type") or "")

    if isinstance(obj, AnalogValueObject):
        if value is None:
            return
        desired: Any = as_float(value)
    elif isinstance(obj, MultiStateValueObject) or object_type == "multiStateValue":
        if value is None:
            return
        states = [str(s).strip().lower() for s in ((mapping or {}).get("mv_states") or []) if str(s).strip()]
        if len(states) < 2:
            states = ["off", "on"]
        mode = str(value).strip().lower()
        desired = (states.index(mode) + 1) if mode in states else 1
    else:
        if (mapping or {}).get("write_action") == "climate_hvac_mode":
            on_mode = str((mapping or {}).get("hvac_on_mode") or "heat").strip().lower()
            on = str(value or "").strip().lower() == on_mode
        else:
            on = truthy(value)
        desired = BinaryPV("active" if on else "inactive")

    _LOGGER.debug("HA->BACnet: %r source=%r -> desired=%r (%s)", oid, value, desired, type(desired).__name__)

    current = None
    try:
        current = getattr(obj, "presentValue", None)
        if isinstance(obj, AnalogValueObject):
            if current is not None and float(current) == float(desired):
                return
        elif isinstance(obj, MultiStateValueObject) or object_type == "multiStateValue":
            if current is not None and int(current) == int(desired):
                return
        else:
            if current == desired or str(current) == str(desired):
                return
    except Exception:
        pass

    object.__setattr__(obj, "_ha_guard", True)
    try:
        if isinstance(obj, MultiStateValueObject) or object_type == "multiStateValue":
            obj.presentValue = int(desired)
        else:
            obj.presentValue = desired
        _LOGGER.debug("HA->BACnet(direct): %r PV=%r -> %r", oid, current, desired)
    except Exception as err:
        _LOGGER.error("HA->BACnet assignment failed %r: %s", oid, err, exc_info=True)
        raise
    finally:
        object.__setattr__(obj, "_ha_guard", False)


def is_mapping_auto_writable(hass: HomeAssistant, mapping: Dict[str, Any]) -> bool:
    """Slim write guard: only mapping intent + required HA service availability."""
    action = str(mapping.get("write_action") or "").strip()
    if action == "climate_hvac_mode":
        return hass.services.has_service("climate", "set_hvac_mode")
    if action == "climate_temperature":
        return hass.services.has_service("climate", "set_temperature")

    ent = str(mapping.get("entity_id") or "")
    domain = entity_domain(ent)

    if domain in ("light", "switch", "fan", "group"):
        return hass.services.has_service(domain, "turn_on") and hass.services.has_service(domain, "turn_off")

    if domain == "cover":
        return hass.services.has_service("cover", "open_cover") and hass.services.has_service("cover", "close_cover")

    if domain in ("number", "input_number"):
        return hass.services.has_service(domain, "set_value")

    return False


async def forward_to_ha_from_bacnet(hass: HomeAssistant, mapping: Dict[str, Any], value: Any) -> None:
    ent = str(mapping.get("entity_id") or "")
    if not ent:
        return

    if not is_mapping_auto_writable(hass, mapping):
        _LOGGER.debug("BACnet->HA write skipped for %s: auto-writable check failed", ent)
        return

    action = str(mapping.get("write_action") or "").strip()
    if action == "climate_hvac_mode":
        object_type = str(mapping.get("object_type") or "")
        if object_type == "multiStateValue":
            states = [str(s).strip().lower() for s in (mapping.get("mv_states") or []) if str(s).strip()]
            idx = as_int(value, 0)
            if idx < 1 or idx > len(states):
                _LOGGER.warning("BACnet->HA climate hvac mode index out of range for %s: %r", ent, value)
                return
            hvac_mode = states[idx - 1]
        else:
            hvac_mode = str(mapping.get("hvac_on_mode") or "heat") if truthy(value) else str(mapping.get("hvac_off_mode") or "off")

        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": ent, "hvac_mode": hvac_mode},
            blocking=False,
        )
        _LOGGER.info("BACnet->HA climate.set_hvac_mode %s", {"entity_id": ent, "hvac_mode": hvac_mode})
        return

    if action == "climate_temperature":
        temperature = as_float(value)
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": ent, "temperature": temperature},
            blocking=False,
        )
        _LOGGER.info(
            "BACnet->HA climate.set_temperature %s",
            {"entity_id": ent, "temperature": temperature},
        )
        return

    domain = entity_domain(ent)

    if domain in ("light", "switch", "fan", "group"):
        on = truthy(value)
        await hass.services.async_call(
            domain,
            f"turn_{'on' if on else 'off'}",
            {"entity_id": ent},
            blocking=False,
        )
        _LOGGER.info("BACnet->HA %s.turn_%s %s", domain, "on" if on else "off", {"entity_id": ent})
        return

    if domain == "cover":
        service = "open_cover" if truthy(value) else "close_cover"
        await hass.services.async_call("cover", service, {"entity_id": ent}, blocking=False)
        _LOGGER.info("BACnet->HA cover.%s %s", service, {"entity_id": ent})
        return

    if domain in ("number", "input_number"):
        val = as_float(value)
        await hass.services.async_call(
            domain,
            "set_value",
            {"entity_id": ent, "value": val},
            blocking=False,
        )
        _LOGGER.info("BACnet->HA %s.set_value %s", domain, {"entity_id": ent, "value": val})
        return

    _LOGGER.debug("BACnet->HA write ignored for unsupported domain %s (%s)", domain, ent)


def _norm_uom_key(value: str) -> str:
    key = value.strip().lower()
    return key.replace(" c", "\u00b0c").replace("\u00b0 c", "\u00b0c").replace(" f", "\u00b0f").replace("\u00b0 f", "\u00b0f")


def _resolve_units(value: Optional[str]) -> Optional[Any]:
    if not value:
        return None

    try:
        return getattr(EngineeringUnits, value)
    except Exception:
        pass

    enum_name = HA_UOM_TO_BACNET_ENUM_NAME.get(_norm_uom_key(value))
    if not enum_name:
        return None

    try:
        return getattr(EngineeringUnits, enum_name)
    except Exception:
        return None


def _determine_cov_increment(unit: Optional[str]) -> float:
    if not unit:
        return 0.5

    unit_lower = _norm_uom_key(unit)
    if unit_lower in ("\u00b0c", "\u00b0f", "k"):
        return 0.2
    if unit_lower == "%":
        return 2.0
    if unit_lower in ("w", "kw"):
        return 5.0 if unit_lower == "w" else 0.1
    if unit_lower in ("v", "mv", "kv"):
        return 0.5 if unit_lower == "v" else (5.0 if unit_lower == "mv" else 0.01)
    if unit_lower in ("a", "ma", "ka"):
        return 0.1 if unit_lower == "a" else (1.0 if unit_lower == "ma" else 0.01)
    if unit_lower in ("pa", "kpa", "mbar", "bar"):
        return 10.0 if unit_lower == "pa" else 0.1
    if unit_lower == "lx":
        return 10.0
    if unit_lower == "ppm":
        return 50.0
    if unit_lower in ("wh", "kwh"):
        return 100.0 if unit_lower == "wh" else 0.1

    return 0.5


def create_object(
    hass: HomeAssistant,
    mapping: Dict[str, Any],
    *,
    entity_id: str,
    source_attr: Any,
    friendly: str,
) -> Any:
    obj_type = str(mapping.get("object_type") or "")
    inst = int(mapping.get("instance", 0))
    obj_name = object_name(entity_id, source_attr)

    if obj_type == "binaryValue":
        obj = BinaryValueObject(
            objectIdentifier=("binaryValue", inst),
            objectName=obj_name,
            presentValue=False,
            description=friendly,
        )
        return obj

    if obj_type == "multiStateValue":
        states = [str(s).strip() for s in (mapping.get("mv_states") or []) if str(s).strip()]
        if len(states) < 2:
            states = ["off", "on"]
        obj = MultiStateValueObject(
            objectIdentifier=("multiStateValue", inst),
            objectName=obj_name,
            presentValue=1,
            numberOfStates=len(states),
            stateText=states,
            description=friendly,
        )
        return obj

    obj = AnalogValueObject(
        objectIdentifier=("analogValue", inst),
        objectName=obj_name,
        presentValue=0.0,
        description=friendly,
    )

    unit = mapping.get("units")
    if not unit:
        st = hass.states.get(entity_id)
        if st:
            unit = st.attributes.get("unit_of_measurement")

    eu = _resolve_units(unit) if unit else None
    if eu is not None:
        try:
            obj.units = eu  # type: ignore[attr-defined]
        except Exception:
            _LOGGER.debug("Failed to set units for %s (%r)", entity_id, eu, exc_info=True)

    try:
        cov_increment = mapping.get("cov_increment")
        if cov_increment is not None:
            obj.covIncrement = float(cov_increment)  # type: ignore[attr-defined]
        else:
            obj.covIncrement = _determine_cov_increment(unit)  # type: ignore[attr-defined]
    except Exception:
        _LOGGER.debug("Failed to set covIncrement for %s", entity_id, exc_info=True)

    return obj


class BacnetPublisher:
    """
    Lightweight Publisher:
      - HA -> BACnet: initial + on-change via direct assignment (COV-friendly)
      - BACnet -> HA: Forwarding is called by server write handlers.
    """

    def __init__(self, hass: HomeAssistant, app: Any, mappings: List[Dict[str, Any]]):
        self.hass = hass
        self.app = app
        self._cfg = [
            m for m in (mappings or [])
            if isinstance(m, dict) and m.get("object_type") in SUPPORTED_TYPES
        ]

        self.by_source: Dict[str, Any] = {}
        self.map_by_source: Dict[str, Dict[str, Any]] = {}
        self.sources_by_entity: Dict[str, List[str]] = {}

        self.by_oid: Dict[Tuple[str, int], Any] = {}
        self.map_by_oid: Dict[Tuple[str, int], Dict[str, Any]] = {}

        self._ha_unsub: Optional[Callable[[], None]] = None
        self._bg_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        for m in self._cfg:
            ent = str(m.get("entity_id") or "")
            if not ent:
                continue

            source_attr = m.get("source_attr")
            source_key = mapping_source_key(ent, source_attr)
            if source_key in self.by_source:
                _LOGGER.debug("Skipping duplicate source mapping for %s", source_key)
                continue

            friendly = str(m.get("friendly_name") or mapping_friendly_name(self.hass, m) or ent)
            obj = create_object(
                self.hass,
                m,
                entity_id=ent,
                source_attr=source_attr,
                friendly=friendly,
            )

            self.app.add_object(obj)
            oid = getattr(obj, "objectIdentifier", None)
            if not isinstance(oid, tuple) or len(oid) != 2:
                _LOGGER.warning("Unexpected objectIdentifier for %s: %r", source_key, oid)
                continue

            self.by_source[source_key] = obj
            self.map_by_source[source_key] = m
            self.sources_by_entity.setdefault(ent, []).append(source_key)
            self.by_oid[oid] = obj
            self.map_by_oid[oid] = m

            _LOGGER.info(
                "Published %s:%s <= %s (name=%r, desc=%r, units=%s)",
                oid[0],
                oid[1],
                source_key,
                getattr(obj, "objectName", None),
                getattr(obj, "description", None),
                getattr(obj, "units", None) if hasattr(obj, "units") else None,
            )

        await self._initial_sync()

        self._ha_unsub = async_track_state_change_event(
            self.hass,
            list(self.sources_by_entity.keys()),
            self._on_state_changed,
        )

        _LOGGER.info("BacnetPublisher running (%d mappings).", len(self.by_source))

    async def stop(self) -> None:
        if self._ha_unsub:
            try:
                self._ha_unsub()
            except Exception:
                pass
            self._ha_unsub = None

        cancel_tasks(self._bg_tasks)

        self.by_source.clear()
        self.map_by_source.clear()
        self.sources_by_entity.clear()
        self.by_oid.clear()
        self.map_by_oid.clear()
        _LOGGER.info("BacnetPublisher stopped")

    async def update_descriptions(self) -> None:
        """Update BACnet object descriptions from current entity names."""
        for source_key, obj in self.by_source.items():
            mapping = self.map_by_source.get(source_key)
            if not mapping:
                continue
            # without a state the name would fall back to the entity ID
            if self.hass.states.get(str(mapping.get("entity_id") or "")) is None:
                continue

            new_friendly = mapping_friendly_name(self.hass, mapping)
            current_desc = getattr(obj, "description", None)
            if new_friendly == current_desc:
                continue

            try:
                obj.description = new_friendly
                _LOGGER.debug("Description updated for %s: %r -> %r", source_key, current_desc, new_friendly)
            except Exception as err:
                _LOGGER.debug("Could not update description for %s: %s", source_key, err)

    async def _initial_sync(self) -> None:
        for source_key, obj in self.by_source.items():
            mapping = self.map_by_source.get(source_key)
            if not mapping:
                continue

            ent = str(mapping.get("entity_id") or "")
            st = self.hass.states.get(ent)
            if not st:
                continue

            value = source_value(st, mapping)
            await apply_from_ha(obj, value, mapping)

    @callback
    def _on_state_changed(self, event) -> None:
        data = event.data or {}
        ent = data.get("entity_id")
        ns = data.get("new_state")
        if not ent or not ns:
            return

        for source_key in self.sources_by_entity.get(ent, []):
            obj = self.by_source.get(source_key)
            mapping = self.map_by_source.get(source_key)
            if not obj or not mapping:
                continue

            value = source_value(ns, mapping)
            create_logged_task(
                self.hass,
                apply_from_ha(obj, value, mapping),
                logger=_LOGGER,
                message=f"HA->BACnet apply for {source_key}",
                task_set=self._bg_tasks,
            )

    def is_mapping_writable(self, mapping: Dict[str, Any]) -> bool:
        """Public guard used by BACnet write handler before local PV updates."""
        return is_mapping_auto_writable(self.hass, mapping)

    async def forward_to_ha_from_bacnet(self, mapping: Dict[str, Any], value: Any) -> None:
        await forward_to_ha_from_bacnet(self.hass, mapping, value)
