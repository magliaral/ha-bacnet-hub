"""Regression suite for the hub as a BACnet server.

A real BacnetHubServer publishes Home Assistant entities and a plain
bacpypes3 client talks to it over UDP on 127.0.0.1: reads, objectList,
writes forwarded to Home Assistant or denied, and COV notifications for
Home Assistant changes.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.app import Application
from bacpypes3.object import ObjectType
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.bacnet_hub.server import BacnetHubServer

pytestmark = pytest.mark.loopback

HUB_INSTANCE = 8123
SETPOINT = ObjectIdentifier("analog-value,1")
OUTDOOR = ObjectIdentifier("analog-value,2")
PUMP = ObjectIdentifier("binary-value,1")

PUBLISHED = [
    {"entity_id": "input_number.setpoint", "object_type": "analogValue", "instance": 1},
    {"entity_id": "sensor.outdoor", "object_type": "analogValue", "instance": 2},
    {"entity_id": "switch.pump", "object_type": "binaryValue", "instance": 1},
]


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _client_app(port: int) -> Application:
    vendor_info = get_vendor_info(999)
    device = vendor_info.get_object_class(ObjectType.device)(
        objectIdentifier=("device", 9001),
        objectName="loopback-client",
        vendorIdentifier=999,
    )
    network_port = vendor_info.get_object_class(ObjectType.networkPort)(
        f"127.0.0.1/32:{port}",
        objectIdentifier=("network-port", 1),
        objectName="loopback-port",
    )
    return Application.from_object_list([device, network_port])


async def _until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def loopback(tmp_path) -> AsyncIterator[SimpleNamespace]:
    hass = HomeAssistant(str(tmp_path))
    forwarded: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(call: ServiceCall) -> None:
        forwarded.append((call.domain, call.service, dict(call.data)))

    for domain, service in (
        ("input_number", "set_value"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, _record)
    hass.states.async_set("input_number.setpoint", "21.5", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.outdoor", "3.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.pump", "off")

    hub_port, client_port = _free_udp_ports(2)
    server = BacnetHubServer(
        hass,
        {
            "address": f"127.0.0.1/32:{hub_port}",
            "instance": HUB_INSTANCE,
            "kick_iam": False,
            "published": PUBLISHED,
        },
        entry_id="loopback",
    )
    await server.start()
    client = _client_app(client_port)
    try:
        yield SimpleNamespace(
            hass=hass,
            client=client,
            hub=Address(f"127.0.0.1:{hub_port}"),
            forwarded=forwarded,
        )
    finally:
        client.close()
        await server.stop()
        await hass.async_stop(force=True)


async def test_hub_answers_who_is(loopback) -> None:
    i_ams = await loopback.client.who_is(
        HUB_INSTANCE, HUB_INSTANCE, loopback.hub, timeout=2
    )

    assert [i_am.iAmDeviceIdentifier for i_am in i_ams] == [
        ObjectIdentifier(f"device,{HUB_INSTANCE}")
    ]


async def test_hub_announces_full_frames_and_64_segments(loopback) -> None:
    """Answers to the hub's own reads may use a whole BACnet/IP frame and up
    to 64 segments."""
    i_ams = await loopback.client.who_is(
        HUB_INSTANCE, HUB_INSTANCE, loopback.hub, timeout=2
    )
    result = await loopback.client.read_property_multiple(
        loopback.hub,
        [
            ObjectIdentifier(f"device,{HUB_INSTANCE}"),
            ["max-apdu-length-accepted", "max-segments-accepted", "segmentation-supported"],
        ],
    )

    assert [i_am.maxAPDULengthAccepted for i_am in i_ams] == [1476]
    values = {str(prop): value for _, prop, _, value in result}
    assert values["max-apdu-length-accepted"] == 1476
    assert values["max-segments-accepted"] == 64
    assert str(values["segmentation-supported"]) == "segmented-both"


async def test_published_entity_value_is_readable(loopback) -> None:
    value = await loopback.client.read_property(loopback.hub, SETPOINT, "present-value")

    assert value == pytest.approx(21.5)


async def test_published_object_answers_read_property_multiple(loopback) -> None:
    result = await loopback.client.read_property_multiple(
        loopback.hub, [OUTDOOR, ["present-value", "object-name"]]
    )

    values = {str(prop): value for _, prop, _, value in result}
    assert values == {"present-value": pytest.approx(3.0), "object-name": "sensor.outdoor"}


async def test_hub_device_lists_every_published_object(loopback) -> None:
    object_list = await loopback.client.read_property(
        loopback.hub, ObjectIdentifier(f"device,{HUB_INSTANCE}"), "object-list"
    )

    assert {str(oid) for oid in object_list} == {
        f"device,{HUB_INSTANCE}",
        "network-port,1",
        str(SETPOINT),
        str(OUTDOOR),
        str(PUMP),
    }


async def test_write_to_writable_object_is_forwarded_to_home_assistant(loopback) -> None:
    await loopback.client.write_property(loopback.hub, SETPOINT, "present-value", 23.0)
    await _until(lambda: loopback.forwarded)

    assert loopback.forwarded == [
        ("input_number", "set_value", {"entity_id": "input_number.setpoint", "value": 23.0})
    ]
    value = await loopback.client.read_property(loopback.hub, SETPOINT, "present-value")
    assert value == pytest.approx(23.0)


async def test_binary_write_switches_the_home_assistant_entity(loopback) -> None:
    await loopback.client.write_property(loopback.hub, PUMP, "present-value", "active")
    await _until(lambda: loopback.forwarded)

    assert loopback.forwarded == [("switch", "turn_on", {"entity_id": "switch.pump"})]


async def test_write_to_read_only_object_is_denied(loopback) -> None:
    with pytest.raises(ErrorRejectAbortNack) as excinfo:
        await loopback.client.write_property(loopback.hub, OUTDOOR, "present-value", 9.0)

    assert str(excinfo.value.errorCode) == "write-access-denied"
    value = await loopback.client.read_property(loopback.hub, OUTDOOR, "present-value")
    assert value == pytest.approx(3.0)
    assert loopback.forwarded == []


async def test_cov_subscriber_is_notified_of_home_assistant_changes(loopback) -> None:
    async with loopback.client.change_of_value(
        loopback.hub, OUTDOOR, subscriber_process_identifier=1, lifetime=60
    ) as subscription:
        loopback.hass.states.async_set(
            "sensor.outdoor", "7.5", {"unit_of_measurement": "°C"}
        )
        # The first notification reports the current value; wait for the
        # change. Leaving the context before it arrives would cancel the
        # subscription while the hub is still sending.
        async with asyncio.timeout(5.0):
            while True:
                prop, value = await subscription.get_value()
                if str(prop) == "present-value" and float(value) == pytest.approx(7.5):
                    break
