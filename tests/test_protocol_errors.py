"""Classification of failed BACnet requests, and the bacpypes3 behaviour it
relies on."""

from __future__ import annotations

import ast
import asyncio
import socket
from pathlib import Path

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason, Error, ErrorRejectAbortNack, RejectPDU, RejectReason
from bacpypes3.app import Application
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.object import ObjectType
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.vendor import get_vendor_info
from homeassistant.exceptions import HomeAssistantError

from custom_components.bacnet_hub.client_runtime import _write_client_point_present_value
from custom_components.bacnet_hub.protocol.errors import FailureKind, classify

PROTOCOL_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "bacnet_hub" / "protocol"


def _error(error_class: str, error_code: str) -> Error:
    return Error(service_choice=12, errorClass=error_class, errorCode=error_code)


@pytest.mark.parametrize(
    ("err", "kind"),
    [
        (_error("object", "unknownObject"), FailureKind.MISSING),
        (_error("resources", "noSpaceToAddListElement"), FailureKind.CAPACITY),
        (_error("services", "optionalFunctionalityNotSupported"), FailureKind.UNSUPPORTED),
        (_error("property", "writeAccessDenied"), FailureKind.REJECTED),
        (_error("services", "covSubscriptionFailed"), FailureKind.REJECTED),
        (RejectPDU(1, RejectReason.unrecognizedService), FailureKind.UNSUPPORTED),
        (RejectPDU(1, RejectReason.bufferOverflow), FailureKind.TOO_LARGE),
        (RejectPDU(1, RejectReason.parameterOutOfRange), FailureKind.REJECTED),
        (AbortPDU(True, 1, AbortReason.segmentationNotSupported), FailureKind.TOO_LARGE),
        (AbortPDU(True, 1, AbortReason.apduTooLong), FailureKind.TOO_LARGE),
        (AbortPDU(True, 1, AbortReason.bufferOverflow), FailureKind.TOO_LARGE),
        (AbortPDU(True, 1, AbortReason.outOfResources), FailureKind.CAPACITY),
        (AbortPDU(True, 1, AbortReason.other), FailureKind.REJECTED),
        (AbortPDU(False, 1, AbortReason.noResponse), FailureKind.NO_ANSWER),
        (AbortPDU(False, 1, AbortReason.serverTimeout), FailureKind.NO_ANSWER),
        (AbortPDU(False, 1, AbortReason.invalidApduInThisState), FailureKind.NO_ANSWER),
        (AbortPDU(True, 1, AbortReason.preemptedByHigherPriorityTask), FailureKind.NO_ANSWER),
        (AbortPDU(True, 1, AbortReason.applicationExceededReplyTime), FailureKind.NO_ANSWER),
        (AbortPDU(True, 1, AbortReason.tsmTimeout), FailureKind.NO_ANSWER),
        # a device sending the proprietary reason values bacpypes3 uses locally
        (AbortPDU(True, 1, AbortReason.noResponse), FailureKind.REJECTED),
        (TimeoutError(), FailureKind.NO_ANSWER),
        (OSError("network unreachable"), FailureKind.NO_ANSWER),
    ],
)
def test_classify(err: BaseException, kind: FailureKind) -> None:
    assert classify(err) is kind


def test_protocol_package_has_no_home_assistant_imports() -> None:
    for path in sorted(PROTOCOL_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            assert not any(
                name == "homeassistant" or name.startswith("homeassistant.") for name in names
            ), f"{path.name} imports {names}"


# --- bacpypes3 contract (opt-in, real UDP on 127.0.0.1) ----------------------


def _free_udp_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _app(instance: int, port: int, *objects: object, **device_kwargs: object) -> Application:
    vendor_info = get_vendor_info(999)
    device = vendor_info.get_object_class(ObjectType.device)(
        objectIdentifier=("device", instance),
        objectName=f"device-{instance}",
        vendorIdentifier=999,
        **device_kwargs,
    )
    network_port = vendor_info.get_object_class(ObjectType.networkPort)(
        f"127.0.0.1/32:{port}",
        objectIdentifier=("network-port", 1),
        objectName="port",
    )
    return Application.from_object_list([device, network_port, *objects])


@pytest.mark.loopback
async def test_device_error_is_raised_not_returned() -> None:
    device_port, client_port = _free_udp_ports(2)
    value = AnalogValueObject(objectIdentifier=("analog-value", 1), objectName="av", presentValue=1.0)
    device = _app(100, device_port, value)
    client = _app(101, client_port)
    try:
        with pytest.raises(ErrorRejectAbortNack) as excinfo:
            await client.read_property(
                Address(f"127.0.0.1:{device_port}"),
                ObjectIdentifier("analog-value,99"),
                "present-value",
            )
    finally:
        client.close()
        device.close()

    assert not isinstance(excinfo.value, Exception)
    assert classify(excinfo.value) is FailureKind.MISSING


@pytest.mark.loopback
async def test_unanswered_request_ends_with_a_local_no_response_abort() -> None:
    silent_port, client_port = _free_udp_ports(2)
    client = _app(101, client_port, apduTimeout=100, numberOfApduRetries=0)
    try:
        with pytest.raises(AbortPDU) as excinfo:
            await client.read_property(
                Address(f"127.0.0.1:{silent_port}"),
                ObjectIdentifier("analog-value,1"),
                "present-value",
            )
    finally:
        client.close()

    assert excinfo.value.apduAbortRejectReason == AbortReason.noResponse
    assert classify(excinfo.value) is FailureKind.NO_ANSWER


class _CountingProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.received = 0

    def datagram_received(self, data: bytes, addr: object) -> None:
        self.received += 1


@pytest.mark.loopback
async def test_unanswered_write_is_reported_after_bacpypes3_stops_resending() -> None:
    """bacpypes3 sends an unanswered request once per apduTimeout until its
    retries are used up. A failure reported before that would leave a resend
    in flight that could reach the device after a newer write."""
    silent_port, client_port = _free_udp_ports(2)
    loop = asyncio.get_running_loop()
    transport, silent = await loop.create_datagram_endpoint(
        _CountingProtocol, local_addr=("127.0.0.1", silent_port)
    )
    # 1 s x (3 + 1) = 4 s: longer than the hub's former 2.5 s write timeout
    client = _app(101, client_port, apduTimeout=1000, numberOfApduRetries=3)
    try:
        with pytest.raises(HomeAssistantError) as excinfo:
            await _write_client_point_present_value(
                client, f"127.0.0.1:{silent_port}", "analog-value", 1, 5.0
            )
        sent_when_reported = silent.received
        await asyncio.sleep(1.5)
    finally:
        client.close()
        transport.close()

    assert excinfo.value.translation_key == "write_no_answer"
    assert sent_when_reported == 4
    assert silent.received == sent_when_reported
