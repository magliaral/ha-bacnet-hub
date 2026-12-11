"""Point import control: one run per device, backoff after transient
failures, cached I-Ams replayed without holding up the platform setup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.pdu import Address
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

import custom_components.bacnet_hub.sensor as sensor_module
from custom_components.bacnet_hub.client_runtime import (
    ClientObjectList,
    _client_cache_get,
    _client_cache_set,
    _client_cov_unsupported,
    _client_points_get,
)
from custom_components.bacnet_hub.client_updates import KEY_CLIENT_UPDATES
from custom_components.bacnet_hub.const import (
    CONF_POINT_OVERRIDES,
    DOMAIN,
    POINT_OVERRIDES_KEY,
    client_iam_signal,
)
from custom_components.bacnet_hub.alarms import ALARM_FIRST_RUN_SECONDS, KEY_ALARM_MONITOR
from custom_components.bacnet_hub.metadata import KEY_METADATA_SYNC, METADATA_SECONDS
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError
from custom_components.bacnet_hub.server import CLIENT_IAM_CACHE_KEY

ENTRY_ID = "entry1"
ADDRESS = "192.0.2.10"


class FakeEntry:
    def __init__(self, hass: HomeAssistant) -> None:
        self.entry_id = ENTRY_ID
        self.data: dict[str, Any] = {"instance": 8123, "address": "192.0.2.1/24"}
        self.options: dict[str, Any] = {}
        self.unloads: list[Callable[[], None]] = []

    def async_on_unload(self, func: Callable[[], None]) -> None:
        self.unloads.append(func)

    def async_create_background_task(self, hass: HomeAssistant, coro: Any, name: str) -> asyncio.Task:
        return hass.async_create_background_task(coro, name)


@pytest.fixture
async def setup(tmp_path, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {
        "published": {},
        "servers": {ENTRY_ID: SimpleNamespace(app=SimpleNamespace(), instance=8123)},
        CLIENT_IAM_CACHE_KEY: {},
    }
    state = SimpleNamespace(
        refreshes=[],
        addresses=[],
        release=asyncio.Event(),
        object_list_error=None,
        discovered=[],
        retries=[],
        entry=FakeEntry(hass),
        points=[("analog-input", 1)],
        network_port=None,
        database_revision=None,
        object_list_reads=0,
        unread_points=False,
        device_data={},
    )
    state.release.set()

    async def _refresh(**kwargs: Any) -> None:
        state.refreshes.append(kwargs["client_instance"])
        state.addresses.append(kwargs["client_address"])
        _client_cache_set(
            hass,
            ENTRY_ID,
            kwargs["client_id"],
            {"database_revision": state.database_revision, **state.device_data},
        )
        await state.release.wait()

    async def _object_list(app: Any, address: str, instance: int) -> ClientObjectList:
        state.object_list_reads += 1
        if state.object_list_error is not None:
            raise state.object_list_error
        return ClientObjectList(
            list(state.points), network_port=state.network_port, size=len(state.points) + 2
        )

    async def _point_payloads(
        app: Any, address: str, instance: int, objects: list[tuple[str, int]]
    ) -> dict[str, dict[str, Any]]:
        if state.unread_points:
            return {}
        return {
            f"ai_{index}": {"point_key": f"ai_{index}", "type_slug": "ai", "object_instance": index}
            for _, index in objects
        }

    async def _discover(server: Any) -> list[tuple[int, str]]:
        return list(state.discovered)

    def _call_later(hass: Any, delay: float, action: Any) -> Callable[[], None]:
        state.retries.append((delay, action))
        return lambda: None

    monkeypatch.setattr(sensor_module, "_refresh_client_cache", _refresh)
    monkeypatch.setattr(sensor_module, "_read_client_object_list", _object_list)
    monkeypatch.setattr(sensor_module, "_read_client_point_payloads", _point_payloads)
    monkeypatch.setattr(sensor_module, "_discover_remote_clients", _discover)
    monkeypatch.setattr(sensor_module, "async_call_later", _call_later)

    async def _start() -> None:
        await sensor_module.async_setup_entry(hass, state.entry, lambda entities: None)

    state.hass = hass
    state.start = _start
    try:
        yield state
    finally:
        for unload in state.entry.unloads:
            unload()
        await hass.async_stop(force=True)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_cached_i_am_is_replayed_without_holding_up_the_setup(setup) -> None:
    setup.hass.data[DOMAIN][CLIENT_IAM_CACHE_KEY][ENTRY_ID] = {"5": ADDRESS}
    setup.release.clear()  # the device read hangs

    async with asyncio.timeout(2):
        await setup.start()
    await _settle()

    assert setup.refreshes == [5]
    setup.release.set()


async def test_device_is_processed_once_at_a_time(setup) -> None:
    await setup.start()
    setup.release.clear()

    for _ in range(3):
        async_dispatcher_send(
            setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
        )
    await _settle()
    assert setup.refreshes == [5]

    setup.release.set()
    await _settle()
    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()
    assert setup.refreshes == [5, 5]


async def test_transient_import_failure_is_retried_with_backoff(setup) -> None:
    await setup.start()
    # a device with imported points whose object list cannot be read
    _client_points_get(setup.hass, ENTRY_ID, "client_5")["ai_1"] = {"point_key": "ai_1"}
    setup.object_list_error = TimeoutError()
    setup.discovered = [(5, ADDRESS)]

    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()
    delays = []
    for _ in range(8):
        assert len(setup.retries) == len(delays) + 1
        delay, retry = setup.retries[-1]
        delays.append(delay)
        retry(None)  # the retry rescans the device
        await _settle()

    assert delays == [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 640.0, 900.0]

    setup.object_list_error = None
    _, retry = setup.retries[-1]
    retry(None)
    await _settle()
    setup.object_list_error = TimeoutError()
    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()
    assert setup.retries[-1][0] == 10.0  # reset by the successful import


async def test_silent_device_does_not_raise_the_import_backoff(setup) -> None:
    await setup.start()
    _client_points_get(setup.hass, ENTRY_ID, "client_5")["ai_1"] = {"point_key": "ai_1"}
    setup.object_list_error = PeerSilentError(30.0)
    setup.discovered = [(5, ADDRESS)]

    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()
    for _ in range(3):
        _, retry = setup.retries[-1]
        retry(None)
        await _settle()

    # retried once the device may be asked again, without growing backoff
    assert [delay for delay, _ in setup.retries] == [30.0] * 4


async def test_i_am_from_a_new_address_during_a_run_is_processed_after_it(setup) -> None:
    await setup.start()
    setup.release.clear()
    for address in (ADDRESS, "192.0.2.20", "192.0.2.21"):
        async_dispatcher_send(
            setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": address}
        )
    await _settle()
    assert setup.addresses == [ADDRESS]

    setup.release.set()
    await _settle()
    assert setup.addresses == [ADDRESS, "192.0.2.21"]  # the latest one


async def test_cached_i_ams_are_replayed_a_few_devices_at_a_time(setup) -> None:
    setup.hass.data[DOMAIN][CLIENT_IAM_CACHE_KEY][ENTRY_ID] = {
        str(instance): f"192.0.2.{instance}" for instance in range(1, 9)
    }
    setup.release.clear()

    await setup.start()
    await _settle()
    assert len(setup.refreshes) == sensor_module.CLIENT_SCAN_MAX_PARALLEL

    setup.release.set()
    await _settle()
    assert sorted(setup.refreshes) == list(range(1, 9))


async def test_first_import_of_a_device_is_retried_after_a_failure(setup) -> None:
    await setup.start()
    setup.object_list_error = TimeoutError()

    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()

    assert [delay for delay, _ in setup.retries] == [10.0]


async def _i_am(setup: SimpleNamespace) -> None:
    async_dispatcher_send(
        setup.hass, client_iam_signal(ENTRY_ID), {"instance": 5, "address": ADDRESS}
    )
    await _settle()


async def test_every_listed_point_is_imported(setup) -> None:
    """Acceptance criterion 1 at the importer: no cut anywhere."""
    setup.points = [("analog-input", index) for index in range(400)]
    await setup.start()

    await _i_am(setup)

    assert len(_client_points_get(setup.hass, ENTRY_ID, "client_5")) == 400
    assert _client_cache_get(setup.hass, ENTRY_ID, "client_5")["object_list_size"] == 402


async def test_unchanged_database_revision_spares_the_object_list(setup) -> None:
    setup.database_revision = 7
    await setup.start()

    await _i_am(setup)
    await _i_am(setup)
    assert setup.object_list_reads == 1

    setup.database_revision = 8
    await _i_am(setup)
    assert setup.object_list_reads == 2


async def test_device_without_database_revision_reads_the_list_every_time(setup) -> None:
    await setup.start()

    await _i_am(setup)
    await _i_am(setup)

    assert setup.object_list_reads == 2


async def test_import_with_unread_points_keeps_reading_the_list(setup) -> None:
    setup.database_revision = 7
    setup.unread_points = True
    await setup.start()

    await _i_am(setup)
    setup.unread_points = False
    await _i_am(setup)

    assert setup.object_list_reads == 2
    assert _client_points_get(setup.hass, ENTRY_ID, "client_5")


async def test_network_port_named_by_the_object_list_is_read_at_once(setup) -> None:
    setup.network_port = 2
    await setup.start()

    await _i_am(setup)
    assert setup.refreshes == [5, 5]

    await _i_am(setup)
    assert setup.refreshes == [5, 5, 5]


async def test_new_firmware_or_return_forgets_the_learned_capabilities(setup) -> None:
    """COV refusals, declined property subscriptions and the reader's
    findings are asked again after a firmware change or an outage."""
    resets: list[str] = []
    reader = SimpleNamespace(
        reset=lambda: resets.append("reader"), reset_quarantine=lambda: None
    )
    setup.hass.data[DOMAIN]["servers"][ENTRY_ID].app = SimpleNamespace(
        device_readers={Address(ADDRESS): reader}
    )
    setup.hass.data[DOMAIN][KEY_CLIENT_UPDATES] = {
        ENTRY_ID: {"client_5": SimpleNamespace(reset_cov=lambda: resets.append("cov"))}
    }
    unsupported = _client_cov_unsupported(setup.hass, ENTRY_ID, "client_5")
    setup.device_data = {"online": True, "firmware_revision": "1.0"}
    await setup.start()
    alarms = setup.hass.data[DOMAIN][KEY_ALARM_MONITOR][ENTRY_ID]
    alarms.reset = lambda client_id: resets.append(f"alarms {client_id}")

    await _i_am(setup)  # first import
    await _i_am(setup)  # same firmware
    unsupported.add("binary-output:priorityArray")
    assert resets == []

    setup.device_data = {"online": True, "firmware_revision": "1.1"}
    await _i_am(setup)
    assert resets == ["reader", "cov", "alarms client_5"]
    assert not unsupported

    setup.device_data = {"online": False}
    await _i_am(setup)
    setup.device_data = {"online": True}
    await _i_am(setup)
    assert resets == ["reader", "cov", "alarms client_5"] * 2


async def test_import_applies_point_settings_and_schedules_the_metadata_run(setup) -> None:
    """Point settings of the options reach the imported payloads, and the
    import schedules the device's metadata run and alarm query."""
    setup.points = [("analog-input", 1), ("analog-input", 2)]
    setup.entry.options = {
        CONF_POINT_OVERRIDES: {"5:ai_1": {"cov": False}, "6:ai_2": {"cov": False}}
    }
    await setup.start()

    await _i_am(setup)

    points = _client_points_get(setup.hass, ENTRY_ID, "client_5")
    assert points["ai_1"][POINT_OVERRIDES_KEY] == {"cov": False}
    assert POINT_OVERRIDES_KEY not in points["ai_2"]  # setting of another device
    metadata = setup.hass.data[DOMAIN][KEY_METADATA_SYNC][ENTRY_ID]
    assert metadata.snapshot("client_5")["next_run_in_seconds"] == METADATA_SECONDS
    alarms = setup.hass.data[DOMAIN][KEY_ALARM_MONITOR][ENTRY_ID]
    assert alarms.snapshot("client_5")["next_run_in_seconds"] == ALARM_FIRST_RUN_SECONDS
