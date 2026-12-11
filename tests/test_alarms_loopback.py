"""Alarm queries and acknowledgments over UDP on 127.0.0.1.

A real BacnetHubServer asks a bacpypes3 device that answers
GetEventInformation in pages of one object and checks each
AcknowledgeAlarm's state and timestamp; a plain bacpypes3 device rejects the
service as unrecognized.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import (
    AcknowledgeAlarmRequest,
    GetEventInformationACK,
    GetEventInformationRequest,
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
from bacpypes3.errors import ExecutionError
from bacpypes3.object import ObjectType
from bacpypes3.primitivedata import Date, ObjectIdentifier, Time
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.bacnet_hub.alarms import KEY_ALARM_MONITOR, AlarmMonitor
from custom_components.bacnet_hub.const import DOMAIN
from custom_components.bacnet_hub.server import BacnetHubServer

pytestmark = pytest.mark.loopback

DEVICE_INSTANCE = 9007
CLIENT_ID = f"client_{DEVICE_INSTANCE}"
TRANSITION_OF_STATE = {"normal": 2, "fault": 1}


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _stamp(minute: int) -> TimeStamp:
    return TimeStamp(datetime=DateTime(date=Date((126, 12, 11, 5)), time=Time((10, minute, 0, 0))))


class AlarmingDevice(Application):
    """Keeps an alarm table and answers one object per page."""

    alarms: dict[str, dict[str, Any]]
    acknowledgments: list[tuple[str, str, int, str]]

    async def do_GetEventInformationRequest(self, apdu: GetEventInformationRequest) -> None:
        keys = list(self.alarms)
        start = 0
        if apdu.lastReceivedObjectIdentifier is not None:
            start = keys.index(str(apdu.lastReceivedObjectIdentifier)) + 1
        page = keys[start : start + 1]
        summaries = [
            GetEventInformationEventSummary(
                objectIdentifier=ObjectIdentifier(key),
                eventState=EventState(self.alarms[key]["state"]),
                acknowledgedTransitions=EventTransitionBits(self.alarms[key]["acked"]),
                eventTimestamps=[_stamp(1), _stamp(2), _stamp(3)],
                notifyType=NotifyType("alarm"),
                eventEnable=EventTransitionBits([1, 1, 1]),
                eventPriorities=[100, 50, 200],
            )
            for key in page
        ]
        await self.response(
            GetEventInformationACK(
                listOfEventSummaries=summaries, moreEvents=start + 1 < len(keys), context=apdu
            )
        )

    async def do_AcknowledgeAlarmRequest(self, apdu: AcknowledgeAlarmRequest) -> None:
        key = str(apdu.eventObjectIdentifier)
        state = str(apdu.eventStateAcknowledged)
        transition = TRANSITION_OF_STATE.get(state, 0)
        minute = apdu.timestamp.datetime.time[1]
        self.acknowledgments.append((key, state, minute, str(apdu.acknowledgmentSource)))
        if minute != transition + 1:
            raise ExecutionError("services", "invalidTimestamp")
        self.alarms[key]["acked"][transition] = 1
        await self.response(SimpleAckPDU(context=apdu))


def _device(cls: type[Application], port: int) -> Application:
    vendor_info = get_vendor_info(999)
    return cls.from_object_list(
        [
            vendor_info.get_object_class(ObjectType.device)(
                objectIdentifier=("device", DEVICE_INSTANCE),
                objectName="loopback-device",
                vendorIdentifier=999,
            ),
            vendor_info.get_object_class(ObjectType.networkPort)(
                f"127.0.0.1/32:{port}",
                objectIdentifier=("network-port", 1),
                objectName="loopback-port",
            ),
        ]
    )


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
async def loopback(tmp_path) -> AsyncIterator[Any]:
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = FakeConfigEntries()  # type: ignore[assignment]
    if hasattr(dr, "async_setup"):
        dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    hub_port, device_port = _free_udp_ports(2)
    server = BacnetHubServer(
        hass,
        {"address": f"127.0.0.1/32:{hub_port}", "instance": 8123, "kick_iam": False, "published": []},
        entry_id="loopback",
    )
    await server.start()
    devices: list[Application] = []

    def _start(cls: type[Application]) -> Application:
        device = _device(cls, device_port)
        devices.append(device)
        return device

    hass.data[DOMAIN] = {
        "servers": {"loopback": server},
        "client_point_cache": {
            "loopback": {CLIENT_ID: {"bi_0": {"client_address": f"127.0.0.1:{device_port}"}}}
        },
    }
    monitor = AlarmMonitor(hass, "loopback")
    hass.data[DOMAIN][KEY_ALARM_MONITOR] = {"loopback": monitor}
    try:
        yield SimpleNamespace(hass=hass, monitor=monitor, start=_start)
    finally:
        monitor.stop()
        for device in devices:
            device.close()
        await server.stop()
        await hass.async_stop(force=True)


async def test_alarms_are_read_page_by_page_and_acknowledged(loopback) -> None:
    device = loopback.start(AlarmingDevice)
    device.alarms = {
        "binary-input,0": {"state": "offnormal", "acked": [0, 1, 1]},
        "analog-input,1": {"state": "high-limit", "acked": [0, 0, 1]},
        "analog-value,2": {"state": "normal", "acked": [1, 1, 0]},
    }
    device.acknowledgments = []

    await loopback.monitor.request(CLIENT_ID)
    alarms = loopback.monitor.alarms(CLIENT_ID)
    # Active alarms first, then by priority and object.
    assert [(a.object, a.event_state, a.unacknowledged) for a in alarms] == [
        ("analog-input,1", "high-limit", ("to-offnormal", "to-fault")),
        ("binary-input,0", "offnormal", ("to-offnormal",)),
        ("analog-value,2", "normal", ("to-normal",)),
    ]
    assert alarms[0].time == "2026-12-11T10:01:00"
    assert loopback.monitor.snapshot(CLIENT_ID)["complete"] is True

    result = await loopback.monitor.async_acknowledge(CLIENT_ID, None)

    assert result["acknowledged"] == [
        "binary-input,0 to-offnormal",
        "analog-input,1 to-offnormal",
        "analog-input,1 to-fault",
        "analog-value,2 to-normal",
    ]
    assert device.acknowledgments == [
        ("binary-input,0", "offnormal", 1, "Home Assistant"),
        ("analog-input,1", "high-limit", 1, "Home Assistant"),
        ("analog-input,1", "fault", 2, "Home Assistant"),
        ("analog-value,2", "normal", 3, "Home Assistant"),
    ]
    assert all(not alarm.unacknowledged for alarm in loopback.monitor.alarms(CLIENT_ID))


async def test_a_refused_acknowledgment_arrives_as_the_devices_error(loopback) -> None:
    device = loopback.start(AlarmingDevice)
    # The device keeps another timestamp for to-offnormal than it reports.
    device.alarms = {"binary-input,0": {"state": "fault", "acked": [1, 0, 1]}}
    device.acknowledgments = []
    original = device.do_AcknowledgeAlarmRequest

    async def _shifted(apdu: AcknowledgeAlarmRequest) -> None:
        apdu.eventStateAcknowledged = EventState("offnormal")
        await original(apdu)

    device.do_AcknowledgeAlarmRequest = _shifted  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match=r"binary-input,0 to-fault: .*invalid-timestamp"):
        await loopback.monitor.async_acknowledge(CLIENT_ID, None)
    assert len(device.acknowledgments) == 1


async def test_a_device_without_the_service_is_recognised(loopback) -> None:
    loopback.start(Application)
    await loopback.monitor.request(CLIENT_ID)
    assert loopback.monitor.snapshot(CLIENT_ID)["supported"] is False
    with pytest.raises(HomeAssistantError) as err:
        await loopback.monitor.async_acknowledge(CLIENT_ID, None)
    assert err.value.translation_key == "alarms_unsupported"
