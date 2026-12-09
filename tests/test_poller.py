"""Central poller per device: intervals, bundling, stale answers, and the
Home Assistant binding that applies only changed values."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.basetypes import StatusFlags
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier

import custom_components.bacnet_hub.client_point_entities as entities_module
import custom_components.bacnet_hub.client_updates as updates_module
from custom_components.bacnet_hub.client_point_entities import BacnetClientPointNumber
from custom_components.bacnet_hub.client_updates import (
    KEY_CLIENT_UPDATES,
    ClientPointUpdates,
    client_updates,
    entry_client_updates,
)
from custom_components.bacnet_hub.const import (
    DOMAIN,
    POINT_MISSING_KEY,
    POINT_UNAVAILABLE_KEY,
    POINT_UNAVAILABLE_REASON_KEY,
)
from custom_components.bacnet_hub.protocol.errors import FailureKind
from custom_components.bacnet_hub.protocol import throttle
from custom_components.bacnet_hub.protocol.poller import (
    BUNDLE_SECONDS,
    CONTROL_POLL_SECONDS,
    POLL_SECONDS,
    Poller,
    Stream,
)
from custom_components.bacnet_hub.protocol.reads import ReadResult
from custom_components.bacnet_hub.protocol.throttle import RequestClass

ADDRESS = "192.0.2.10"
AV = ObjectIdentifier("analog-value,1")
AO = ObjectIdentifier("analog-output,3")
CLEAR = StatusFlags([0, 0, 0, 0])


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Device:
    """Answers every read with fixed values and records the requests."""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values = values or {"presentValue": 1.0, "statusFlags": CLEAR}
        self.reads: list[tuple[list[ObjectIdentifier], tuple[str, ...]]] = []
        self.on_read: Any = None

    async def read(self, objects: list[ObjectIdentifier], properties: tuple[str, ...]) -> ReadResult:
        self.reads.append((list(objects), tuple(properties)))
        if self.on_read is not None:
            await self.on_read()
        result = ReadResult()
        for objid in objects:
            for prop in properties:
                if prop in self.values:
                    result.set(objid, prop, None, self.values[prop])
        return result


def _poller(device: Device) -> tuple[Poller, Clock]:
    clock = Clock()
    return Poller(device.read, clock=clock), clock


# ----- Poller


@pytest.mark.parametrize("interval", [POLL_SECONDS, CONTROL_POLL_SECONDS])
async def test_a_stream_is_read_once_per_interval(interval: float) -> None:
    device = Device()
    poller, clock = _poller(device)
    poller.schedule("av_1", AV, Stream.VALUE, interval)
    start = clock.now

    assert poller.next_due() == start + interval
    clock.now = start + interval
    assert await poller.run_cycle() == {"av_1": {"presentValue": 1.0, "statusFlags": CLEAR}}
    assert poller.next_due() == start + 2 * interval
    assert len(device.reads) == 1


def test_the_intervals_are_the_binding_constants() -> None:
    assert (POLL_SECONDS, CONTROL_POLL_SECONDS) == (300.0, 900.0)


async def test_streams_due_within_the_bundle_window_share_one_read() -> None:
    device = Device()
    poller, clock = _poller(device)
    start = clock.now
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
    clock.now = start + BUNDLE_SECONDS - 1
    poller.schedule("av_2", ObjectIdentifier("analog-value,2"), Stream.VALUE, POLL_SECONDS)
    clock.now = start + 2 * BUNDLE_SECONDS
    poller.schedule("av_3", ObjectIdentifier("analog-value,3"), Stream.VALUE, POLL_SECONDS)

    clock.now = start + POLL_SECONDS
    polled = await poller.run_cycle()

    assert set(polled) == {"av_1", "av_2"}
    assert len(device.reads) == 1
    # Read early, av_2 continues on the common cycle.
    assert poller.next_due() == start + 2 * BUNDLE_SECONDS + POLL_SECONDS


async def test_due_streams_of_a_point_are_read_together_and_by_property_list() -> None:
    device = Device({"presentValue": 2.0, "priorityArray": "array", "relinquishDefault": 0.0})
    poller, clock = _poller(device)
    poller.schedule("ao_3", AO, Stream.VALUE, POLL_SECONDS)
    poller.schedule("ao_3", AO, Stream.PRIORITY, POLL_SECONDS)
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)

    clock.now += POLL_SECONDS
    polled = await poller.run_cycle()

    assert sorted(device.reads, key=lambda read: len(read[1])) == [
        ([AV], ("presentValue", "statusFlags")),
        ([AO], ("presentValue", "statusFlags", "priorityArray", "relinquishDefault")),
    ]
    assert polled["ao_3"] == {
        "presentValue": 2.0, "statusFlags": None, "priorityArray": "array", "relinquishDefault": 0.0
    }


async def test_the_same_interval_keeps_the_schedule_and_a_new_one_restarts_it() -> None:
    poller, clock = _poller(Device())
    start = clock.now
    poller.schedule("av_1", AV, Stream.VALUE, CONTROL_POLL_SECONDS)
    clock.now = start + 100
    poller.schedule("av_1", AV, Stream.VALUE, CONTROL_POLL_SECONDS)
    assert poller.next_due() == start + CONTROL_POLL_SECONDS

    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
    assert poller.next_due() == start + 100 + POLL_SECONDS
    assert poller.interval("av_1", Stream.VALUE) == POLL_SECONDS


async def test_an_answer_older_than_newer_point_data_is_dropped() -> None:
    device = Device()
    poller, clock = _poller(device)
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
    poller.schedule("av_2", ObjectIdentifier("analog-value,2"), Stream.VALUE, POLL_SECONDS)

    async def cov_arrives() -> None:
        poller.touch("av_1")

    device.on_read = cov_arrives
    clock.now += POLL_SECONDS
    polled = await poller.run_cycle()

    assert set(polled) == {"av_2"}
    assert poller.stats.stale_dropped == 1


async def test_newer_data_drops_only_the_streams_it_covers() -> None:
    """A statusFlags notification during the cycle supersedes the polled
    presentValue/statusFlags, not the priority array read with them."""
    device = Device({"presentValue": 2.0, "priorityArray": "array", "relinquishDefault": 0.0})
    poller, clock = _poller(device)
    poller.schedule("ao_3", AO, Stream.VALUE, POLL_SECONDS)
    poller.schedule("ao_3", AO, Stream.PRIORITY, POLL_SECONDS)

    async def status_notification() -> None:
        poller.touch("ao_3", [Stream.VALUE])

    device.on_read = status_notification
    clock.now += POLL_SECONDS

    assert await poller.run_cycle() == {"ao_3": {"priorityArray": "array", "relinquishDefault": 0.0}}
    assert poller.stats.stale_dropped == 1


async def test_a_point_added_again_during_a_cycle_keeps_newer_data() -> None:
    device = Device()
    poller, clock = _poller(device)
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
    poller.touch("av_1")

    async def removed_added_and_notified() -> None:
        poller.cancel("av_1")
        poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
        poller.touch("av_1")

    device.on_read = removed_added_and_notified
    clock.now += POLL_SECONDS
    assert await poller.run_cycle() == {}
    assert poller.stats.stale_dropped == 1


async def test_a_point_removed_during_a_cycle_gets_no_answer() -> None:
    device = Device()
    poller, clock = _poller(device)
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)

    async def removed() -> None:
        poller.cancel("av_1")

    device.on_read = removed
    clock.now += POLL_SECONDS
    assert await poller.run_cycle() == {}
    assert poller.next_due() is None


async def test_a_failed_read_leaves_every_property_without_value() -> None:
    poller, clock = _poller(Device())

    async def silent(objects: Any, properties: Any) -> ReadResult:
        raise throttle.PeerSilentError(30.0)

    poller._read = silent
    poller.schedule("av_1", AV, Stream.VALUE, POLL_SECONDS)
    clock.now += POLL_SECONDS

    assert await poller.run_cycle() == {"av_1": {"presentValue": None, "statusFlags": None}}
    assert poller.stats.failed_reads == 1
    assert poller.next_due() == clock.now + POLL_SECONDS


async def test_cancelling_one_stream_keeps_the_other() -> None:
    poller, _clock = _poller(Device())
    poller.schedule("ao_3", AO, Stream.VALUE, CONTROL_POLL_SECONDS)
    poller.schedule("ao_3", AO, Stream.PRIORITY, POLL_SECONDS)

    poller.cancel("ao_3", Stream.PRIORITY)

    assert poller.interval("ao_3", Stream.PRIORITY) is None
    assert poller.interval("ao_3", Stream.VALUE) == CONTROL_POLL_SECONDS


async def test_no_point_count_limits_a_cycle() -> None:
    device = Device()
    poller, clock = _poller(device)
    for instance in range(1200):
        poller.schedule(f"av_{instance}", ObjectIdentifier(("analog-value", instance)), Stream.VALUE, POLL_SECONDS)

    clock.now += POLL_SECONDS
    polled = await poller.run_cycle()

    assert len(polled) == 1200
    [(objects, _props)] = device.reads
    assert len(objects) == 1200  # the reader splits it into requests


# ----- Home Assistant binding


AO_POINT = {
    "point_key": "ao_3", "type_slug": "ao", "object_type": "analog-output", "object_instance": 3,
    "object_identifier": "analog-output,3", "client_address": ADDRESS,
    "has_priority_array": True, "present_value": 20.0, "status_flags": [],
}


class ClassRecordingDevice(Device):
    """Records the request class each read runs under."""

    def __init__(self, values: dict[str, Any]) -> None:
        super().__init__(values)
        self.classes: list[RequestClass | None] = []

    async def read(self, objects: list[ObjectIdentifier], properties: tuple[str, ...]) -> ReadResult:
        self.classes.append(throttle._marked_class.get())
        return await super().read(objects, properties)


@pytest.fixture
def binding(monkeypatch) -> SimpleNamespace:
    """A hass with one imported point and a device reader under test control;
    the timer and the signals are recorded instead of run."""
    device = ClassRecordingDevice({"presentValue": 20.0, "statusFlags": CLEAR})
    app = SimpleNamespace(device_readers={Address(ADDRESS): device})
    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "client_point_cache": {"entry1": {"client_5": {"ao_3": dict(AO_POINT)}}},
                "servers": {"entry1": SimpleNamespace(app=app, instance=8123)},
            }
        }
    )
    state = SimpleNamespace(hass=hass, device=device, clock=Clock(), timers=[], signals=[], tasks=[])

    def _call_later(hass: Any, delay: float, action: Any) -> Any:
        state.timers.append((delay, action))
        return lambda: state.timers.remove((delay, action))

    def _task(hass: Any, coro: Any, **kwargs: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        state.tasks.append(task)
        return task

    monkeypatch.setattr(updates_module, "async_call_later", _call_later)
    monkeypatch.setattr(updates_module, "create_logged_task", _task)
    monkeypatch.setattr(updates_module, "async_dispatcher_send", lambda hass, signal: state.signals.append(signal))
    return state


def _updates(state: SimpleNamespace) -> ClientPointUpdates:
    """The device's updates on the test clock, registered like the real ones."""
    updates = ClientPointUpdates(state.hass, "entry1", "client_5", 5, clock=state.clock)
    state.hass.data[DOMAIN][KEY_CLIENT_UPDATES] = {"entry1": {"client_5": updates}}
    updates.register("ao_3", "analog-output", _no_subscribe)
    updates.poll("ao_3", AO, {Stream.VALUE: POLL_SECONDS})
    return updates


async def _no_subscribe() -> None:
    """Points of these tests are never probed."""


def _point(state: SimpleNamespace) -> dict[str, Any]:
    return state.hass.data[DOMAIN]["client_point_cache"]["entry1"]["client_5"]["ao_3"]


def _start_timer(state: SimpleNamespace) -> None:
    """Fire the poll timer, on time."""
    [(delay, action)] = [entry for entry in state.timers if entry[1].__name__ == "_due"]
    state.timers.remove((delay, action))
    state.clock.now += delay
    action(None)


async def _fire_timer(state: SimpleNamespace) -> None:
    _start_timer(state)
    await asyncio.gather(*state.tasks)


async def test_a_cycle_reads_as_poll_and_signals_only_changed_points(binding) -> None:
    _updates(binding)
    assert [delay for delay, _ in binding.timers] == [POLL_SECONDS]

    await _fire_timer(binding)

    assert binding.device.classes == [RequestClass.POLL]
    assert binding.signals == []  # same presentValue, no flag set

    binding.device.values["presentValue"] = 21.5
    await _fire_timer(binding)

    assert _point(binding)["present_value"] == 21.5
    assert binding.signals == [f"{DOMAIN}_client_point_entry1_client_5_ao_3"]
    assert [action.__name__ for _, action in binding.timers] == ["_due"]  # re-armed


async def test_the_last_point_removed_stops_and_drops_the_device_poller(binding) -> None:
    updates = client_updates(binding.hass, "entry1", "client_5", 5)
    updates.register("ao_3", "analog-output", _no_subscribe)
    updates.poll("ao_3", AO, {Stream.VALUE: POLL_SECONDS})

    updates.unregister("ao_3")

    assert binding.timers == []
    assert entry_client_updates(binding.hass, "entry1") == {}


async def test_a_readback_during_a_poll_cycle_is_not_delayed_and_wins(binding, monkeypatch) -> None:
    """The poll answer of a cycle in flight is older than the read-back of a
    write and must not overwrite it."""
    monkeypatch.setattr(entities_module, "CLIENT_WRITE_READBACK_DELAY_SECONDS", 0)
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    entity = BacnetClientPointNumber(binding.hass, "entry1", "client_5", 5, "ao_3")
    updates = _updates(binding)

    poll_started = asyncio.Event()
    release_poll = asyncio.Event()
    device = binding.device

    async def first_read_hangs() -> None:
        if len(device.reads) == 1:
            poll_started.set()
            await release_poll.wait()

    device.on_read = first_read_hangs
    _start_timer(binding)
    await asyncio.wait_for(poll_started.wait(), timeout=1)

    device.values = {"presentValue": 55.0, "statusFlags": CLEAR}
    await asyncio.wait_for(
        entity._async_readback_present_value(
            binding.hass.data[DOMAIN]["servers"]["entry1"].app,
            ADDRESS, "analog-output", 3, RequestClass.INTERACTIVE,
        ),
        timeout=1,
    )
    assert _point(binding)["present_value"] == 55.0  # while the poll still hangs

    device.values = {"presentValue": 20.0, "statusFlags": CLEAR}
    release_poll.set()
    await asyncio.gather(*binding.tasks)

    assert device.classes == [RequestClass.POLL, RequestClass.INTERACTIVE]
    assert _point(binding)["present_value"] == 55.0
    assert updates.snapshot()["stale_dropped"] == 1


async def test_a_polled_point_is_available_while_it_answers(binding) -> None:
    updates = _updates(binding)
    updates.cov_result("ao_3", FailureKind.REJECTED)

    binding.device.values = {}
    await _fire_timer(binding)
    assert _point(binding)[POINT_UNAVAILABLE_KEY] is True
    assert _point(binding)[POINT_UNAVAILABLE_REASON_KEY] == "poll_failed"

    binding.device.values = {"presentValue": 20.0, "statusFlags": CLEAR}
    await _fire_timer(binding)
    assert _point(binding)[POINT_UNAVAILABLE_KEY] is False
    assert POINT_UNAVAILABLE_REASON_KEY not in _point(binding)
    assert len(binding.signals) == 2


async def test_a_subscribed_point_keeps_its_availability_when_a_poll_fails(binding) -> None:
    _updates(binding)
    binding.device.values = {}

    await _fire_timer(binding)

    assert POINT_UNAVAILABLE_KEY not in _point(binding)
    assert binding.signals == []


async def test_a_polled_point_the_device_no_longer_lists_keeps_its_reason(binding) -> None:
    updates = _updates(binding)
    updates.cov_result("ao_3", FailureKind.REJECTED)
    _point(binding).update(
        {POINT_MISSING_KEY: True, POINT_UNAVAILABLE_KEY: True, POINT_UNAVAILABLE_REASON_KEY: "object_missing"}
    )
    binding.device.values = {}

    await _fire_timer(binding)

    assert _point(binding)[POINT_UNAVAILABLE_REASON_KEY] == "object_missing"


async def test_a_point_the_import_flags_missing_is_no_longer_polled(binding) -> None:
    entity = BacnetClientPointNumber(binding.hass, "entry1", "client_5", 5, "ao_3")
    entity.async_write_ha_state = lambda: None
    entity._updates = _updates(binding)
    entity._handle_points_update()
    assert entity._updates.poll_interval("ao_3", Stream.VALUE) == CONTROL_POLL_SECONDS
    assert entity._updates.poll_interval("ao_3", Stream.PRIORITY) == POLL_SECONDS

    _point(binding)[POINT_MISSING_KEY] = True
    entity._handle_points_update()
    assert entity._updates.poll_interval("ao_3", Stream.VALUE) is None
    assert entity._updates.poll_interval("ao_3", Stream.PRIORITY) is None

    _point(binding)[POINT_MISSING_KEY] = False  # listed again
    entity._handle_points_update()
    assert entity._updates.poll_interval("ao_3", Stream.VALUE) == CONTROL_POLL_SECONDS


class _OneShotCovContext:
    """Hands out queued (property, value) notifications, then cancels."""

    def __init__(self, notifications: list[tuple[str, Any]]) -> None:
        self.notifications = list(notifications)

    async def get_value(self) -> tuple[str, Any]:
        if not self.notifications:
            raise asyncio.CancelledError
        return self.notifications.pop(0)


async def test_a_value_notification_during_a_cycle_keeps_the_polled_priority(binding, monkeypatch) -> None:
    """A statusFlags notification supersedes the polled value, not the
    priority array and relinquish default read in the same request."""
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    entity = BacnetClientPointNumber(binding.hass, "entry1", "client_5", 5, "ao_3")
    updates = _updates(binding)
    updates.poll("ao_3", AO, {Stream.VALUE: POLL_SECONDS, Stream.PRIORITY: POLL_SECONDS})
    binding.device.values["relinquishDefault"] = 7.0

    async def notification_during_the_read() -> None:
        entity._cov_context = _OneShotCovContext([("statusFlags", CLEAR)])
        with pytest.raises(asyncio.CancelledError):
            await entity._async_cov_receive_loop()

    binding.device.on_read = notification_during_the_read
    await _fire_timer(binding)

    assert _point(binding)["relinquish_default"] == 7.0
    assert updates.snapshot()["stale_dropped"] == 1
