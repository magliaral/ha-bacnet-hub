"""Options flow: the menu and the "Customize points" steps."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr

from custom_components.bacnet_hub.config_flow import BacnetHubOptionsFlow
from custom_components.bacnet_hub.const import CONF_POINT_OVERRIDES, DOMAIN, POINT_MISSING_KEY

ENTRY_ID = "entry1"
ADDRESS = "192.0.2.10"


def _point(slug: str, object_type: str, instance: int, **extra: Any) -> dict[str, Any]:
    return {
        "point_key": f"{slug}_{instance}",
        "type_slug": slug,
        "object_type": object_type,
        "object_instance": instance,
        "client_instance": 5,
        "client_address": ADDRESS,
        "object_name": f"{slug} object {instance}",
        "has_priority_array": False,
        **extra,
    }


POINTS = {
    "av_1": _point("av", "analog-value", 1, has_priority_array=True, unit="degrees-celsius",
                   description="Setpoint"),
    "av_2": _point("av", "analog-value", 2, unit="kilowatt-hours"),
    "ai_1": _point("ai", "analog-input", 1, unit="degrees-celsius"),
    "bo_1": _point("bo", "binary-output", 1, has_priority_array=True),
    "csv_1": _point("csv", "characterstring-value", 1),
    "ai_9": _point("ai", "analog-input", 9, **{POINT_MISSING_KEY: True}),
}


class FakeConfigEntries:
    """What the registries ask of the config entries."""

    def __init__(self) -> None:
        self.entries: dict[str, Any] = {}

    def async_get_entry(self, entry_id: str) -> Any:
        return self.entries.get(entry_id)

    async def async_wait_initialized(self) -> None:
        return None


@pytest.fixture
async def hass(tmp_path) -> HomeAssistant:
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = FakeConfigEntries()
    # Newer cores create the device registry in a separate step first.
    if hasattr(dr, "async_setup"):
        dr.async_setup(hass)
    await ar.async_load(hass)
    await lr.async_load(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    hass.data[DOMAIN] = {
        "client_point_cache": {ENTRY_ID: {"client_5": {key: dict(p) for key, p in POINTS.items()}}},
        "client_diag_cache": {ENTRY_ID: {"client_5": {"name": "OPTA"}}},
    }
    yield hass
    await hass.async_stop(force=True)


def _entry(options: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=ENTRY_ID,
        domain=DOMAIN,
        pref_disable_new_entities=False,
        disabled_by=None,
        data={},
        options=options if options is not None else {"instance": 8123, "published": []},
    )


def _flow(hass: HomeAssistant, entry: SimpleNamespace) -> BacnetHubOptionsFlow:
    flow = BacnetHubOptionsFlow(entry)
    flow.hass = hass
    return flow


def _fields(result: dict[str, Any]) -> dict[str, Any]:
    return {str(key): key.default() for key in result["data_schema"].schema}


def _options(result: dict[str, Any], field: str) -> list[str]:
    for key, selector in result["data_schema"].schema.items():
        if str(key) == field:
            return [
                option if isinstance(option, str) else option["value"]
                for option in selector.config["options"]
            ]
    raise KeyError(field)


async def _point_form(flow: BacnetHubOptionsFlow, point_key: str) -> dict[str, Any]:
    result = await flow.async_step_points()
    assert result["step_id"] == "point_select"
    return await flow.async_step_point_select({"point": point_key})


async def test_options_start_with_a_menu(hass) -> None:
    result = await _flow(hass, _entry()).async_step_init()
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["device", "points"]


async def test_without_imported_points_there_is_nothing_to_customize(hass) -> None:
    hass.data[DOMAIN]["client_point_cache"] = {}
    result = await _flow(hass, _entry()).async_step_points()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_points"


async def test_several_devices_are_offered_for_choice(hass) -> None:
    hass.data[DOMAIN]["client_point_cache"][ENTRY_ID]["client_7"] = {
        "ai_1": {**POINTS["ai_1"], "client_instance": 7}
    }
    flow = _flow(hass, _entry())
    result = await flow.async_step_points()
    assert result["step_id"] == "points"
    assert _options(result, "device") == ["client_7", "client_5"]  # by label
    result = await flow.async_step_points({"device": "client_7"})
    assert result["step_id"] == "point_select"
    assert _options(result, "point") == ["ai_1"]
    # The chosen device is gone (reload): the choice starts at the first one.
    del hass.data[DOMAIN]["client_point_cache"][ENTRY_ID]["client_7"]
    hass.data[DOMAIN]["client_point_cache"][ENTRY_ID]["client_9"] = {
        "ai_1": {**POINTS["ai_1"], "client_instance": 9}
    }
    result = await flow.async_step_points()
    assert _fields(result)["device"] == _options(result, "device")[0]


async def test_point_list_leaves_out_missing_points_and_marks_customized_ones(hass) -> None:
    entry = _entry({CONF_POINT_OVERRIDES: {"5:bo_1": {"cov": False}}})
    result = await _flow(hass, entry).async_step_points()
    assert _options(result, "point") == ["ai_1", "av_1", "av_2", "bo_1", "csv_1"]
    labels = {
        option["value"]: option["label"]
        for option in result["data_schema"].schema["point"].config["options"]
    }
    assert labels["av_1"] == "Setpoint (AV 1)"
    assert labels["bo_1"] == "✎ bo object 1 (BO 1)"


@pytest.mark.parametrize(
    ("point_key", "fields"),
    [
        ("av_1", {"platform": "number", "cov": True, "state_class": "auto", "write_target": "present_value"}),
        ("av_2", {"platform": "number", "cov": True, "state_class": "auto"}),
        ("ai_1", {"cov": True, "state_class": "auto"}),
        ("bo_1", {"platform": "switch", "cov": True, "write_target": "present_value"}),
        ("csv_1", {"cov": True}),
    ],
)
async def test_the_form_offers_what_the_point_type_allows(hass, point_key: str, fields: dict) -> None:
    result = await _point_form(_flow(hass, _entry()), point_key)
    assert result["step_id"] == "point"
    assert _fields(result) == fields


async def test_state_classes_follow_the_unit(hass) -> None:
    temperature = await _point_form(_flow(hass, _entry()), "ai_1")
    assert _options(temperature, "state_class") == ["auto", "none", "measurement"]
    energy = await _point_form(_flow(hass, _entry()), "av_2")
    assert _options(energy, "state_class") == ["auto", "none", "total", "total_increasing"]


async def test_form_shows_the_stored_settings(hass) -> None:
    entry = _entry({CONF_POINT_OVERRIDES: {"5:av_1": {"platform": "sensor", "cov": False,
                                                      "write_target": "relinquish_default"}}})
    result = await _point_form(_flow(hass, entry), "av_1")
    assert _fields(result) == {
        "platform": "sensor", "cov": False, "state_class": "auto", "write_target": "relinquish_default",
    }


async def test_only_deviations_are_saved_and_other_settings_stay(hass) -> None:
    entry = _entry({
        "instance": 8123,
        CONF_POINT_OVERRIDES: {"5:bo_1": {"cov": False}, "9:ai_1": {"state_class": "none"}},
    })
    flow = _flow(hass, entry)
    await _point_form(flow, "av_2")
    result = await flow.async_step_point({"platform": "sensor", "cov": True, "state_class": "total"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["point_select", "points_save"]
    await flow.async_step_point_select({"point": "bo_1"})
    await flow.async_step_point({"platform": "switch", "cov": True, "write_target": "present_value"})

    result = await flow.async_step_points_save()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "instance": 8123,
        CONF_POINT_OVERRIDES: {
            "5:av_2": {"platform": "sensor", "state_class": "total"},
            "9:ai_1": {"state_class": "none"},
        },
    }


async def test_state_class_is_kept_only_for_sensors(hass) -> None:
    flow = _flow(hass, _entry())
    await _point_form(flow, "av_2")
    await flow.async_step_point({"platform": "number", "cov": True, "state_class": "total"})
    result = await flow.async_step_points_save()
    assert CONF_POINT_OVERRIDES not in result["data"]


async def test_resetting_every_point_removes_the_settings_key(hass) -> None:
    entry = _entry({"instance": 8123, CONF_POINT_OVERRIDES: {"5:ai_1": {"cov": False}}})
    flow = _flow(hass, entry)
    await _point_form(flow, "ai_1")
    await flow.async_step_point({"cov": True, "state_class": "auto"})
    result = await flow.async_step_points_save()
    assert result["data"] == {"instance": 8123}


async def test_values_outside_the_choices_are_ignored(hass) -> None:
    flow = _flow(hass, _entry())
    await _point_form(flow, "ai_1")
    await flow.async_step_point({"platform": "number", "state_class": "total", "write_target": "relinquish_default"})
    result = await flow.async_step_points_save()
    assert CONF_POINT_OVERRIDES not in result["data"]


async def test_platform_change_moves_name_area_labels_and_aliases(hass) -> None:
    registry = er.async_get(hass)
    area = ar.async_get(hass).async_create("Office")
    label = lr.async_get(hass).async_create("Heating")
    old = registry.async_get_or_create(
        "number", DOMAIN, f"{ENTRY_ID}-client_5-point-av-1", suggested_object_id="office_setpoint"
    )
    registry.async_update_entity(
        old.entity_id, name="Office", icon="mdi:thermostat", area_id=area.id,
        labels={label.label_id}, hidden_by=er.RegistryEntryHider.USER,
        aliases=type(old.aliases)(["Office temperature setpoint"]),
    )
    aliases = registry.async_get(old.entity_id).aliases
    other = registry.async_get_or_create("switch", DOMAIN, f"{ENTRY_ID}-client_5-point-bo-1")
    entry = _entry()
    hass.config_entries.entries[ENTRY_ID] = entry

    flow = _flow(hass, entry)
    await _point_form(flow, "av_1")
    await flow.async_step_point({"platform": "sensor", "cov": True, "state_class": "auto",
                                 "write_target": "present_value"})
    result = await flow.async_step_points_save()

    assert registry.async_get("number.office_setpoint") is None
    moved = registry.async_get("sensor.office_setpoint")
    assert moved is not None
    assert moved.unique_id == f"{ENTRY_ID}-client_5-point-av-1"
    assert (moved.name, moved.icon, moved.area_id, moved.labels) == (
        "Office", "mdi:thermostat", area.id, {label.label_id}
    )
    assert (moved.hidden_by, moved.disabled_by) == (er.RegistryEntryHider.USER, None)
    assert moved.aliases == aliases
    assert registry.async_get(other.entity_id) is not None

    # Resetting the setting moves it back.
    entry.options = result["data"]
    flow = _flow(hass, entry)
    await _point_form(flow, "av_1")
    await flow.async_step_point({"platform": "number", "cov": True, "state_class": "auto",
                                 "write_target": "present_value"})
    result = await flow.async_step_points_save()
    assert CONF_POINT_OVERRIDES not in result["data"]
    assert registry.async_get("sensor.office_setpoint") is None
    back = registry.async_get("number.office_setpoint")
    assert (back.name, back.area_id, back.labels) == ("Office", area.id, {label.label_id})


async def test_settings_without_platform_change_leave_the_registry_alone(hass) -> None:
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("number", DOMAIN, f"{ENTRY_ID}-client_5-point-av-1")
    flow = _flow(hass, _entry())
    await _point_form(flow, "av_1")
    await flow.async_step_point({"platform": "number", "cov": False, "state_class": "auto",
                                 "write_target": "relinquish_default"})
    await flow.async_step_points_save()
    assert registry.async_get(entity.entity_id) is not None
