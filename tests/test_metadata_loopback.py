"""Metadata reconciliation over UDP on 127.0.0.1.

A real BacnetHubServer imports the points of a plain bacpypes3 device; the
device then renames objects and changes their state texts, and a metadata
run brings the changes into the point cache without a new import.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from bacpypes3.app import Application
from bacpypes3.local.analog import AnalogValueObjectCmd
from bacpypes3.local.multistate import MultiStateValueObject
from bacpypes3.object import ObjectType
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant

from custom_components.bacnet_hub.client_runtime import _read_client_point_payloads
from custom_components.bacnet_hub.const import DOMAIN
from custom_components.bacnet_hub.metadata import MetadataSync
from custom_components.bacnet_hub.server import BacnetHubServer

pytestmark = pytest.mark.loopback

DEVICE_INSTANCE = 9003
CLIENT_ID = f"client_{DEVICE_INSTANCE}"


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


@pytest.fixture
async def loopback(tmp_path) -> AsyncIterator[SimpleNamespace]:
    hass = HomeAssistant(str(tmp_path))
    hub_port, device_port = _free_udp_ports(2)
    server = BacnetHubServer(
        hass,
        {"address": f"127.0.0.1/32:{hub_port}", "instance": 8123, "kick_iam": False, "published": []},
        entry_id="loopback",
    )
    await server.start()
    vendor_info = get_vendor_info(999)
    setpoint = AnalogValueObjectCmd(
        objectIdentifier=("analog-value", 1),
        objectName="setpoint",
        description="Room setpoint",
        presentValue=20.0,
        relinquishDefault=20.0,
    )
    mode = MultiStateValueObject(
        objectIdentifier=("multi-state-value", 2),
        objectName="mode",
        numberOfStates=2,
        stateText=["Off", "On"],
        presentValue=1,
    )
    device = Application.from_object_list(
        [
            vendor_info.get_object_class(ObjectType.device)(
                objectIdentifier=("device", DEVICE_INSTANCE),
                objectName="loopback-device",
                vendorIdentifier=999,
            ),
            vendor_info.get_object_class(ObjectType.networkPort)(
                f"127.0.0.1/32:{device_port}",
                objectIdentifier=("network-port", 1),
                objectName="loopback-port",
            ),
            setpoint,
            mode,
        ]
    )
    address = f"127.0.0.1:{device_port}"
    payloads = await _read_client_point_payloads(
        server.app, address, DEVICE_INSTANCE, [("analog-value", 1), ("multi-state-value", 2)]
    )
    hass.data[DOMAIN] = {
        "servers": {"loopback": server},
        "client_point_cache": {"loopback": {CLIENT_ID: payloads}},
    }
    sync = MetadataSync(hass, "loopback")
    try:
        yield SimpleNamespace(hass=hass, sync=sync, setpoint=setpoint, mode=mode)
    finally:
        sync.stop()
        device.close()
        await server.stop()
        await hass.async_stop(force=True)


def _cache(loopback: SimpleNamespace) -> dict:
    return loopback.hass.data[DOMAIN]["client_point_cache"]["loopback"][CLIENT_ID]


async def test_renamed_objects_and_new_state_texts_arrive_without_an_import(loopback) -> None:
    assert _cache(loopback)["av_1"]["object_name"] == "setpoint"
    assert _cache(loopback)["mv_2"]["state_text"] == ["Off", "On"]

    loopback.setpoint.objectName = "setpoint-office"
    loopback.setpoint.description = "Office setpoint"
    loopback.mode.stateText = ["Aus", "Ein", "Auto"]
    loopback.mode.numberOfStates = 3

    assert await loopback.sync.async_refresh(CLIENT_ID) == 2

    av = _cache(loopback)["av_1"]
    assert (av["object_name"], av["description"]) == ("setpoint-office", "Office setpoint")
    assert av["has_priority_array"] is True
    mv = _cache(loopback)["mv_2"]
    assert (mv["state_text"], mv["number_of_states"]) == (["Aus", "Ein", "Auto"], 3)
    assert mv["has_priority_array"] is False


async def test_an_unchanged_device_changes_nothing(loopback) -> None:
    before = {key: dict(point) for key, point in _cache(loopback).items()}
    assert await loopback.sync.async_refresh(CLIENT_ID) == 0
    assert _cache(loopback) == before
