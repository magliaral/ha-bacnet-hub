"""Foreign device registration over UDP on 127.0.0.1.

A native bacpypes3 BBMD, the hub (BacnetHubServer) and a plain bacpypes3
device both registered with it as foreign devices: registration, discovery
through the BBMD, reads and COV, a refused registration with its repair
issue and retry, an expired registration and the deregistration on stop.
The BBMD's broadcast distribution table stays empty: on 127.0.0.1 its own
entry would make it fail on the local broadcast before forwarding.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from bacpypes3.app import Application
from bacpypes3.basetypes import HostNPort, IPMode, PropertyIdentifier
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.object import ObjectType
from bacpypes3.pdu import Address, IPv4Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.vendor import get_vendor_info
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect

import custom_components.bacnet_hub.protocol.foreign as foreign_module
import custom_components.bacnet_hub.server as server_module
from custom_components.bacnet_hub.client_runtime import CovObjectSubscription, _client_rescan_signal
from custom_components.bacnet_hub.const import DOMAIN
from custom_components.bacnet_hub.protocol.foreign import RegistrationState
from custom_components.bacnet_hub.protocol.reads import device_reader
from custom_components.bacnet_hub.server import BacnetHubServer, foreign_issue_id

pytestmark = pytest.mark.loopback

ENTRY = "loopback"
HUB_INSTANCE = 8123
DEVICE_INSTANCE = 9003
TTL = 60
NAK = 0x0030
TEMPERATURE = ObjectIdentifier("analog-value,1")


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _app(instance: int, port: int, *objects: Any, bbmd_port: int | None = None) -> Application:
    vendor_info = get_vendor_info(999)
    device = vendor_info.get_object_class(ObjectType.device)(
        objectIdentifier=("device", instance),
        objectName=f"loopback-{instance}",
        vendorIdentifier=999,
    )
    network_port = vendor_info.get_object_class(ObjectType.networkPort)(
        f"127.0.0.1/32:{port}",
        objectIdentifier=("network-port", 1),
        objectName="loopback-port",
    )
    if bbmd_port is None:
        network_port.bacnetIPMode = IPMode.bbmd
        network_port.bbmdAcceptFDRegistrations = True
        network_port.bbmdForeignDeviceTable = []
        network_port.bbmdBroadcastDistributionTable = []
    else:
        network_port.bacnetIPMode = IPMode.foreign
        network_port.fdBBMDAddress = HostNPort(f"127.0.0.1:{bbmd_port}")
        network_port.fdSubscriptionLifetime = TTL
    return Application.from_object_list([device, network_port, *objects])


def _link(app: Application) -> Any:
    (link,) = app.link_layers.values()
    return link


async def _until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def network(tmp_path, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    monkeypatch.setattr(server_module, "FOREIGN_CHECK_SECONDS", 0.02)
    hass = HomeAssistant(str(tmp_path))
    await ir.async_load(hass)
    bbmd_port, hub_port, device_port = _free_udp_ports(3)
    bbmd = _app(9000, bbmd_port)
    temperature = AnalogValueObject(
        objectIdentifier=TEMPERATURE,
        objectName="temperature",
        presentValue=20.0,
        covIncrement=0.1,
    )
    device = _app(DEVICE_INSTANCE, device_port, temperature, bbmd_port=bbmd_port)
    rescans: list[Any] = []

    @callback
    def _rescan(payload: Any) -> None:
        rescans.append(payload)

    async_dispatcher_connect(hass, _client_rescan_signal(ENTRY), _rescan)
    server = BacnetHubServer(
        hass,
        {
            "address": f"127.0.0.1/32:{hub_port}",
            "instance": HUB_INSTANCE,
            "kick_iam": False,
            "published": [],
            "network_mode": "foreign",
            "bbmd_address": f"127.0.0.1:{bbmd_port}",
            "foreign_ttl": TTL,
        },
        entry_id=ENTRY,
    )
    try:
        await _until(lambda: _link(device).bbmdRegistrationStatus == 0)
        yield SimpleNamespace(
            hass=hass,
            server=server,
            bbmd=_link(bbmd),
            device=device,
            temperature=temperature,
            hub=IPv4Address(f"127.0.0.1:{hub_port}"),
            device_address=Address(f"127.0.0.1:{device_port}"),
            rescans=rescans,
        )
    finally:
        device.close()
        await server.stop()
        bbmd.close()
        await hass.async_stop(force=True)


def _state(network: SimpleNamespace) -> RegistrationState | None:
    registration = network.server.foreign_registration
    return None if registration is None else registration.state


def _issue(network: SimpleNamespace) -> ir.IssueEntry | None:
    return ir.async_get(network.hass).async_get_issue(DOMAIN, foreign_issue_id(ENTRY))


def _fdt(network: SimpleNamespace) -> dict[Any, int]:
    return {entry.fdAddress: entry.fdTTL for entry in network.bbmd.bbmdFDT}


async def test_hub_registers_and_reaches_a_device_through_the_bbmd(network) -> None:
    await network.server.start()
    await _until(lambda: _state(network) is RegistrationState.REGISTERED)

    assert _fdt(network)[network.hub] == TTL
    assert network.rescans == [{}]
    assert _issue(network) is None
    snapshot = network.server.network_snapshot()
    assert snapshot["mode"] == "foreign"
    assert snapshot["registration"]["state"] == "registered"
    assert "127.0.0.1" not in str(snapshot)

    # Discovery: the Who-Is broadcasts travel through the BBMD both ways.
    i_ams = await network.server.app.who_is(DEVICE_INSTANCE, DEVICE_INSTANCE, timeout=2)
    assert [str(i_am.pduSource) for i_am in i_ams] == [str(network.device_address)]
    i_ams = await network.device.who_is(HUB_INSTANCE, HUB_INSTANCE, timeout=2)
    assert [i_am.iAmDeviceIdentifier[1] for i_am in i_ams] == [HUB_INSTANCE]

    # Polling path.
    result = await device_reader(network.server.app, network.device_address).read(
        [TEMPERATURE], ["presentValue"]
    )
    assert result.get(TEMPERATURE, "presentValue") == 20.0

    # COV.
    async with CovObjectSubscription(
        network.server.app, network.device_address, TEMPERATURE, HUB_INSTANCE, True, 60
    ) as subscription:
        network.temperature.presentValue = 21.5
        async with asyncio.timeout(3):
            while True:
                prop, value = await subscription.get_value()
                if prop == PropertyIdentifier.presentValue and value == 21.5:
                    break


async def test_refused_registration_raises_an_issue_and_is_retried(
    network, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(foreign_module, "RETRY_MIN_SECONDS", 0.3)
    network.bbmd.register_foreign_device = lambda addr, ttl: NAK
    caplog.set_level(logging.INFO, logger=server_module.__name__)

    await network.server.start()
    await _until(lambda: _state(network) is RegistrationState.REFUSED)

    link = _link(network.server.app)
    assert link.bbmdRegistrationStatus == -2  # unregistered: no more resending
    issue = _issue(network)
    assert issue is not None
    assert issue.translation_key == "foreign_registration_refused"
    assert issue.translation_placeholders == {"code": "0x0030"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "0x0030" in warnings[0].getMessage()
    assert "127.0.0.1" not in warnings[0].getMessage()

    del network.bbmd.register_foreign_device
    await _until(lambda: _state(network) is RegistrationState.REGISTERED)

    assert _issue(network) is None
    assert _fdt(network)[network.hub] == TTL
    snapshot = network.server.network_snapshot()["registration"]
    assert snapshot["refusals"] >= 1 and snapshot["registrations"] == 1
    assert len(network.rescans) == 1


async def test_expired_registration_is_renewed_and_announced(network, monkeypatch) -> None:
    monkeypatch.setattr(network.server, "kick_iam", True)
    i_ams: list[int] = []
    original = network.device.do_IAmRequest

    async def _record(apdu) -> None:
        i_ams.append(apdu.iAmDeviceIdentifier[1])
        await original(apdu)

    network.device.do_IAmRequest = _record
    await network.server.start()
    await _until(lambda: _state(network) is RegistrationState.REGISTERED)
    await _until(lambda: i_ams.count(HUB_INSTANCE) >= 2)  # registration and start
    i_ams.clear()

    # What bacpypes3 does TTL + 30 s after an unanswered renewal.
    _link(network.server.app)._registration_expired()
    await _until(lambda: network.server.foreign_registration.expirations == 1)
    await _until(lambda: _state(network) is RegistrationState.REGISTERED)

    await _until(lambda: HUB_INSTANCE in i_ams)
    assert len(network.rescans) == 2
    assert network.server.foreign_registration.registrations == 2


async def test_stop_withdraws_the_repair_issue(network) -> None:
    network.bbmd.register_foreign_device = lambda addr, ttl: NAK
    await network.server.start()
    await _until(lambda: _issue(network) is not None)

    await network.server.stop()

    assert _issue(network) is None


async def test_stop_deregisters_from_the_bbmd(network) -> None:
    await network.server.start()
    await _until(lambda: _state(network) is RegistrationState.REGISTERED)

    await network.server.stop()

    # A registration with TTL 0 deletes the entry; without it the entry
    # would stay for TTL + 5 s.
    await _until(lambda: network.hub not in _fdt(network))
    assert network.server.foreign_registration is None


async def test_hand_set_bbmd_mode_accepts_foreign_devices(tmp_path) -> None:
    hass = HomeAssistant(str(tmp_path))
    hub_port, device_port = _free_udp_ports(2)
    server = BacnetHubServer(
        hass,
        {
            "address": f"127.0.0.1/32:{hub_port}",
            "instance": HUB_INSTANCE,
            "kick_iam": False,
            "published": [],
            "bbmd": [],
        },
        entry_id=ENTRY,
    )
    await server.start()
    device = _app(DEVICE_INSTANCE, device_port, bbmd_port=hub_port)
    try:
        await _until(lambda: _link(device).bbmdRegistrationStatus == 0)
        assert server.network_snapshot() == {"mode": "bbmd"}
        registered = [entry.fdAddress for entry in _link(server.app).bbmdFDT]
        assert registered == [IPv4Address(f"127.0.0.1:{device_port}")]
        # The property BACnet requires in BBMD mode; bacpypes3 does not fill it.
        table = await device.read_property(
            Address(f"127.0.0.1:{hub_port}"), "network-port,1", "bbmdForeignDeviceTable"
        )
        assert table == []
    finally:
        device.close()
        await server.stop()
        await hass.async_stop(force=True)


async def test_unusable_hand_set_address_starts_in_local_mode(tmp_path, caplog) -> None:
    hass = HomeAssistant(str(tmp_path))
    (hub_port,) = _free_udp_ports(1)
    server = BacnetHubServer(
        hass,
        {
            "address": f"127.0.0.1/32:{hub_port}",
            "instance": HUB_INSTANCE,
            "kick_iam": False,
            "published": [],
            # Stopped the hub from starting before: bacpypes3 resolves no names.
            "foreign": "bbmd.example",
        },
        entry_id=ENTRY,
    )
    try:
        await server.start()
        assert server.network_snapshot() == {"mode": "local"}
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("BBMD address" in message for message in warnings)
        assert not any("bbmd.example" in message for message in warnings)
    finally:
        await server.stop()
        await hass.async_stop(force=True)
