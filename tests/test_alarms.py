"""Alarms: schedule, events and entities."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    AcknowledgeAlarmRequest,
    Error,
    GetEventInformationACK,
    GetEventInformationRequest,
    RejectPDU,
    RejectReason,
    SimpleAckPDU,
)
from bacpypes3.app import Application
from bacpypes3.basetypes import (
    DateTime,
    EventState,
    EventTransitionBits,
    GetEventInformationEventSummary,
    NotifyType,
    TimeStamp,
)
from bacpypes3.primitivedata import Date, ObjectIdentifier, Time
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import EntityCategory

import custom_components.bacnet_hub.alarms as alarms_module
from custom_components.bacnet_hub.alarms import (
    ALARM_BACKOFF_MAX_SECONDS,
    ALARM_FIRST_RUN_SECONDS,
    ALARM_POLL_SECONDS,
    ALARM_TRIGGER_SECONDS,
    EVENT_ALARM,
    KEY_ALARM_MONITOR,
    MAX_LISTED_ALARMS,
    Alarm,
    AlarmMonitor,
    BacnetDeviceActiveAlarms,
    BacnetDeviceAlarm,
    alarm_signal,
)
from custom_components.bacnet_hub.client_runtime import _client_points_set, alarm_flag_signal
from custom_components.bacnet_hub.const import DOMAIN, POINT_MISSING_KEY
from custom_components.bacnet_hub.protocol import throttle as throttle_module
from custom_components.bacnet_hub.protocol.events import TRANSITIONS, timestamp_text, transition_into
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError, RequestClass

ENTRY = "entry1"
CLIENT = "client_5"
ADDRESS = "192.0.2.10"


def stamp(minute: int) -> TimeStamp:
    return TimeStamp(datetime=DateTime(date=Date((126, 12, 11, 5)), time=Time((10, minute, 0, 0))))


def _point(slug: str, object_type: str, instance: int, *flags: str, **extra: Any) -> dict[str, Any]:
    return {
        "point_key": f"{slug}_{instance}",
        "type_slug": slug,
        "object_type": object_type,
        "object_instance": instance,
        "client_address": ADDRESS,
        "description": f"{slug.upper()} {instance}",
        "status_flags": list(flags),
        **extra,
    }


class AlarmDevice:
    """A device that answers GetEventInformation and AcknowledgeAlarm."""

    parse_object_identifier = Application.parse_object_identifier

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.error: BaseException | None = None
        self.ack_errors: dict[str, BaseException] = {}
        self.requests: list[Any] = []
        self.classes: list[RequestClass | None] = []
        self.page_size = 1000
        # Answer only the first object, again and again (a broken pager).
        self.stuck = False
        self.gate: asyncio.Event | None = None

    async def get_vendor_info(self, **_kwargs: Any) -> Any:
        return get_vendor_info(0)

    def alarm(
        self,
        objid: str,
        state: str = "offnormal",
        acked: tuple[bool, bool, bool] = (False, True, True),
        priorities: tuple[int, int, int] = (100, 50, 200),
    ) -> None:
        self.objects[objid] = {
            "state": state,
            "acked": list(acked),
            "stamps": [stamp(1), stamp(2), stamp(3)],
            "priorities": list(priorities),
        }

    def acks(self) -> list[tuple[str, str]]:
        return [
            (str(apdu.eventObjectIdentifier), str(apdu.eventStateAcknowledged))
            for apdu in self.requests
            if isinstance(apdu, AcknowledgeAlarmRequest)
        ]

    def _raw(self, key: str) -> Any:
        obj = self.objects[key]
        return GetEventInformationEventSummary(
            objectIdentifier=ObjectIdentifier(key),
            eventState=EventState(obj["state"]),
            acknowledgedTransitions=EventTransitionBits([int(bit) for bit in obj["acked"]]),
            eventTimestamps=obj["stamps"],
            notifyType=NotifyType("alarm"),
            eventEnable=EventTransitionBits([1, 1, 1]),
            eventPriorities=obj["priorities"],
        )

    async def request(self, apdu: Any) -> Any:
        self.requests.append(apdu)
        self.classes.append(throttle_module._marked_class.get())
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(apdu, GetEventInformationRequest):
            if self.error is not None:
                raise self.error
            keys = list(self.objects)
            if self.stuck:
                return GetEventInformationACK(listOfEventSummaries=[self._raw(keys[0])], moreEvents=True)
            start = 0
            if apdu.lastReceivedObjectIdentifier is not None:
                start = keys.index(str(apdu.lastReceivedObjectIdentifier)) + 1
            page = keys[start : start + self.page_size]
            return GetEventInformationACK(
                listOfEventSummaries=[self._raw(key) for key in page],
                moreEvents=start + self.page_size < len(keys),
            )
        if isinstance(apdu, AcknowledgeAlarmRequest):
            key = str(apdu.eventObjectIdentifier)
            transition = transition_into(str(apdu.eventStateAcknowledged))
            error = self.ack_errors.get(f"{key} {TRANSITIONS[transition]}")
            if error is not None:
                raise error
            obj = self.objects[key]
            assert timestamp_text(apdu.timestamp) == timestamp_text(obj["stamps"][transition])
            obj["acked"][transition] = True
            if obj["state"] == "normal" and all(obj["acked"]):
                del self.objects[key]
            return SimpleAckPDU()
        raise AssertionError(f"unexpected request {apdu!r}")


class FakeConfigEntries:
    """What the monitor and the registries ask of the config entries."""

    def __init__(self, entry_ids: set[str] | None = None) -> None:
        self.entry_ids = entry_ids

    def async_get_entry(self, entry_id: str) -> Any:
        if self.entry_ids is not None and entry_id not in self.entry_ids:
            return None
        return SimpleNamespace(data={"instance": 8123}, options={})

    async def async_wait_initialized(self) -> None:
        return None


@pytest.fixture
async def env(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = FakeConfigEntries({ENTRY})  # type: ignore[assignment]
    if hasattr(dr, "async_setup"):
        dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    timers: list[tuple[float, Any]] = []

    def _later(hass: Any, delay: float, action: Any) -> Any:
        entry = (delay, action)
        timers.append(entry)
        return lambda: entry in timers and timers.remove(entry)

    monkeypatch.setattr(alarms_module, "async_call_later", _later)
    monkeypatch.setattr(
        alarms_module, "_registry_device", lambda registry, identifier, entry_id: SimpleNamespace(id="device-5")
    )
    device = AlarmDevice()
    hass.data[DOMAIN] = {
        "servers": {ENTRY: SimpleNamespace(app=device)},
        "client_point_cache": {
            ENTRY: {
                CLIENT: {
                    "bi_0": _point("bi", "binary-input", 0),
                    "ai_1": _point("ai", "analog-input", 1),
                    "av_2": _point("av", "analog-value", 2, "in-alarm", **{POINT_MISSING_KEY: True}),
                }
            }
        },
        "client_diag_cache": {ENTRY: {CLIENT: {"name": "OPTA"}}},
    }
    monitor = AlarmMonitor(hass, ENTRY)
    hass.data[DOMAIN][KEY_ALARM_MONITOR] = {ENTRY: monitor}
    events: list[dict[str, Any]] = []

    @callback
    def _event(event: Any) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_ALARM, _event)
    yield SimpleNamespace(hass=hass, device=device, timers=timers, monitor=monitor, events=events)
    monitor.stop()
    await hass.async_stop(force=True)


def _points(env: SimpleNamespace) -> dict[str, dict[str, Any]]:
    return env.hass.data[DOMAIN]["client_point_cache"][ENTRY][CLIENT]


def _delays(env: SimpleNamespace) -> list[float]:
    return [delay for delay, _ in env.timers]


async def _query(env: SimpleNamespace) -> None:
    task = env.monitor.request(CLIENT)
    assert task is not None
    await task
    await env.hass.async_block_till_done()


async def _timer(env: SimpleNamespace) -> None:
    [(_, action)] = env.timers
    env.timers.clear()
    action(None)
    await env.hass.async_block_till_done(wait_background_tasks=True)


def _states(env: SimpleNamespace) -> list[tuple[str, str | None, tuple[str, ...]]]:
    return [(alarm.object, alarm.event_state, alarm.unacknowledged) for alarm in env.monitor.alarms(CLIENT)]


# ----- schedule and events


async def test_first_query_after_the_import_then_every_five_minutes(env) -> None:
    env.device.alarm("binary-input,0")
    env.monitor.device_imported(CLIENT)
    assert _delays(env) == [ALARM_FIRST_RUN_SECONDS]

    await _timer(env)

    assert _delays(env) == [ALARM_POLL_SECONDS]
    assert _states(env) == [("binary-input,0", "offnormal", ("to-offnormal",))]
    assert env.device.classes == [RequestClass.POLL]
    # The first answer is the baseline: alarms that were there before the
    # start fire no event.
    assert env.events == []
    snapshot = env.monitor.snapshot(CLIENT)
    assert snapshot["supported"] is True
    assert (snapshot["runs"], snapshot["failed_runs"], snapshot["active"], snapshot["unacknowledged"]) == (
        1, 0, 1, 1,
    )
    assert snapshot["next_run_in_seconds"] == ALARM_POLL_SECONDS
    assert snapshot["complete"] is True


async def test_changes_after_the_baseline_fire_events(env) -> None:
    entity = er.async_get(env.hass).async_get_or_create(
        "binary_sensor", DOMAIN, f"{ENTRY}-{CLIENT}-point-bi-0", suggested_object_id="pump_fault"
    )
    env.device.alarm("binary-input,0")
    await _query(env)

    env.device.objects["binary-input,0"]["acked"][0] = True
    env.device.alarm("analog-input,1", "high-limit", priorities=(20, 50, 200))
    await _query(env)

    assert sorted(env.events, key=lambda event: event["object"]) == [
        {
            "device_id": "device-5",
            "device_instance": 5,
            "object": "analog-input,1",
            "entity_id": None,
            "name": "AI 1",
            "event_state": "high-limit",
            "previous_event_state": "normal",
            "unacknowledged": ["to-offnormal"],
            "time": "2026-12-11T10:01:00",
            "priority": 20,
        },
        {
            "device_id": "device-5",
            "device_instance": 5,
            "object": "binary-input,0",
            "entity_id": entity.entity_id,
            "name": "BI 0",
            "event_state": "offnormal",
            "previous_event_state": "offnormal",
            "unacknowledged": [],
            "time": "2026-12-11T10:01:00",
            "priority": 100,
        },
    ]

    env.events.clear()
    del env.device.objects["binary-input,0"]  # normal and acknowledged
    await _query(env)
    [event] = env.events
    assert (event["object"], event["event_state"], event["previous_event_state"]) == (
        "binary-input,0",
        "normal",
        "offnormal",
    )
    assert (event["unacknowledged"], event["time"], event["priority"]) == ([], None, None)

    env.events.clear()
    await _query(env)
    assert env.events == []


async def test_a_return_to_normal_waiting_for_acknowledgment_stays_listed(env) -> None:
    env.device.alarm("binary-input,0")
    await _query(env)
    env.device.alarm("binary-input,0", "normal", acked=(False, True, False))
    await _query(env)
    [event] = env.events
    assert (event["event_state"], event["unacknowledged"]) == ("normal", ["to-offnormal", "to-normal"])
    assert _states(env) == [("binary-input,0", "normal", ("to-offnormal", "to-normal"))]
    assert env.monitor.snapshot(CLIENT)["active"] == 0


async def test_an_incomplete_answer_keeps_the_objects_beyond_it(env) -> None:
    env.device.alarm("binary-input,0")
    env.device.alarm("analog-input,1", "high-limit")
    await _query(env)

    env.device.stuck = True
    del env.device.objects["analog-input,1"]
    await _query(env)

    assert env.events == []
    assert {alarm.object for alarm in env.monitor.alarms(CLIENT)} == {"binary-input,0", "analog-input,1"}
    assert env.monitor.snapshot(CLIENT)["complete"] is False


async def test_a_device_without_the_service_is_not_asked_again(env, caplog) -> None:
    caplog.set_level(logging.INFO, logger=alarms_module.__name__)
    env.device.error = RejectPDU(reason=RejectReason.unrecognizedService)
    _points(env)["ai_1"]["status_flags"] = ["in-alarm"]
    env.monitor.device_imported(CLIENT)
    await _timer(env)

    assert env.timers == []
    assert env.monitor.snapshot(CLIENT)["supported"] is False
    # Its points' in-alarm flags still count.
    assert _states(env) == [("analog-input,1", None, ())]
    [record] = [r for r in caplog.records if r.name == alarms_module.__name__]
    assert record.levelno == logging.INFO
    assert ADDRESS not in record.getMessage()
    # A flag change does not ask either.
    _client_points_set(env.hass, ENTRY, CLIENT, {"ai_1": {**_points(env)["ai_1"], "status_flags": []}})
    assert env.timers == []
    await _query(env)
    assert len(env.device.requests) == 1

    # New firmware or back after an outage: asked again.
    env.device.error = None
    env.monitor.reset(CLIENT)
    assert _delays(env) == [ALARM_FIRST_RUN_SECONDS]
    await _timer(env)
    assert env.monitor.snapshot(CLIENT)["supported"] is True


@pytest.mark.parametrize(
    "error",
    [
        PeerSilentError(30.0),
        AbortPDU(False, 1, AbortReason.noResponse),
        TimeoutError(),
        Error(service_choice=29, errorClass="services", errorCode="optionalFunctionalityNotSupported"),
    ],
)
async def test_a_query_without_answer_is_retried_with_backoff(env, error) -> None:
    env.device.alarm("binary-input,0")
    await _query(env)
    env.device.error = error
    delays = []
    for _ in range(5):
        await _timer(env)
        delays.append(_delays(env))
    assert delays == [[300.0], [600.0], [1200.0], [ALARM_BACKOFF_MAX_SECONDS], [ALARM_BACKOFF_MAX_SECONDS]]
    # The last answer stays.
    assert _states(env) == [("binary-input,0", "offnormal", ("to-offnormal",))]
    assert env.monitor.snapshot(CLIENT)["failed_runs"] == 5
    assert env.monitor.snapshot(CLIENT)["supported"] is True

    env.device.error = None
    await _timer(env)
    assert _delays(env) == [ALARM_POLL_SECONDS]
    env.device.error = error
    await _timer(env)
    assert _delays(env) == [ALARM_POLL_SECONDS]


async def test_a_failing_evaluation_keeps_the_schedule(env, monkeypatch) -> None:
    def _broken(*_args: Any) -> Any:
        raise RuntimeError("registry gone")

    env.device.alarm("binary-input,0")
    await _query(env)
    monkeypatch.setattr(alarms_module, "_registry_device", _broken)
    env.device.alarm("analog-input,1")
    await _timer(env)
    assert _delays(env) == [ALARM_POLL_SECONDS]


async def test_a_device_without_address_is_not_asked(env) -> None:
    for point in _points(env).values():
        point["client_address"] = None
    await _query(env)
    assert env.device.requests == []
    assert env.monitor.snapshot(CLIENT)["failed_runs"] == 1


async def test_a_changed_in_alarm_flag_asks_soon(env) -> None:
    signals: list[str] = []
    async_dispatcher_connect(env.hass, alarm_signal(ENTRY, CLIENT), lambda: signals.append("alarms"))
    bi = _points(env)["bi_0"]
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**bi, "status_flags": ["in-alarm"]}})
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]
    await env.hass.async_block_till_done()
    assert signals == ["alarms"]
    # Changes before the query share it.
    _client_points_set(env.hass, ENTRY, CLIENT, {"ai_1": {**_points(env)["ai_1"], "status_flags": ["in-alarm"]}})
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]


async def test_an_earlier_query_is_kept(env) -> None:
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**_points(env)["bi_0"], "status_flags": ["in-alarm"]}})
    env.monitor.device_imported(CLIENT)
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]


async def test_a_flag_first_read_as_set_asks_soon(env) -> None:
    bi = {**_points(env)["bi_0"], "status_flags": None}
    _points(env)["bi_0"] = bi
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**bi, "status_flags": ["in-alarm"]}})
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]


async def test_a_device_without_answer_keeps_its_backoff_on_flag_changes(env) -> None:
    env.device.error = AbortPDU(False, 1, AbortReason.noResponse)
    await _query(env)
    env.timers.clear()
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**_points(env)["bi_0"], "status_flags": ["in-alarm"]}})
    assert env.timers == []
    # Once it answers again, flag changes ask soon again.
    env.device.error = None
    await _query(env)
    env.timers.clear()
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**_points(env)["bi_0"], "status_flags": []}})
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]


async def test_a_flag_change_during_a_query_without_answer_keeps_the_backoff(env) -> None:
    env.device.error = AbortPDU(False, 1, AbortReason.noResponse)
    env.device.gate = asyncio.Event()
    task = env.monitor.request(CLIENT)
    await asyncio.sleep(0)
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**_points(env)["bi_0"], "status_flags": ["in-alarm"]}})
    assert _delays(env) == [ALARM_TRIGGER_SECONDS]
    env.device.gate.set()
    await task
    assert _delays(env) == [ALARM_POLL_SECONDS]


async def test_a_query_without_answer_still_updates_the_entities(env) -> None:
    signals: list[str] = []
    async_dispatcher_connect(env.hass, alarm_signal(ENTRY, CLIENT), lambda: signals.append("alarms"))
    env.device.error = AbortPDU(False, 1, AbortReason.noResponse)
    await _query(env)
    assert signals == ["alarms"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, []),  # first read, not in alarm
        ([], ["fault"]),  # another flag
        (["in-alarm"], ["in-alarm", "fault"]),
        (["in-alarm"], None),
    ],
)
async def test_other_flag_updates_ask_nothing(env, before, after) -> None:
    bi = {**_points(env)["bi_0"], "status_flags": before}
    _points(env)["bi_0"] = bi
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**bi, "status_flags": after}})
    assert env.timers == []


async def test_the_flag_signal_names_the_device(env) -> None:
    received: list[str] = []
    async_dispatcher_connect(env.hass, alarm_flag_signal(ENTRY), received.append)
    bi = _points(env)["bi_0"]
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**bi, "status_flags": ["in-alarm"]}})
    await env.hass.async_block_till_done()
    assert received == [CLIENT]


async def test_alarms_merge_the_answer_and_the_in_alarm_flags(env) -> None:
    env.device.alarm("binary-input,0", priorities=(100, 50, 200))
    env.device.alarm("binary-input,7", priorities=(20, 50, 200))
    env.device.alarm("binary-input,8", "normal", acked=(False, True, True), priorities=(1, 1, 1))
    await _query(env)
    _points(env)["ai_1"]["status_flags"] = ["in-alarm"]
    # The missing point's flag does not count.
    assert _states(env) == [
        ("binary-input,7", "offnormal", ("to-offnormal",)),
        ("binary-input,0", "offnormal", ("to-offnormal",)),
        ("analog-input,1", None, ()),
        ("binary-input,8", "normal", ("to-offnormal",)),
    ]
    assert [alarm.active for alarm in env.monitor.alarms(CLIENT)] == [True, True, True, False]


async def test_queries_wait_for_each_other_and_join_while_waiting(env) -> None:
    env.device.alarm("binary-input,0")
    env.device.gate = asyncio.Event()
    first = env.monitor.request(CLIENT)
    await asyncio.sleep(0)
    second = env.monitor.request(CLIENT)
    third = env.monitor.request(CLIENT)
    assert second is third
    assert second is not first
    env.device.gate.set()
    await asyncio.gather(first, second)
    assert len(env.device.requests) == 2
    assert env.monitor.request(CLIENT) is not second


async def test_stop_ends_timers_queries_and_the_flag_listener(env) -> None:
    env.monitor.device_imported(CLIENT)
    env.device.gate = asyncio.Event()
    task = env.monitor.request(CLIENT)
    await asyncio.sleep(0)
    env.monitor.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.timers == []
    assert env.hass.data[DOMAIN][KEY_ALARM_MONITOR] == {}
    assert env.monitor.request(CLIENT) is None
    env.monitor.device_imported(CLIENT)
    async_dispatcher_send(env.hass, alarm_flag_signal(ENTRY), CLIENT)
    assert env.timers == []


async def test_a_normal_acknowledged_entry_is_no_alarm(env) -> None:
    env.device.alarm("binary-input,0", "normal", acked=(True, True, True))
    await _query(env)
    assert _states(env) == []


async def test_alarm_is_a_dataclass_view() -> None:
    assert Alarm("binary-input,0", None).active is True
    assert Alarm("binary-input,0", "normal", ("to-normal",)).active is False


# ----- entities


async def test_device_entities_show_the_alarms(env) -> None:
    alarm = BacnetDeviceAlarm(env.hass, ENTRY, CLIENT, 5)
    active = BacnetDeviceActiveAlarms(env.hass, ENTRY, CLIENT, 5)
    assert (alarm.entity_id, alarm.unique_id) == ("binary_sensor.bacnet_doi_5_alarm", f"{ENTRY}-{CLIENT}-alarm")
    assert (active.entity_id, active.unique_id) == (
        "sensor.bacnet_doi_5_active_alarms",
        f"{ENTRY}-{CLIENT}-active-alarms",
    )
    assert alarm.device_class == "problem"
    assert alarm.entity_category is None
    assert active.entity_category is EntityCategory.DIAGNOSTIC
    assert "alarms" in active._unrecorded_attributes
    writes: list[str] = []
    for entity in (alarm, active):
        entity.async_write_ha_state = lambda entity=entity: writes.append(entity.entity_id)  # type: ignore[method-assign]
        await entity.async_added_to_hass()
    assert (alarm.is_on, active.native_value) == (False, 0)

    for instance in range(MAX_LISTED_ALARMS + 10):
        env.device.alarm(f"binary-value,{instance}")
    env.device.alarm("binary-input,0", "normal", acked=(False, True, True))
    await _query(env)

    assert writes == [alarm.entity_id, active.entity_id]
    assert alarm.is_on is True
    assert active.native_value == MAX_LISTED_ALARMS + 10
    attributes = active.extra_state_attributes
    assert len(attributes["alarms"]) == MAX_LISTED_ALARMS
    assert attributes["unacknowledged"] == MAX_LISTED_ALARMS + 11
    assert attributes["alarms"][0] == {
        "object": "binary-value,0",
        "entity_id": None,
        "name": None,
        "event_state": "offnormal",
        "unacknowledged": ["to-offnormal"],
        "time": "2026-12-11T10:01:00",
        "priority": 100,
    }

    env.device.objects.clear()
    env.device.alarm("binary-input,0", "normal", acked=(False, True, True))
    await _query(env)
    assert (alarm.is_on, active.native_value) == (False, 0)
    assert [item["object"] for item in active.extra_state_attributes["alarms"]] == ["binary-input,0"]


async def test_entities_follow_the_in_alarm_flag_at_once(env) -> None:
    alarm = BacnetDeviceAlarm(env.hass, ENTRY, CLIENT, 5)
    alarm.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    await alarm.async_added_to_hass()
    bi = _points(env)["bi_0"]
    _client_points_set(env.hass, ENTRY, CLIENT, {"bi_0": {**bi, "status_flags": ["in-alarm"]}})
    await env.hass.async_block_till_done()
    assert alarm.is_on is True
