"""Metadata reconciliation: merge rules, schedule, runs and the button."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.primitivedata import ObjectIdentifier
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

import custom_components.bacnet_hub.metadata as metadata_module
from custom_components.bacnet_hub.button import BacnetMetadataRefreshButton
from custom_components.bacnet_hub.client_runtime import _client_point_signal, _point_payload
from custom_components.bacnet_hub.const import DOMAIN, POINT_MISSING_KEY, POINT_OVERRIDES_KEY
from custom_components.bacnet_hub.metadata import (
    FIRST_RUN_SECONDS,
    KEY_METADATA_SYNC,
    METADATA_PROPERTIES,
    METADATA_SECONDS,
    MetadataNotRead,
    MetadataSync,
    commandable_answer,
    metadata_updates,
    name_missing,
)
from custom_components.bacnet_hub.protocol.reads import PropertyError, ReadResult
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError

ADDRESS = "192.0.2.10"


def _av(**extra: Any) -> dict[str, Any]:
    return {
        "point_key": "av_1",
        "type_slug": "av",
        "object_type": "analog-value",
        "object_instance": 1,
        "object_identifier": "analog-value,1",
        "client_address": ADDRESS,
        "object_name": "setpoint",
        "description": "Room setpoint",
        "unit": "degrees-celsius",
        "min_pres_value": 5.0,
        "max_pres_value": 30.0,
        "resolution": 0.5,
        "has_priority_array": True,
        "priority_array": [None] * 16,
        "relinquish_default": 20.0,
        "writable_from_ha": True,
        **extra,
    }


# ----- merge rules


def test_changed_metadata_is_taken_over() -> None:
    values = {
        "objectName": "setpoint-2",
        "description": "Office setpoint",
        "units": "degrees-fahrenheit",
        "minPresValue": 40.0,
        "maxPresValue": 90.0,
        "resolution": 1.0,
    }
    assert metadata_updates(_av(), values, True) == {
        "object_name": "setpoint-2",
        "description": "Office setpoint",
        "unit": "degrees-fahrenheit",
        "min_pres_value": 40.0,
        "max_pres_value": 90.0,
        "resolution": 1.0,
    }


def test_unchanged_metadata_changes_nothing() -> None:
    values = {"objectName": "setpoint", "description": "Room setpoint", "minPresValue": 5.0}
    assert metadata_updates(_av(), values, True) == {}


def test_known_values_stay_when_the_answer_is_missing_or_empty() -> None:
    values = {"objectName": "", "description": "  ", "minPresValue": "n/a"}
    assert metadata_updates(_av(), values, None) == {}


def test_nan_limits_count_as_not_reported() -> None:
    updates = metadata_updates(_av(), {"minPresValue": math.nan, "maxPresValue": math.nan}, None)
    assert updates == {"min_pres_value": None, "max_pres_value": None}
    # No change once known: NaN would differ from itself at every run.
    unset = _av(min_pres_value=None, max_pres_value=None)
    assert metadata_updates(unset, {"minPresValue": math.nan, "maxPresValue": math.nan}, None) == {}


def test_infinite_limits_mean_no_limit() -> None:
    updates = metadata_updates(_av(), {"minPresValue": -math.inf, "maxPresValue": math.inf}, None)
    assert updates == {"min_pres_value": -math.inf, "max_pres_value": math.inf}


def test_import_keeps_infinite_limits_and_drops_nan() -> None:
    payload = _point_payload(
        5, ADDRESS, "av", "analog-value", 1,
        {"presentValue": 1.0, "minPresValue": -math.inf, "maxPresValue": math.inf, "resolution": math.nan},
    )
    assert (payload["min_pres_value"], payload["max_pres_value"], payload["resolution"]) == (
        -math.inf,
        math.inf,
        None,
    )


def test_state_texts_and_binary_texts() -> None:
    mv = {"type_slug": "mv", "state_text": ["Off", "On"], "number_of_states": 2}
    assert metadata_updates(mv, {"stateText": ["Aus", "Ein", "Auto"], "numberOfStates": 3}, None) == {
        "state_text": ["Aus", "Ein", "Auto"],
        "number_of_states": 3,
    }
    assert metadata_updates(mv, {"stateText": []}, None) == {}
    bv = {"type_slug": "bv", "active_text": "on", "inactive_text": "off"}
    assert metadata_updates(bv, {"activeText": "open", "inactiveText": "off"}, None) == {
        "active_text": "open"
    }


def test_commandability_change_that_keeps_the_platform_applies() -> None:
    # An analog value is a number either way.
    updates = metadata_updates(_av(), {}, False)
    assert updates == {
        "has_priority_array": False,
        "priority_array": None,
        "relinquish_default": None,
    }
    plain = _av(has_priority_array=False, priority_array=None, writable_from_ha=True)
    updates = metadata_updates(plain, {"priorityArray": [None] * 16}, True)
    assert updates["has_priority_array"] is True
    assert updates["priority_array"] == [None] * 16


def test_commandability_change_that_moves_the_platform_waits_for_the_import() -> None:
    ao = {
        "type_slug": "ao",
        "object_type": "analog-output",
        "has_priority_array": True,
        "writable_from_ha": True,
    }
    assert metadata_updates(ao, {}, False) == {}
    # Shown read-only by choice: the platform stays sensor either way.
    chosen = {**ao, POINT_OVERRIDES_KEY: {"platform": "sensor"}}
    updates = metadata_updates(chosen, {}, False)
    assert updates["has_priority_array"] is False
    assert updates["writable_from_ha"] is False


def test_commandability_from_the_priority_array_answer() -> None:
    assert commandable_answer([None] * 16) is True
    assert commandable_answer(PropertyError("property:unknown-property")) is False
    assert commandable_answer(None) is None
    # Errors that do not say the property is missing prove nothing.
    for reason in ("property:read-access-denied", "undecodable", "no-property-type", "buffer-overflow"):
        assert commandable_answer(PropertyError(reason)) is None


def test_missing_name_is_recognised() -> None:
    payload = _point_payload(5, ADDRESS, "ai", "analog-input", 7, {"presentValue": 1.0})
    assert name_missing(payload)
    assert not name_missing(_av())


def test_metadata_properties_leave_out_the_values() -> None:
    for props in METADATA_PROPERTIES.values():
        assert not {"presentValue", "statusFlags", "relinquishDefault"} & set(props)
        assert {"objectName", "description"} <= set(props)


# ----- runs


class FakeReader:
    def __init__(self) -> None:
        self.answers: dict[tuple[str, int], dict[str, Any]] = {}
        self.silent = False
        self.reads: list[tuple[list[Any], tuple[str, ...]]] = []
        self.gate: asyncio.Event | None = None

    async def read(self, objects: list[Any], properties: tuple[str, ...]) -> ReadResult:
        self.reads.append((list(objects), tuple(properties)))
        if self.gate is not None:
            await self.gate.wait()
        if self.silent:
            raise PeerSilentError(30.0)
        result = ReadResult()
        for objid in objects:
            key = (str(objid[0]), int(objid[1]))
            for prop, value in self.answers.get(key, {}).items():
                result.set(ObjectIdentifier(objid), prop, None, value)
        return result


@pytest.fixture
async def env(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    reader = FakeReader()
    monkeypatch.setattr(metadata_module, "device_reader", lambda app, address: reader)
    timers: list[tuple[float, Any]] = []

    def _later(hass: Any, delay: float, action: Any) -> Any:
        entry = (delay, action)
        timers.append(entry)
        return lambda: entry in timers and timers.remove(entry)

    monkeypatch.setattr(metadata_module, "async_call_later", _later)
    hass.data[DOMAIN] = {
        "servers": {"entry1": SimpleNamespace(app=object())},
        "client_point_cache": {"entry1": {"client_5": {"av_1": _av()}}},
    }
    sync = MetadataSync(hass, "entry1")
    hass.data[DOMAIN][KEY_METADATA_SYNC] = {"entry1": sync}
    yield SimpleNamespace(hass=hass, reader=reader, timers=timers, sync=sync)
    sync.stop()
    await hass.async_stop(force=True)


def _cache(env: SimpleNamespace) -> dict[str, dict[str, Any]]:
    return env.hass.data[DOMAIN]["client_point_cache"]["entry1"]["client_5"]


def test_first_run_comes_early_when_a_name_is_missing(env) -> None:
    env.sync.device_imported("client_5")
    assert [delay for delay, _ in env.timers] == [METADATA_SECONDS]

    _cache(env)["ai_7"] = _point_payload(5, ADDRESS, "ai", "analog-input", 7, {"presentValue": 1.0})
    env.sync.device_imported("client_5")
    assert [delay for delay, _ in env.timers] == [FIRST_RUN_SECONDS]
    # A later import does not push an earlier run back.
    del _cache(env)["ai_7"]
    env.sync.device_imported("client_5")
    assert [delay for delay, _ in env.timers] == [FIRST_RUN_SECONDS]


async def test_a_run_updates_the_changed_points_and_signals_them(env) -> None:
    _cache(env)["bv_2"] = {
        "point_key": "bv_2", "type_slug": "bv", "object_type": "binary-value",
        "object_instance": 2, "client_address": ADDRESS, "object_name": "pump",
        "has_priority_array": False,
    }
    _cache(env)["ai_3"] = {
        "point_key": "ai_3", "type_slug": "ai", "object_type": "analog-input",
        "object_instance": 3, "client_address": ADDRESS, POINT_MISSING_KEY: True,
    }
    env.reader.answers[("analog-value", 1)] = {
        "objectName": "setpoint-2", "priorityArray": [None] * 16,
    }
    env.reader.answers[("binary-value", 2)] = {"objectName": "pump"}
    signals: list[str] = []
    for key in ("av_1", "bv_2"):
        async_dispatcher_connect(
            env.hass, _client_point_signal("entry1", "client_5", key), lambda key=key: signals.append(key)
        )

    assert await env.sync.async_refresh("client_5") == 1
    await env.hass.async_block_till_done()

    assert _cache(env)["av_1"]["object_name"] == "setpoint-2"
    assert signals == ["av_1"]
    # The missing point is not asked for; each type gets its own properties.
    asked = {str(objid[0]): props for objects, props in env.reader.reads for objid in objects}
    assert set(asked) == {"analog-value", "binary-value"}
    assert asked["binary-value"] == METADATA_PROPERTIES["bv"]
    # The next run comes an hour later.
    assert [delay for delay, _ in env.timers] == [METADATA_SECONDS]
    snapshot = env.sync.snapshot("client_5")
    assert (snapshot["runs"], snapshot["failed_runs"], snapshot["last_changed_points"]) == (1, 0, 1)
    assert snapshot["next_run_in_seconds"] == METADATA_SECONDS


async def test_a_priority_array_read_error_keeps_the_commandability(env) -> None:
    env.reader.answers[("analog-value", 1)] = {
        "objectName": "setpoint",
        "priorityArray": PropertyError("property:read-access-denied"),
    }
    assert await env.sync.async_refresh("client_5") == 0
    assert _cache(env)["av_1"] == _av()


async def test_an_import_during_a_run_keeps_its_earlier_run(env) -> None:
    env.reader.gate = asyncio.Event()
    env.reader.answers[("analog-value", 1)] = {"objectName": "setpoint-5"}
    run = asyncio.ensure_future(env.sync.async_refresh("client_5"))
    await asyncio.sleep(0)
    _cache(env)["ai_7"] = _point_payload(5, ADDRESS, "ai", "analog-input", 7, {"presentValue": 1.0})
    env.sync.device_imported("client_5")
    env.reader.gate.set()
    assert await run == 1
    assert [delay for delay, _ in env.timers] == [FIRST_RUN_SECONDS]


async def test_a_silent_device_fails_the_run_and_keeps_the_cache(env) -> None:
    env.reader.silent = True
    with pytest.raises(MetadataNotRead):
        await env.sync.async_refresh("client_5")
    assert _cache(env)["av_1"] == _av()
    assert env.sync.snapshot("client_5")["failed_runs"] == 1
    assert [delay for delay, _ in env.timers] == [METADATA_SECONDS]


async def test_a_device_that_answers_nothing_fails_the_run(env) -> None:
    with pytest.raises(MetadataNotRead):
        await env.sync.async_refresh("client_5")


async def test_requests_join_the_run_in_progress(env) -> None:
    env.reader.gate = asyncio.Event()
    env.reader.answers[("analog-value", 1)] = {"objectName": "setpoint-3"}
    first = asyncio.ensure_future(env.sync.async_refresh("client_5"))
    second = asyncio.ensure_future(env.sync.async_refresh("client_5"))
    await asyncio.sleep(0)
    env.reader.gate.set()
    assert await asyncio.gather(first, second) == [1, 1]
    assert len(env.reader.reads) == 1


async def test_the_timer_starts_a_run(env) -> None:
    env.reader.answers[("analog-value", 1)] = {"objectName": "setpoint-4"}
    env.sync.device_imported("client_5")
    [(_, action)] = env.timers
    env.timers.clear()
    action(None)
    await env.hass.async_block_till_done()
    assert _cache(env)["av_1"]["object_name"] == "setpoint-4"


async def test_stop_cancels_timers_and_runs(env) -> None:
    env.sync.device_imported("client_5")
    assert env.timers
    env.reader.gate = asyncio.Event()
    task = asyncio.ensure_future(env.sync.async_refresh("client_5"))
    await asyncio.sleep(0)
    env.sync.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.timers == []
    assert env.hass.data[DOMAIN][KEY_METADATA_SYNC] == {}
    env.sync.device_imported("client_5")
    assert env.timers == []


async def test_no_run_starts_after_stop(env) -> None:
    """A timer's run that was queued before the unload reads nothing."""
    env.sync.stop()
    assert await env.sync.async_refresh("client_5") == 0
    assert env.reader.reads == []


async def test_button_reads_the_metadata(env) -> None:
    env.reader.answers[("analog-value", 1)] = {"description": "Hall setpoint"}
    button = BacnetMetadataRefreshButton(env.hass, "entry1", "client_5", 5)
    assert button.entity_id == "button.bacnet_doi_5_refresh_metadata"
    assert button.unique_id == "entry1-client_5-refresh-metadata"

    await button.async_press()

    assert _cache(env)["av_1"]["description"] == "Hall setpoint"


async def test_button_reports_a_device_that_does_not_answer(env) -> None:
    env.reader.silent = True
    button = BacnetMetadataRefreshButton(env.hass, "entry1", "client_5", 5)
    with pytest.raises(HomeAssistantError) as err:
        await button.async_press()
    assert err.value.translation_key == "metadata_not_read"
