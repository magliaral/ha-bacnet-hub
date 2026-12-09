"""COV fallback: points whose subscription the device declines are polled,
stay available and are subscribed again by the device's probe."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import Error
from bacpypes3.pdu import Address

import custom_components.bacnet_hub.client_point_entities as entities_module
import custom_components.bacnet_hub.client_updates as updates_module
from custom_components.bacnet_hub.client_point_entities import BacnetClientPointSensor
from custom_components.bacnet_hub.client_runtime import (
    CLIENT_COV_LEASE_JITTER_SECONDS,
    CLIENT_COV_LEASE_SECONDS,
    CLIENT_COV_RENEW_FACTOR,
)
from custom_components.bacnet_hub.client_updates import (
    KEY_CLIENT_UPDATES,
    LOG_DEBOUNCE_SECONDS,
    PROBE_MAX_SECONDS,
    PROBE_SECONDS,
    TYPE_REFUSALS,
    SUBSCRIBE_SLOTS,
    ClientPointUpdates,
    entry_client_updates,
)
from custom_components.bacnet_hub.const import (
    DOMAIN,
    POINT_UNAVAILABLE_KEY,
    POINT_UNAVAILABLE_REASON_KEY,
)
from custom_components.bacnet_hub.protocol.errors import FailureKind
from custom_components.bacnet_hub.protocol.poller import CONTROL_POLL_SECONDS, POLL_SECONDS, Stream

ADDRESS = "192.0.2.10"
NO_RESOURCES = Error(service_choice=5, errorClass="resources", errorCode="noSpaceToAddListElement")
NOT_SUPPORTED = Error(
    service_choice=5, errorClass="services", errorCode="optionalFunctionalityNotSupported"
)


class CovDevice:
    """SubscribeCOV side of a device with a COV table of ``capacity`` entries."""

    def __init__(self, capacity: int | None = None) -> None:
        self.capacity = capacity
        self.refusal: BaseException | None = None
        self.refused_types: dict[str, BaseException] = {}
        self.gate: asyncio.Event | None = None
        self.silent = False
        self.subscribed: set[str] = set()
        self.requests = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.lifetimes: list[int] = []

    async def open(self, app: Any, **kwargs: Any) -> tuple[Any, BaseException | None]:
        self.requests += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            if self.gate is not None:
                await self.gate.wait()
            if self.silent:
                return None, TimeoutError()
            if self.refusal is not None:
                return None, self.refusal
            object_type = kwargs["object_identifier"].split(",")[0]
            if object_type in self.refused_types:
                return None, self.refused_types[object_type]
            if self.capacity is not None and len(self.subscribed) >= self.capacity:
                return None, NO_RESOURCES
            self.subscribed.add(kwargs["object_identifier"])
            self.lifetimes.append(kwargs["lifetime"])
            return SimpleNamespace(issue_confirmed_notifications=True), None
        finally:
            self.in_flight -= 1


def _point(instance: int, object_type: str, slug: str) -> dict[str, Any]:
    return {
        "point_key": f"{slug}_{instance}", "type_slug": slug, "object_type": object_type,
        "object_instance": instance, "object_identifier": f"{object_type},{instance}",
        "client_address": ADDRESS, "has_priority_array": False, "present_value": 1.0,
    }


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def env(monkeypatch) -> SimpleNamespace:
    """Point entities of one device on a CovDevice; timers are recorded,
    probe tasks run, the COV receive loops do not."""
    state = SimpleNamespace(
        device=CovDevice(), clock=Clock(), entities=[], timers=[], entity_timers=[], tasks=[],
        entity_tasks=0,
    )
    state.hass = SimpleNamespace(
        data={
            DOMAIN: {
                "client_point_cache": {"entry1": {"client_5": {}}},
                "servers": {
                    "entry1": SimpleNamespace(
                        app=SimpleNamespace(_hub_cov_contexts={}), instance=8123
                    )
                },
            }
        }
    )

    async def _open_property(context: Any, property_name: str) -> None:
        return None

    def _entity_task(hass: Any, coro: Any, **kwargs: Any) -> None:
        state.entity_tasks += 1
        coro.close()

    def _entity_later(hass: Any, delay: float, action: Any) -> Any:
        state.entity_timers.append(delay)
        return lambda: None

    def _later(hass: Any, delay: float, action: Any) -> Any:
        entry = (delay, action)
        state.timers.append(entry)
        return lambda: entry in state.timers and state.timers.remove(entry)

    def _task(hass: Any, coro: Any, **kwargs: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        state.tasks.append(task)
        return task

    monkeypatch.setattr(entities_module, "_open_cov_subscription_context", state.device.open)
    monkeypatch.setattr(entities_module, "_open_cov_property_subscription", _open_property)
    monkeypatch.setattr(entities_module, "create_logged_task", _entity_task)
    monkeypatch.setattr(entities_module, "async_call_later", _entity_later)
    monkeypatch.setattr(entities_module, "async_dispatcher_send", lambda *a, **k: None)
    monkeypatch.setattr(updates_module, "async_call_later", _later)
    monkeypatch.setattr(updates_module, "create_logged_task", _task)
    monkeypatch.setattr(updates_module, "async_dispatcher_send", lambda *a, **k: None)
    return state


def _add_points(
    env: SimpleNamespace,
    count: int,
    *,
    start: int = 0,
    object_type: str = "analog-input",
    slug: str = "ai",
) -> ClientPointUpdates:
    """Points added to Home Assistant: registered with the device's updates,
    which run on the test clock."""
    cache = env.hass.data[DOMAIN]["client_point_cache"]["entry1"]["client_5"]
    updates = entry_client_updates(env.hass, "entry1").get("client_5")
    if updates is None:
        updates = ClientPointUpdates(env.hass, "entry1", "client_5", 5, clock=env.clock)
        env.hass.data[DOMAIN][KEY_CLIENT_UPDATES] = {"entry1": {"client_5": updates}}
    for instance in range(start, start + count):
        cache[f"{slug}_{instance}"] = _point(instance, object_type, slug)
        entity = BacnetClientPointSensor(env.hass, "entry1", "client_5", 5, f"{slug}_{instance}")
        entity._updates = updates
        updates.register(entity._point_key, object_type, entity._async_reregister_cov)
        entity._sync_poll()
        env.entities.append(entity)
    return updates


async def _subscribe_all(env: SimpleNamespace) -> None:
    await asyncio.gather(*(entity._async_register_cov() for entity in env.entities))


def _cache(env: SimpleNamespace) -> dict[str, dict[str, Any]]:
    return env.hass.data[DOMAIN]["client_point_cache"]["entry1"]["client_5"]


def _timers(env: SimpleNamespace, name: str) -> list[float]:
    return [delay for delay, action in env.timers if action.__name__ == name]


async def _fire(env: SimpleNamespace, name: str) -> None:
    [entry] = [entry for entry in env.timers if entry[1].__name__ == name]
    env.timers.remove(entry)
    entry[1](None)
    await asyncio.gather(*env.tasks)


async def test_cov_capacity_limits_no_point(env) -> None:
    """K table entries for N > K points: K points by COV, the others polled
    every POLL_SECONDS, every point available."""
    env.device.capacity = 5
    updates = _add_points(env, 12)

    await _subscribe_all(env)

    keys = [entity._point_key for entity in env.entities]
    subscribed = [key for key in keys if not updates.in_poll_mode(key)]
    assert len(subscribed) == 5 == len(env.device.subscribed)
    for key in keys:
        assert not _cache(env)[key].get(POINT_UNAVAILABLE_KEY)
        expected = CONTROL_POLL_SECONDS if key in subscribed else POLL_SECONDS
        assert updates.poll_interval(key, Stream.VALUE) == expected
    # A full table is assumed after its first refusal.
    assert env.device.requests < 5 + SUBSCRIBE_SLOTS
    assert env.device.max_in_flight <= SUBSCRIBE_SLOTS


async def test_a_device_without_cov_is_asked_a_few_times_only(env) -> None:
    env.device.refusal = NOT_SUPPORTED
    updates = _add_points(env, 20)

    await _subscribe_all(env)

    assert all(updates.in_poll_mode(entity._point_key) for entity in env.entities)
    assert not any(point.get(POINT_UNAVAILABLE_KEY) for point in _cache(env).values())
    assert env.device.requests < TYPE_REFUSALS + SUBSCRIBE_SLOTS


async def test_the_probe_subscribes_polled_points_once_the_device_accepts(env) -> None:
    env.device.capacity = 2
    updates = _add_points(env, 5)
    await _subscribe_all(env)
    assert _timers(env, "_probe_due") == [PROBE_SECONDS]

    env.device.capacity = None
    await _fire(env, "_probe_due")

    assert len(env.device.subscribed) == 5
    for entity in env.entities:
        assert not updates.in_poll_mode(entity._point_key)
        assert updates.poll_interval(entity._point_key, Stream.VALUE) == CONTROL_POLL_SECONDS
    assert _timers(env, "_probe_due") == []


async def test_the_probe_backs_off_only_without_success(env) -> None:
    env.device.capacity = 1
    updates = _add_points(env, 4)
    await _subscribe_all(env)

    env.device.capacity = 2  # room for one more
    await _fire(env, "_probe_due")
    assert sum(updates.in_poll_mode(entity._point_key) for entity in env.entities) == 2
    assert _timers(env, "_probe_due") == [PROBE_SECONDS]

    delays = []
    for _ in range(6):
        await _fire(env, "_probe_due")
        delays.extend(_timers(env, "_probe_due"))
    assert delays == [600.0, 1200.0, 2400.0, PROBE_MAX_SECONDS, PROBE_MAX_SECONDS, PROBE_MAX_SECONDS]


async def test_an_unanswered_probe_keeps_the_point_polled_and_available(env) -> None:
    env.device.capacity = 0
    updates = _add_points(env, 1)
    await _subscribe_all(env)
    env.device.silent = True

    await _fire(env, "_probe_due")

    [entity] = env.entities
    assert updates.in_poll_mode(entity._point_key)
    assert not _cache(env)[entity._point_key].get(POINT_UNAVAILABLE_KEY)
    assert env.entity_timers == []  # no retry of its own, the probe owns it
    assert _timers(env, "_probe_due") == [2 * PROBE_SECONDS]


async def test_an_i_am_leaves_polled_points_to_the_probe(env) -> None:
    env.device.capacity = 0
    _add_points(env, 1)
    await _subscribe_all(env)
    tasks_before = env.entity_tasks

    env.entities[0]._handle_cov_reregister()

    assert env.entity_tasks == tasks_before


async def test_a_new_firmware_is_asked_again(env) -> None:
    env.device.refusal = NOT_SUPPORTED
    updates = _add_points(env, 8)
    await _subscribe_all(env)
    requests = env.device.requests
    env.device.refusal = None

    updates.reset_cov()
    assert _timers(env, "_probe_due") == [0.0]
    await _fire(env, "_probe_due")

    assert env.device.requests == requests + 8
    assert not any(updates.in_poll_mode(entity._point_key) for entity in env.entities)


async def test_a_removed_entity_is_not_subscribed_again(env) -> None:
    _add_points(env, 1)
    [entity] = env.entities
    entity._removed = True

    await entity._async_register_cov()

    assert env.device.requests == 0


async def test_leases_are_spread_and_renewed_before_they_expire(env, monkeypatch) -> None:
    draws: list[int] = []

    def _randrange(stop: int) -> int:
        draws.append(stop)
        return stop - 1

    monkeypatch.setattr(entities_module.random, "randrange", _randrange)
    _add_points(env, 1)

    await _subscribe_all(env)

    lifetime = CLIENT_COV_LEASE_SECONDS + CLIENT_COV_LEASE_JITTER_SECONDS - 1
    assert (CLIENT_COV_LEASE_SECONDS, CLIENT_COV_LEASE_JITTER_SECONDS) == (600, 120)
    assert draws == [CLIENT_COV_LEASE_JITTER_SECONDS]
    assert env.device.lifetimes == [lifetime]
    assert env.entity_timers == [pytest.approx(lifetime * CLIENT_COV_RENEW_FACTOR)]


async def test_one_settled_log_line_per_device(env, caplog) -> None:
    caplog.set_level(logging.INFO, logger=updates_module.__name__)
    updates = ClientPointUpdates(env.hass, "entry1", "client_5", 5)

    async def _subscribe() -> None:
        return None

    for key in ("a", "b", "c", "d", "e"):
        updates.register(key, "analog-input", _subscribe)

    def _settle() -> list[tuple[int, str]]:
        caplog.clear()
        for delay, action in list(env.timers):
            if action.__name__ == "_log_due":
                env.timers.remove((delay, action))
                action(None)
        return [(record.levelno, record.getMessage()) for record in caplog.records]

    updates.cov_result("a", FailureKind.CAPACITY)
    updates.cov_result("b", FailureKind.CAPACITY)
    updates.cov_result("c", FailureKind.UNSUPPORTED)
    assert _timers(env, "_log_due") == [LOG_DEBOUNCE_SECONDS]
    assert _settle() == [
        (
            logging.WARNING,
            "BACnet device 5 declined COV subscriptions for 3 point(s) (no resources: 2, "
            "not supported: 1); they are read every 300 s instead and subscribed again later",
        )
    ]

    updates.cov_result("a", None)
    [(level, message)] = _settle()
    assert level == logging.INFO and "for 2 point(s)" in message

    updates.cov_result("a", FailureKind.REJECTED)
    [(level, message)] = _settle()
    assert level == logging.INFO and "refused: 1" in message  # not above the warned 3

    updates.cov_result("d", FailureKind.REJECTED)
    [(level, _message)] = _settle()
    assert level == logging.WARNING

    updates.unregister("d")
    assert _timers(env, "_log_due") == []  # removal stays silent

    for key in ("a", "b", "c"):
        updates.cov_result(key, None)
    assert _settle() == [
        (logging.INFO, "BACnet device 5 accepts COV subscriptions for all points again")
    ]

    updates.cov_result("e", FailureKind.CAPACITY)
    [(level, _message)] = _settle()
    assert level == logging.WARNING


async def test_an_object_type_without_cov_leaves_the_others_subscribed(env) -> None:
    """A device may support COV for some object types only."""
    env.device.refused_types = {"characterstring-value": NOT_SUPPORTED}
    updates = _add_points(env, 6)
    await _subscribe_all(env)  # another object type is accepted first
    _add_points(env, 12, object_type="characterstring-value", slug="csv")
    strings = env.entities[6:]
    requests = env.device.requests

    await asyncio.gather(*(entity._async_register_cov() for entity in strings))

    assert all(updates.in_poll_mode(e._point_key) for e in strings)
    assert not any(updates.in_poll_mode(e._point_key) for e in env.entities[:6])
    assert len(env.device.subscribed) == 6
    # Only the first refusals (plus those already in flight) are sent.
    assert env.device.requests - requests < TYPE_REFUSALS + SUBSCRIBE_SLOTS


async def test_the_probe_tries_every_object_type(env) -> None:
    env.device.refused_types = {"characterstring-value": NOT_SUPPORTED}
    env.device.capacity = 2
    _add_points(env, 2, object_type="characterstring-value", slug="csv")
    updates = _add_points(env, 4)
    await _subscribe_all(env)
    assert sum(updates.in_poll_mode(e._point_key) for e in env.entities) == 4

    env.device.capacity = None
    await _fire(env, "_probe_due")

    assert [e._point_key for e in env.entities if updates.in_poll_mode(e._point_key)] == [
        "csv_0", "csv_1"
    ]
    assert _timers(env, "_probe_due") == [PROBE_SECONDS]  # something was subscribed


async def test_an_assumed_refusal_leaves_availability_to_the_polls(env) -> None:
    """Nothing was asked, so nothing is known about the device."""
    env.device.capacity = 1
    updates = _add_points(env, 2)
    await _subscribe_all(env)
    _add_points(env, 1, start=2)
    _cache(env)["ai_2"].update(
        {POINT_UNAVAILABLE_KEY: True, POINT_UNAVAILABLE_REASON_KEY: "cov_register_failed"}
    )
    requests = env.device.requests

    await env.entities[-1]._async_register_cov()

    assert updates.in_poll_mode("ai_2")
    assert env.device.requests == requests
    assert _cache(env)["ai_2"][POINT_UNAVAILABLE_KEY] is True


async def test_a_point_removed_while_waiting_for_a_slot_is_not_subscribed(env) -> None:
    env.device.gate = asyncio.Event()
    _add_points(env, SUBSCRIBE_SLOTS + 1)
    tasks = [asyncio.ensure_future(entity._async_register_cov()) for entity in env.entities]
    for _ in range(5):
        await asyncio.sleep(0)
    assert env.device.requests == SUBSCRIBE_SLOTS

    env.entities[-1]._removed = True
    env.device.gate.set()
    await asyncio.gather(*tasks)

    assert env.device.requests == SUBSCRIBE_SLOTS


async def test_a_stopped_device_poller_stays_stopped(env) -> None:
    """Stopped with a cycle in flight and points still registered (failed
    platform unload): no new cycle, probe or log line."""
    hanging = asyncio.Event()

    class Reader:
        async def read(self, objects: Any, properties: Any) -> Any:
            await hanging.wait()

    env.hass.data[DOMAIN]["servers"]["entry1"].app.device_readers = {Address(ADDRESS): Reader()}
    updates = _add_points(env, 1)
    [entry] = [entry for entry in env.timers if entry[1].__name__ == "_due"]
    env.timers.clear()
    env.clock.now += entry[0]
    entry[1](None)
    await asyncio.sleep(0)

    updates.stop()
    await asyncio.gather(*env.tasks, return_exceptions=True)
    updates.poll("ai_0", "analog-input,0", {Stream.VALUE: POLL_SECONDS})
    updates.cov_result("ai_0", FailureKind.CAPACITY)

    assert env.timers == []


async def test_removing_declined_points_logs_nothing(env, caplog) -> None:
    caplog.set_level(logging.INFO, logger=updates_module.__name__)
    updates = ClientPointUpdates(env.hass, "entry1", "client_5", 5)

    async def _subscribe() -> None:
        return None

    def _settle() -> None:
        for entry in [entry for entry in env.timers if entry[1].__name__ == "_log_due"]:
            env.timers.remove(entry)
            entry[1](None)

    for key in ("a", "b", "c"):
        updates.register(key, "analog-input", _subscribe)
    updates.cov_result("a", FailureKind.CAPACITY)
    _settle()
    caplog.clear()

    updates.cov_result("c", FailureKind.CAPACITY)
    updates.unregister("c")
    updates.unregister("a")
    _settle()

    assert caplog.records == []  # nothing was accepted
