"""read_property / write_property over UDP on 127.0.0.1.

A real BacnetHubServer reads and writes a plain bacpypes3 device with a
commandable analog value and a multi-state output through the services:
native parsing of objects and properties, casting of the values, releases
with Null and the JSON form of the answers.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.app import Application
from bacpypes3.local.analog import AnalogValueObjectCmd
from bacpypes3.local.multistate import MultiStateOutputObject
from bacpypes3.object import ObjectType
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.bacnet_hub.services as services_module
from custom_components.bacnet_hub.const import DOMAIN
from custom_components.bacnet_hub.server import BacnetHubServer
from custom_components.bacnet_hub.services import async_setup_services

pytestmark = pytest.mark.loopback

DEVICE_INSTANCE = 9002
STATES = ["Aus", "Stufe 1", "Stufe 2"]


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _device_app(port: int) -> Application:
    vendor_info = get_vendor_info(999)
    device = vendor_info.get_object_class(ObjectType.device)(
        objectIdentifier=("device", DEVICE_INSTANCE),
        objectName="loopback-device",
        vendorIdentifier=999,
    )
    network_port = vendor_info.get_object_class(ObjectType.networkPort)(
        f"127.0.0.1/32:{port}",
        objectIdentifier=("network-port", 1),
        objectName="loopback-port",
    )
    setpoint = AnalogValueObjectCmd(
        objectIdentifier=("analog-value", 1),
        objectName="setpoint",
        presentValue=20.0,
        relinquishDefault=20.0,
    )
    fan = MultiStateOutputObject(
        objectIdentifier=("multi-state-output", 3),
        objectName="fan",
        numberOfStates=len(STATES),
        stateText=STATES,
        presentValue=1,
        relinquishDefault=1,
    )
    return Application.from_object_list([device, network_port, setpoint, fan])


@pytest.fixture
async def loopback(tmp_path, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    hass = HomeAssistant(str(tmp_path))
    hub_port, device_port = _free_udp_ports(2)
    server = BacnetHubServer(
        hass,
        {"address": f"127.0.0.1/32:{hub_port}", "instance": 8123, "kick_iam": False, "published": []},
        entry_id="loopback",
    )
    await server.start()
    device = _device_app(device_port)
    hass.data[DOMAIN] = {
        "servers": {"loopback": server},
        "client_iam_cache": {"loopback": {str(DEVICE_INSTANCE): f"127.0.0.1:{device_port}"}},
    }
    registry = SimpleNamespace(
        async_get=lambda device_id: SimpleNamespace(
            identifiers={(DOMAIN, f"client_{DEVICE_INSTANCE}")},
            config_entries={"loopback"},
            name="loopback-device",
            name_by_user=None,
        )
    )
    monkeypatch.setattr(services_module.dr, "async_get", lambda h: registry)
    async_setup_services(hass)
    try:
        yield SimpleNamespace(hass=hass)
    finally:
        device.close()
        await server.stop()
        await hass.async_stop(force=True)


async def _read(hass: HomeAssistant, obj: str, prop: str = "presentValue", **extra: Any) -> Any:
    response = await hass.services.async_call(
        DOMAIN,
        "read_property",
        {"device": "dev", "object": obj, "property": prop, **extra},
        blocking=True,
        return_response=True,
    )
    return response["value"]


async def _write(hass: HomeAssistant, obj: str, value: Any, prop: str = "presentValue", **extra: Any) -> None:
    await hass.services.async_call(
        DOMAIN,
        "write_property",
        {"device": "dev", "object": obj, "property": prop, "value": value, **extra},
        blocking=True,
    )


async def test_commanding_and_releasing_an_analog_value(loopback) -> None:
    hass = loopback.hass
    await _write(hass, "analog-value,1", 23, priority=8)
    assert await _read(hass, "analog-value,1") == 23.0
    priority_array = await _read(hass, "analog-value,1", "priorityArray")
    assert priority_array[7] == 23.0
    assert priority_array[:7] == [None] * 7 and priority_array[8:] == [None] * 8
    assert await _read(hass, "analog-value,1", "priorityArray", array_index=0) == 16
    assert await _read(hass, "analog-value,1", "priorityArray[8]") == 23.0

    await _write(hass, "analog-value,1", None, priority=8)
    assert await _read(hass, "analog-value,1", "priorityArray") == [None] * 16
    assert await _read(hass, "analog-value,1") == 20.0


async def test_relinquish_default_is_writable(loopback) -> None:
    hass = loopback.hass
    await _write(hass, "analog-value,1", 19.5, prop="relinquishDefault")
    assert await _read(hass, "analog-value,1", "relinquishDefault") == 19.5


async def test_multi_state_output_by_state_number(loopback) -> None:
    hass = loopback.hass
    assert await _read(hass, "multi-state-output:3", "stateText") == STATES
    await _write(hass, "multi-state-output:3", "3", priority=8)
    assert await _read(hass, "multi-state-output:3") == 3
    assert await _read(hass, "multi-state-output:3", "statusFlags") == []


async def test_device_errors_reach_the_caller(loopback) -> None:
    with pytest.raises(HomeAssistantError) as raised:
        await _read(loopback.hass, "analog-value,9")
    assert raised.value.translation_key == "read_rejected"
    assert "unknown-object" in str(raised.value)
