"""Per-point settings: platform, COV off, state class and write target."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.number.const import DEFAULT_MAX_VALUE, DEFAULT_MIN_VALUE
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

import custom_components.bacnet_hub.client_point_entities as entities_module
import custom_components.bacnet_hub.client_updates as updates_module
import custom_components.bacnet_hub.services as services_module
from custom_components.bacnet_hub.client_point_entities import (
    BacnetClientPointNumber,
    BacnetClientPointSensor,
    BacnetClientPointSwitch,
)
from custom_components.bacnet_hub.client_runtime import (
    _point_platform,
    _point_platform_choices,
    _point_state_attributes,
    _point_writes_relinquish_default,
)
from custom_components.bacnet_hub.client_updates import client_updates
from custom_components.bacnet_hub.const import (
    CONF_POINT_OVERRIDES,
    DOMAIN,
    POINT_OVERRIDES_KEY,
    POINT_UNAVAILABLE_KEY,
)
from custom_components.bacnet_hub.point_overrides import (
    apply_overrides,
    clean_overrides,
    entry_overrides,
    override_key,
    point_cov_enabled,
)
from custom_components.bacnet_hub.protocol.poller import POLL_SECONDS, Stream
from custom_components.bacnet_hub.units import allowed_state_classes, sensor_state_class

ADDRESS = "192.0.2.10"


def _point(slug: str, object_type: str, instance: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "point_key": f"{slug}_{instance}",
        "type_slug": slug,
        "object_type": object_type,
        "object_instance": instance,
        "object_identifier": f"{object_type},{instance}",
        "client_address": ADDRESS,
        "has_priority_array": False,
        "present_value": 1,
        **extra,
    }


AV = _point("av", "analog-value", priority_array=[None] * 16, has_priority_array=True)
AV_PLAIN = _point("av", "analog-value", 2)
AO_NO_PA = _point("ao", "analog-output", 3)
BO = _point("bo", "binary-output", has_priority_array=True, priority_array=[None] * 16)
MV = _point("mv", "multi-state-value", has_priority_array=True)
AI = _point("ai", "analog-input")
CSV = _point("csv", "characterstring-value")


def _with(point: dict[str, Any], **settings: Any) -> dict[str, Any]:
    return {**point, POINT_OVERRIDES_KEY: settings}


# ----- stored settings


def test_only_known_settings_with_valid_values_are_kept() -> None:
    raw = {
        "platform": "sensor",
        "cov": False,
        "state_class": "total",
        "write_target": "relinquish_default",
        "unknown": 1,
    }
    assert clean_overrides(raw) == {k: v for k, v in raw.items() if k != "unknown"}
    assert clean_overrides({"platform": "light", "cov": True, "state_class": "auto",
                            "write_target": "present_value"}) == {}
    assert clean_overrides({"cov": 0, "state_class": "none"}) == {"state_class": "none"}
    assert clean_overrides("sensor") == {}


def test_entry_settings_drop_empty_and_invalid_entries() -> None:
    options = {CONF_POINT_OVERRIDES: {"5:av_1": {"platform": "sensor"}, "5:ai_1": {"cov": True}}}
    assert entry_overrides(options) == {"5:av_1": {"platform": "sensor"}}
    assert entry_overrides({CONF_POINT_OVERRIDES: ["5:av_1"]}) == {}
    assert entry_overrides(None) == {}


def test_import_puts_the_settings_into_the_points_and_drops_stale_ones() -> None:
    points = {"av_1": dict(AV), "ai_1": {**AI, POINT_OVERRIDES_KEY: {"cov": False}}}
    apply_overrides(points, 5, {override_key(5, "av_1"): {"platform": "sensor"}})
    assert points["av_1"][POINT_OVERRIDES_KEY] == {"platform": "sensor"}
    assert POINT_OVERRIDES_KEY not in points["ai_1"]
    assert override_key(5, "av_1") == "5:av_1"


# ----- platform


@pytest.mark.parametrize(
    ("point", "choices"),
    [
        (AV, ["number", "sensor"]),
        (AV_PLAIN, ["number", "sensor"]),
        (AO_NO_PA, ["sensor"]),
        (BO, ["switch", "binary_sensor"]),
        (MV, ["select", "sensor"]),
        (AI, ["sensor"]),
        (CSV, ["text"]),
    ],
)
def test_platform_choices_follow_the_point_type(point: dict[str, Any], choices: list[str]) -> None:
    assert _point_platform_choices(point) == choices


def test_a_chosen_platform_applies_only_where_the_type_allows_it() -> None:
    assert _point_platform(_with(AV, platform="sensor")) == "sensor"
    assert _point_platform(_with(BO, platform="binary_sensor")) == "binary_sensor"
    assert _point_platform(_with(AV, platform="switch")) == "number"
    assert _point_platform(_with(AO_NO_PA, platform="number")) == "sensor"
    assert _point_platform(_with(AI, platform="number")) == "sensor"


def test_a_read_only_point_has_no_priority_attributes() -> None:
    assert "priority_array" in _point_state_attributes(AV)
    assert "priority_array" not in _point_state_attributes(_with(AV, platform="sensor"))


def test_relinquish_default_is_written_for_commandable_points_only() -> None:
    assert _point_writes_relinquish_default(_with(AV, write_target="relinquish_default"))
    assert not _point_writes_relinquish_default(_with(AV_PLAIN, write_target="relinquish_default"))
    assert not _point_writes_relinquish_default(AV)


# ----- state class


def test_a_chosen_state_class_applies_while_the_device_class_allows_it() -> None:
    energy = SensorDeviceClass.ENERGY
    assert sensor_state_class(energy) is SensorStateClass.TOTAL_INCREASING
    assert sensor_state_class(energy, "total") is SensorStateClass.TOTAL
    assert sensor_state_class(energy, "none") is None
    # Not allowed with temperature: the automatic choice stays.
    temperature = SensorDeviceClass.TEMPERATURE
    assert "total" not in allowed_state_classes(temperature)
    assert sensor_state_class(temperature, "total") is SensorStateClass.MEASUREMENT
    assert sensor_state_class(None, "total_increasing") is SensorStateClass.TOTAL_INCREASING


def test_sensor_entity_uses_the_chosen_state_class() -> None:
    entity = BacnetClientPointSensor.__new__(BacnetClientPointSensor)
    entity._apply_point_state(_with(_point("ai", "analog-input", unit="kilowatt-hours",
                                           present_value=12.5), state_class="total"))
    assert entity._attr_state_class is SensorStateClass.TOTAL
    entity._apply_point_state(_with(_point("ai", "analog-input", unit="kilowatt-hours",
                                           present_value=12.5), state_class="none"))
    assert entity._attr_state_class is None


def test_number_limits_fall_back_to_the_defaults_when_the_device_drops_them() -> None:
    entity = BacnetClientPointNumber.__new__(BacnetClientPointNumber)
    entity._apply_point_state({**AV, "min_pres_value": 5.0, "max_pres_value": 30.0})
    assert (entity._attr_native_min_value, entity._attr_native_max_value) == (5.0, 30.0)
    entity._apply_point_state({**AV, "min_pres_value": None, "max_pres_value": None})
    assert (entity._attr_native_min_value, entity._attr_native_max_value) == (
        DEFAULT_MIN_VALUE,
        DEFAULT_MAX_VALUE,
    )


def test_number_with_infinite_limits_takes_any_value() -> None:
    entity = BacnetClientPointNumber.__new__(BacnetClientPointNumber)
    entity._apply_point_state({**AV, "min_pres_value": -math.inf, "max_pres_value": math.inf})
    assert (entity.min_value, entity.max_value) == (-math.inf, math.inf)


# ----- write target and COV off


class FakeApp:
    def __init__(self) -> None:
        self._hub_cov_contexts: dict[Any, Any] = {}
        self.writes: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def write_property(self, *args: Any, **kwargs: Any) -> None:
        self.writes.append((args, kwargs))


def _hass(app: FakeApp, point: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            DOMAIN: {
                "client_point_cache": {"entry1": {"client_5": {point["point_key"]: dict(point)}}},
                "servers": {"entry1": SimpleNamespace(app=app, instance=8123)},
            }
        }
    )


@pytest.fixture
def runtime(monkeypatch) -> SimpleNamespace:
    recorded = SimpleNamespace(subscribes=0, tasks=0)

    async def _open_context(app: Any, **kwargs: Any) -> tuple[Any, None]:
        recorded.subscribes += 1
        return SimpleNamespace(issue_confirmed_notifications=True), None

    async def _open_property(context: Any, property_name: str) -> None:
        return None

    def _task(hass: Any, coro: Any, **kwargs: Any) -> None:
        recorded.tasks += 1
        coro.close()

    monkeypatch.setattr(entities_module, "_open_cov_subscription_context", _open_context)
    monkeypatch.setattr(entities_module, "_open_cov_property_subscription", _open_property)
    monkeypatch.setattr(entities_module, "create_logged_task", _task)
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    monkeypatch.setattr(entities_module, "async_dispatcher_connect", lambda *a, **k: lambda: None)
    monkeypatch.setattr(entities_module, "async_call_later", lambda *a, **k: lambda: None)
    monkeypatch.setattr(entities_module, "_entry_write_priority", lambda hass, entry_id: 10)
    monkeypatch.setattr(updates_module, "async_call_later", lambda *a, **k: lambda: None)
    monkeypatch.setattr(updates_module, "async_dispatcher_send", lambda *a, **k: None)
    return recorded


async def test_relinquish_default_target_writes_without_priority(runtime) -> None:
    app = FakeApp()
    point = _with(AV, write_target="relinquish_default")
    entity = BacnetClientPointNumber(_hass(app, point), "entry1", "client_5", 5, "av_1")

    await entity.async_set_native_value(19.5)

    [(args, kwargs)] = app.writes
    assert args[:4] == (ADDRESS, "analog-value,1", "relinquishDefault", 19.5)
    assert kwargs.get("priority") is None
    assert runtime.tasks == 1  # read-back


async def test_set_present_value_service_keeps_writing_present_value(runtime) -> None:
    app = FakeApp()
    point = _with(BO, write_target="relinquish_default")
    entity = BacnetClientPointSwitch(_hass(app, point), "entry1", "client_5", 5, "bo_1")

    await entity.async_set_present_value("on")

    [(args, kwargs)] = app.writes
    assert args[2] == "presentValue"
    assert kwargs.get("priority") == 10


async def test_switch_without_setting_writes_present_value_at_the_priority(runtime) -> None:
    app = FakeApp()
    entity = BacnetClientPointSwitch(_hass(app, BO), "entry1", "client_5", 5, "bo_1")

    await entity.async_turn_on()

    [(args, kwargs)] = app.writes
    assert args[2:4] == ("presentValue", 1)
    assert kwargs.get("priority") == 10


async def _added(entity: Any) -> Any:
    entity.async_write_ha_state = lambda: None
    await entity.async_added_to_hass()
    return entity._updates


async def test_cov_off_polls_the_point_and_never_subscribes(runtime) -> None:
    point = _with(BO, cov=False)
    assert not point_cov_enabled(point)
    entity = BacnetClientPointSwitch(_hass(FakeApp(), point), "entry1", "client_5", 5, "bo_1")
    updates = await _added(entity)

    await entity._async_register_cov()

    assert runtime.subscribes == 0
    assert entity.update_mode == "poll"
    assert updates.in_poll_mode("bo_1")
    assert updates.poll_interval("bo_1", Stream.VALUE) == POLL_SECONDS
    assert updates.poll_interval("bo_1", Stream.PRIORITY) == POLL_SECONDS
    assert updates.snapshot()["cov_off"] == 1
    # A rescan or I-Am does not subscribe it either.
    entity._handle_cov_reregister()
    assert runtime.subscribes == 0


async def test_a_point_with_cov_off_is_available_while_it_answers_polls(runtime) -> None:
    entity = BacnetClientPointSwitch(
        _hass(FakeApp(), _with(BO, cov=False)), "entry1", "client_5", 5, "bo_1"
    )
    updates = await _added(entity)
    cache = entity.hass.data[DOMAIN]["client_point_cache"]["entry1"]["client_5"]

    updates._apply({"bo_1": {"presentValue": None}})
    assert cache["bo_1"][POINT_UNAVAILABLE_KEY] is True
    updates._apply({"bo_1": {"presentValue": 1}})
    assert cache["bo_1"][POINT_UNAVAILABLE_KEY] is False


async def test_the_probe_leaves_points_with_cov_off_alone(runtime) -> None:
    entity = BacnetClientPointSwitch(
        _hass(FakeApp(), _with(BO, cov=False)), "entry1", "client_5", 5, "bo_1"
    )
    updates = await _added(entity)

    await updates._probe()

    assert runtime.subscribes == 0
    assert updates.in_poll_mode("bo_1")


async def test_cov_on_subscribes_as_before(runtime) -> None:
    entity = BacnetClientPointSwitch(_hass(FakeApp(), BO), "entry1", "client_5", 5, "bo_1")
    updates = await _added(entity)

    await entity._async_register_cov()

    assert runtime.subscribes == 1
    assert not updates.in_poll_mode("bo_1")
    assert updates.snapshot()["cov_off"] == 0


def test_unregister_forgets_cov_off() -> None:
    hass = SimpleNamespace(data={})
    updates = client_updates(hass, "entry1", "client_5", 5)
    updates.register("bo_1", "binary-output", lambda: None)
    updates.register("bo_2", "binary-output", lambda: None)
    updates.switch_cov_off("bo_1")
    updates.switch_cov_off("unknown")
    updates.unregister("bo_1")
    assert not updates.in_poll_mode("bo_1")
    assert updates.snapshot()["cov_off"] == 0


# ----- remove_missing_points


def test_remove_missing_points_keeps_the_chosen_platform(monkeypatch) -> None:
    point = _with(AV, platform="sensor")
    hass = SimpleNamespace(data={DOMAIN: {"client_point_cache": {"entry1": {"client_5": {"av_1": point}}}}})
    removed: list[str] = []
    registry = SimpleNamespace(async_remove=removed.append)
    monkeypatch.setattr(services_module.er, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        services_module.er,
        "async_entries_for_config_entry",
        lambda reg, entry_id: [
            SimpleNamespace(entity_id="sensor.bacnet_doi_5_av_1", unique_id="entry1-client_5-point-av-1", domain="sensor"),
            SimpleNamespace(entity_id="number.bacnet_doi_5_av_1", unique_id="entry1-client_5-point-av-1", domain="number"),
        ],
    )

    assert services_module._remove_missing_points(hass) == ["number.bacnet_doi_5_av_1"]
