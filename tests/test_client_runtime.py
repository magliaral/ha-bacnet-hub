from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason, Error, RejectPDU, RejectReason
from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.constructeddata import Any as BacAny
from bacpypes3.primitivedata import Null, ObjectIdentifier, Real
from homeassistant.exceptions import HomeAssistantError

from custom_components.bacnet_hub.client_runtime import (
    CLIENT_POINT_SCAN_LIMIT,
    DEFAULT_WRITE_PRIORITY,
    WRITE_PRIORITY_OPTIONS,
    _normalize_priority_array,
    _point_entity_id,
    _point_extra_attributes,
    _point_has_priority_array,
    _point_is_commandable,
    _point_is_writable,
    _point_platform,
    _point_unique_id,
    _read_client_object_list,
    _read_remote_properties,
    _read_remote_property,
    _transaction_seconds,
    _write_client_point_present_value,
)


def test_write_priority_options() -> None:
    assert WRITE_PRIORITY_OPTIONS == [8, 9, 10, 11, 12, 13, 14, 15, 16]
    assert DEFAULT_WRITE_PRIORITY == 8


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        (False, False),
        (None, False),
        ([1, 2], True),
        ([], False),
        ("null", False),
        ("none", False),
        ("0", False),
        ("priorityArray", True),
    ],
)
def test_point_has_priority_array(raw: Any, expected: bool) -> None:
    assert _point_has_priority_array({"has_priority_array": raw}) is expected


@pytest.mark.parametrize(
    ("type_slug", "has_pa", "writable", "commandable"),
    [
        ("av", False, True, False),
        ("av", True, True, True),
        ("bv", True, True, True),
        ("mv", True, True, True),
        ("csv", False, True, False),
        ("ao", False, False, False),
        ("ao", True, True, True),
        ("bo", True, True, True),
        ("ai", True, False, False),
        ("bi", False, False, False),
    ],
)
def test_point_writable_and_commandable(
    type_slug: str, has_pa: bool, writable: bool, commandable: bool
) -> None:
    point = {"type_slug": type_slug, "has_priority_array": has_pa}
    assert _point_is_writable(point) is writable
    assert _point_is_commandable(point) is commandable


@pytest.mark.parametrize(
    ("type_slug", "has_pa", "platform"),
    [
        ("ai", False, "sensor"),
        ("bi", False, "binary_sensor"),
        ("csv", False, "text"),
        ("mv", True, "select"),
        ("av", True, "number"),
        ("ao", True, "number"),
        ("ao", False, "sensor"),
        ("bv", True, "switch"),
        ("bo", False, "binary_sensor"),
    ],
)
def test_point_platform(type_slug: str, has_pa: bool, platform: str) -> None:
    point = {"type_slug": type_slug, "has_priority_array": has_pa}
    assert _point_platform(point) == platform


def test_point_ids_are_stable() -> None:
    # Registry-critical: changing these breaks existing installations.
    assert (
        _point_unique_id("entry1", "client_5", "ao", 3)
        == "entry1-client_5-point-ao-3"
    )
    assert (
        _point_entity_id(5, "ao", 3, entity_domain="number")
        == "number.bacnet_doi_5_ao_3"
    )
    assert _point_entity_id(5, "ai", 1) == "sensor.bacnet_doi_5_ai_1"


def test_normalize_priority_array() -> None:
    from bacpypes3.basetypes import PriorityValue

    raw = [PriorityValue(null=()), PriorityValue(real=21.5), PriorityValue(unsigned=3)]
    normalized = _normalize_priority_array(raw)
    assert normalized is not None
    assert len(normalized) == 16
    assert normalized[0] is None
    assert normalized[1] == 21.5
    assert isinstance(normalized[1], float)
    assert normalized[2] == 3
    assert normalized[3:] == [None] * 13

    # Missing priorityArray stays None (drives has_priority_array).
    assert _normalize_priority_array(None) is None
    # Plain scalars pass through; short arrays are padded to 16 slots.
    assert _normalize_priority_array([None, 1.0])[:3] == [None, 1.0, None]
    assert len(_normalize_priority_array([])) == 16


def test_point_extra_attributes() -> None:
    point = {
        "priority_array": [None] * 7 + [21.5] + [None] * 8,
        "relinquish_default": 18.0,
    }
    assert _point_extra_attributes(point) == {
        "priority_array": point["priority_array"],
        "relinquish_default": 18.0,
    }
    # Points without a priorityArray expose no priority attributes at all.
    assert _point_extra_attributes({"relinquish_default": 0}) == {}
    assert _point_extra_attributes({"priority_array": None}) == {}


class FakeApp:
    """write_property and read_property with bacpypes3 0.1.1's signatures;
    a device answer other than an ack is raised, as bacpypes3 does."""

    def __init__(self, present_value: Any = None, write_error: BaseException | None = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.read_calls: list[tuple[Any, ...]] = []
        self.present_value = present_value
        self.write_error = write_error
        self.write_result: Any = None

    async def write_property(
        self, address: Any, objid: Any, prop: Any, value: Any, array_index: Any = None, priority: Any = None
    ) -> Any:
        kwargs = {"priority": priority}
        if array_index is not None:
            kwargs["array_index"] = array_index
        self.calls.append(((address, objid, prop, value), kwargs))
        if self.write_error is not None:
            raise self.write_error
        return self.write_result

    async def read_property(self, *args: Any, array_index: Any = None) -> Any:
        self.read_calls.append(args)
        return self.present_value


async def test_write_present_value_passes_priority_kwarg() -> None:
    app = FakeApp()
    await _write_client_point_present_value(
        app, "192.168.1.10", "analogOutput", 3, 21.5, priority=8
    )
    assert app.calls == [(("192.168.1.10", "analogOutput,3", "presentValue", 21.5), {"priority": 8})]


async def test_write_present_value_without_priority() -> None:
    app = FakeApp()
    await _write_client_point_present_value(app, "192.168.1.10", "analogInput", 1, 42)
    assert app.calls == [(("192.168.1.10", "analogInput,1", "presentValue", 42), {"priority": None})]


async def test_write_present_value_relinquish_with_null() -> None:
    app = FakeApp()
    await _write_client_point_present_value(
        app, "192.168.1.10", "analogOutput", 3, Null(()), priority=8
    )
    args, kwargs = app.calls[0]
    assert isinstance(args[3], Null)
    assert kwargs == {"priority": 8}


async def test_device_rejection_is_raised_as_home_assistant_error() -> None:
    """F1: bacpypes3 raises the device's Error (a BaseException); it must
    reach the caller as HomeAssistantError, not escape ``except Exception``."""
    app = FakeApp(write_error=Error(service_choice=15, errorClass="property", errorCode="writeAccessDenied"))

    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(
            app, "192.168.1.10", "analogInput", 1, 5.0
        )

    assert excinfo.value.translation_key == "write_rejected"
    assert excinfo.value.translation_placeholders == {
        "target": "analogInput,1 presentValue",
        "reason": "property: write-access-denied",
    }


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (Error(service_choice=15, errorClass="property", errorCode="writeAccessDenied"), "write_rejected"),
        (RejectPDU(1, RejectReason.parameterOutOfRange), "write_rejected"),
        (AbortPDU(False, 1, AbortReason.noResponse), "write_no_answer"),
        (TimeoutError(), "write_no_answer"),
        (TypeError("unexpected"), "write_not_encodable"),
    ],
)
async def test_failed_write_is_never_repeated(error: BaseException, key: str) -> None:
    """F2: one WriteProperty per command; a second one, let alone with the
    priority as array index, could command the device twice."""
    app = FakeApp(write_error=error)

    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(
            app, "192.168.1.10", "binaryOutput", 2, "active", priority=10
        )

    assert excinfo.value.translation_key == key
    assert app.calls == [(("192.168.1.10", "binaryOutput,2", "presentValue", "active"), {"priority": 10})]


async def test_unanswered_write_is_reported_without_repeating_it() -> None:
    app = FakeApp()

    async def _silent(*args: Any, **kwargs: Any) -> None:
        app.calls.append((args, kwargs))
        await asyncio.Event().wait()

    app.write_property = _silent
    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(
            app, "192.168.1.10", "analogOutput", 3, 1.0, priority=8, timeout=0.01
        )

    assert excinfo.value.translation_key == "write_no_answer"
    assert len(app.calls) == 1


@pytest.mark.parametrize("marker", ["-no object class-", "-no property type-"])
async def test_value_bacpypes3_cannot_encode_is_reported(marker: str) -> None:
    app = FakeApp()
    app.write_result = marker

    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(app, "192.168.1.10", "vendorType", 1, 1.0)

    assert excinfo.value.translation_key == "write_not_encodable"


async def test_value_the_property_type_rejects_is_reported() -> None:
    # bacpypes3 casts the value to the property's datatype before sending
    app = FakeApp(write_error=ValueError("could not convert string to float: 'warm'"))

    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(app, "192.168.1.10", "analogOutput", 3, "warm")

    assert excinfo.value.translation_key == "write_not_encodable"
    assert excinfo.value.translation_placeholders == {
        "target": "analogOutput,3 presentValue",
        "reason": "not of the property's datatype",
    }
    assert "warm" not in str(excinfo.value)
    assert len(app.calls) == 1


@pytest.mark.parametrize(
    ("device", "seconds"),
    [
        (SimpleNamespace(apduTimeout=3000, numberOfApduRetries=3), 12.0),
        (SimpleNamespace(apduTimeout=6000, numberOfApduRetries=0), 6.0),
        (None, 12.0),  # bacpypes3's defaults
    ],
)
def test_transaction_lasts_apdu_timeout_times_tries(device: Any, seconds: float) -> None:
    assert _transaction_seconds(SimpleNamespace(device_object=device)) == seconds


async def test_value_quoted_by_an_encoding_error_stays_out_of_the_warning(caplog) -> None:
    app = FakeApp(write_error=ValueError("could not convert string to float: 'warm'"))

    with caplog.at_level("WARNING"), pytest.raises(HomeAssistantError):
        await _write_client_point_present_value(app, "192.168.1.10", "analogOutput", 3, "warm")

    [record] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "warm" not in record.getMessage()
    assert "analogOutput,3 presentValue" in record.getMessage()


async def test_readback_returns_device_value_not_written_value() -> None:
    # Priority 5 is active with "active": writing "inactive" at priority 8
    # does not change presentValue; the read-back must report the device
    # value, not the value that was written.
    app = FakeApp(present_value="active")
    await _write_client_point_present_value(
        app, "192.168.1.10", "binaryOutput", 2, "inactive", priority=8
    )
    value = await _read_remote_property(
        app, "192.168.1.10", "binaryOutput,2", "presentValue"
    )
    assert value == "active"
    assert app.read_calls == [("192.168.1.10", "binaryOutput,2", "presentValue")]


class FakeHass:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}


def _device_info_fields(info: Any) -> dict[str, Any]:
    """The fields set in a DeviceInfo: a dataclass with as_dict() since HA
    2026.12, a TypedDict (plain dict) on older cores."""
    as_dict = getattr(info, "as_dict", None)
    return as_dict() if callable(as_dict) else dict(info)


def test_client_device_info_avoids_deprecated_mapping_access(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """HA 2026.12 turned DeviceInfo into a dataclass; setting or reading it
    like a dict is reported and stops working in HA 2027.12."""
    from custom_components.bacnet_hub import client_runtime as rt

    hass = FakeHass()
    monkeypatch.setattr(rt, "_SUPPORTS_VIA_DEVICE_ID", True)
    rt._hub_device_id_set(hass, "entry-5", "hub-device-id")

    with caplog.at_level("WARNING"):
        info = rt._client_device_info(hass, "entry-5", "client-1", 3)

    assert _device_info_fields(info)["via_device_id"] == "hub-device-id"
    assert not [
        record for record in caplog.records if "device infos are dataclasses" in record.getMessage()
    ]


def test_client_device_info_links_hub_by_registry_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.bacnet_hub import client_runtime as rt

    hass = FakeHass()
    monkeypatch.setattr(rt, "_SUPPORTS_VIA_DEVICE_ID", True)
    rt._hub_device_id_set(hass, "entry-1", "hub-device-id")
    rt._client_cache_set(
        hass,
        "entry-1",
        "client-1",
        {"name": "Controller", "device": {"vendor_name": "ACME", "model_name": "X1"}},
    )

    info = rt._client_device_info(hass, "entry-1", "client-1", 1031010)
    fields = _device_info_fields(info)

    assert fields["identifiers"] == {("bacnet_hub", "client-1")}
    assert fields["name"] == "Controller"
    assert fields["manufacturer"] == "ACME"
    assert fields["model"] == "X1"
    # HA 2026.9 rejects the deprecated via_device key for every entity after
    # the first one; only via_device_id (registry id) is allowed.
    assert "via_device" not in fields
    assert fields["via_device_id"] == "hub-device-id"


def test_client_device_info_resolves_hub_from_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from custom_components.bacnet_hub import client_runtime as rt

    hass = FakeHass()
    monkeypatch.setattr(rt, "_SUPPORTS_VIA_DEVICE_ID", True)
    lookups: list[tuple[Any, ...]] = []

    class FakeRegistry:
        def async_get_device_by_identifier(self, identifier: Any, config_entry_id: str) -> Any:
            lookups.append((identifier, config_entry_id))
            return SimpleNamespace(id="resolved-hub-id")

    monkeypatch.setattr(rt.dr, "async_get", lambda _hass: FakeRegistry())

    info = rt._client_device_info(hass, "entry-2", "client-9", 7)
    fields = _device_info_fields(info)
    assert fields["via_device_id"] == "resolved-hub-id"
    assert lookups == [(("bacnet_hub", "entry-2"), "entry-2")]
    assert "via_device" not in fields

    # Second call is served from the cache, no further registry lookups.
    rt._client_device_info(hass, "entry-2", "client-9", 7)
    assert len(lookups) == 1


def test_client_device_info_without_hub_device_omits_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.bacnet_hub import client_runtime as rt

    hass = FakeHass()
    monkeypatch.setattr(rt, "_SUPPORTS_VIA_DEVICE_ID", True)

    class FakeRegistry:
        def async_get_device_by_identifier(self, identifier: Any, config_entry_id: str) -> Any:
            return None

    monkeypatch.setattr(rt.dr, "async_get", lambda _hass: FakeRegistry())

    info = rt._client_device_info(hass, "entry-3", "client-1", 3)
    fields = _device_info_fields(info)
    assert fields["identifiers"] == {("bacnet_hub", "client-1")}
    assert "via_device_id" not in fields
    assert "via_device" not in fields


def test_client_device_info_legacy_core_uses_via_device(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.bacnet_hub import client_runtime as rt

    hass = FakeHass()
    monkeypatch.setattr(rt, "_SUPPORTS_VIA_DEVICE_ID", False)
    rt._hub_device_id_set(hass, "entry-4", "hub-device-id")

    info = rt._client_device_info(hass, "entry-4", "client-1", 3)
    fields = _device_info_fields(info)
    assert fields["via_device"] == ("bacnet_hub", "entry-4")
    assert "via_device_id" not in fields


# --- reads through bacpypes3's own client code --------------------------------

ADDRESS = "192.168.1.10"
AI = "analog-input,0"


def _stack_app(answer: Callable[[Any], Any]) -> tuple[Any, list[Any]]:
    """A bacpypes3 Application without the network stack. Argument parsing,
    request building and response decoding are bacpypes3's own; ``answer``
    plays the device and every request that would go on the wire is kept."""
    from bacpypes3.app import Application
    from bacpypes3.vendor import get_vendor_info

    app = Application.__new__(Application)
    sent: list[Any] = []

    async def _get_vendor_info(device_address: Any = None) -> Any:
        return get_vendor_info(0)

    async def _request(apdu: Any) -> Any:
        sent.append(apdu)
        return answer(apdu)

    app.get_vendor_info = _get_vendor_info
    app.request = _request
    return app, sent


def _analog_input_device(apdu: Any) -> Any:
    """presentValue is 21.5, units are unknown to the device."""
    from bacpypes3.apdu import (
        Error,
        ReadPropertyACK,
        ReadPropertyMultipleACK,
        ReadPropertyMultipleRequest,
        ReadPropertyRequest,
    )
    from bacpypes3.basetypes import (
        ErrorType,
        ReadAccessResult,
        ReadAccessResultElement,
        ReadAccessResultElementChoice,
    )

    if isinstance(apdu, ReadPropertyMultipleRequest):
        return ReadPropertyMultipleACK(
            listOfReadAccessResults=[
                ReadAccessResult(
                    objectIdentifier=ObjectIdentifier(AI),
                    listOfResults=[
                        ReadAccessResultElement(
                            propertyIdentifier="presentValue",
                            readResult=ReadAccessResultElementChoice(
                                propertyValue=BacAny(Real(21.5))
                            ),
                        ),
                        ReadAccessResultElement(
                            propertyIdentifier="units",
                            readResult=ReadAccessResultElementChoice(
                                propertyAccessError=ErrorType(
                                    errorClass="property", errorCode="unknownProperty"
                                )
                            ),
                        ),
                    ],
                )
            ]
        )
    if isinstance(apdu, ReadPropertyRequest):
        if apdu.propertyIdentifier == PropertyIdentifier.presentValue:
            return ReadPropertyACK(
                objectIdentifier=apdu.objectIdentifier,
                propertyIdentifier=apdu.propertyIdentifier,
                propertyValue=BacAny(Real(21.5)),
            )
        raise Error(service_choice=12, errorClass="property", errorCode="unknownProperty")
    raise AssertionError(f"unexpected request: {apdu!r}")


async def test_read_remote_properties_returns_device_values() -> None:
    app, _ = _stack_app(_analog_input_device)

    values = await _read_remote_properties(app, ADDRESS, AI, ["presentValue", "units"])

    assert set(values) == {"presentValue", "units"}
    assert float(values["presentValue"]) == pytest.approx(21.5)
    assert values["units"] is None


async def test_read_remote_properties_uses_one_read_property_multiple() -> None:
    app, sent = _stack_app(_analog_input_device)

    await _read_remote_properties(app, ADDRESS, AI, ["presentValue", "units"])

    assert [type(apdu).__name__ for apdu in sent] == ["ReadPropertyMultipleRequest"]


class FakeObjectListDevice:
    """Serves a device's object list through both bacpypes3 client calls,
    element-wise ``read_property(..., "objectList", array_index=n)`` and
    ``read_object_list()``. ``fail_index`` (1-based) is an element the device
    does not deliver, which bacpypes3's read_object_list raises;
    ``whole_list_error`` is how the device refuses the whole array;
    ``refused_index`` is an element the device answers with an Error, which
    bacpypes3 raises."""

    def __init__(
        self,
        objects: list[str],
        fail_index: int | None = None,
        whole_list_error: BaseException | None = None,
        refused_index: int | None = None,
    ) -> None:
        self.objects = [ObjectIdentifier(item) for item in objects]
        self.fail_index = fail_index
        self.whole_list_error = whole_list_error
        self.refused_index = refused_index
        self.targets: set[str] = set()
        self.element_reads: list[int] = []

    async def read_property(
        self, address: str, objid: Any, prop: str, array_index: int | None = None
    ) -> Any:
        assert prop == "objectList"
        self.targets.add(str(objid))
        self.element_reads.append(array_index)
        if array_index == 0:
            return len(self.objects)
        if array_index == self.fail_index:
            raise TimeoutError
        if array_index == self.refused_index:
            raise Error(service_choice=12, errorClass="property", errorCode="readAccessDenied")
        return self.objects[array_index - 1]

    async def read_object_list(
        self, address: str, device_identifier: Any, *, concurrency: int = 4
    ) -> list[Any]:
        self.targets.add(str(device_identifier))
        if self.whole_list_error is not None:
            raise self.whole_list_error
        if self.fail_index is not None:
            raise TimeoutError
        return list(self.objects)


async def test_object_list_keeps_supported_point_objects_in_order() -> None:
    device = FakeObjectListDevice(
        [
            "device,1031010",
            "analog-input,0",
            "network-port,1",
            "binary-output,3",
            "trend-log,1",
            "multi-state-value,2",
        ]
    )

    result = await _read_client_object_list(device, ADDRESS, 1031010)

    assert result.points == [
        ("analog-input", 0),
        ("binary-output", 3),
        ("multi-state-value", 2),
    ]
    assert result.complete is True
    assert device.targets == {"device,1031010"}


async def test_object_list_is_capped_at_the_point_scan_limit() -> None:
    device = FakeObjectListDevice(
        [f"analog-input,{index}" for index in range(CLIENT_POINT_SCAN_LIMIT + 5)]
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert len(result.points) == CLIENT_POINT_SCAN_LIMIT
    assert result.points[-1] == ("analog-input", CLIENT_POINT_SCAN_LIMIT - 1)
    assert result.complete is False


async def test_object_list_cut_at_the_limit_is_incomplete_even_with_few_points() -> None:
    """Completeness depends on the device's whole list, not on how many point
    objects the first entries hold: a long list whose first entries are other
    objects is still cut, so missing points must not be flagged."""
    device = FakeObjectListDevice(
        [f"trend-log,{index}" for index in range(100)]
        + [f"analog-input,{index}" for index in range(100)]
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert len(result.points) == CLIENT_POINT_SCAN_LIMIT - 100
    assert result.complete is False


async def test_object_list_read_failure_is_raised_instead_of_a_partial_list() -> None:
    """A partial list makes the point import flag the entries it lacks as
    removed from the device."""
    device = FakeObjectListDevice(
        ["analog-input,0", "analog-input,1", "analog-input,2"], fail_index=2
    )

    with pytest.raises(TimeoutError):
        await _read_client_object_list(device, ADDRESS, 7)


def _whole_list_refusals() -> list[Any]:
    from bacpypes3.apdu import Error, RejectPDU, RejectReason

    return [
        Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
        RejectPDU(reason=RejectReason.unrecognizedService),
    ]


@pytest.mark.parametrize("refusal", _whole_list_refusals(), ids=["error", "reject"])
async def test_object_list_refused_as_a_whole_is_read_element_by_element(refusal: Any) -> None:
    """Some devices answer a whole-array read with an Error or Reject, where
    bacpypes3 only falls back for the Abort reasons the standard prescribes."""
    device = FakeObjectListDevice(
        ["device,7", "analog-input,0", "binary-output,3"], whole_list_error=refusal
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert result.points == [("analog-input", 0), ("binary-output", 3)]
    assert result.complete is True
    assert device.element_reads == [0, 1, 2, 3]


async def test_object_list_element_fallback_stops_at_the_point_scan_limit() -> None:
    from bacpypes3.apdu import Error

    device = FakeObjectListDevice(
        [f"analog-input,{index}" for index in range(CLIENT_POINT_SCAN_LIMIT + 7)],
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert len(result.points) == CLIENT_POINT_SCAN_LIMIT
    assert result.complete is False
    assert device.element_reads == list(range(CLIENT_POINT_SCAN_LIMIT + 1))


async def test_object_list_abort_is_raised_without_element_reads() -> None:
    """An Abort such as no-response means the device is not answering."""
    from bacpypes3.apdu import AbortPDU, AbortReason

    device = FakeObjectListDevice(
        ["analog-input,0"], whole_list_error=AbortPDU(reason=AbortReason.noResponse)
    )

    with pytest.raises(AbortPDU):
        await _read_client_object_list(device, ADDRESS, 7)
    assert device.element_reads == []


async def test_object_list_element_fallback_raises_instead_of_a_partial_list() -> None:
    from bacpypes3.apdu import Error

    device = FakeObjectListDevice(
        ["analog-input,0", "analog-input,1", "analog-input,2"],
        fail_index=2,
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
    )

    with pytest.raises(TimeoutError):
        await _read_client_object_list(device, ADDRESS, 7)


async def test_object_list_element_refused_by_the_device_is_raised() -> None:
    from bacpypes3.apdu import ErrorRejectAbortNack

    device = FakeObjectListDevice(
        ["analog-input,0", "analog-input,1", "analog-input,2"],
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
        refused_index=2,
    )

    with pytest.raises(ErrorRejectAbortNack):
        await _read_client_object_list(device, ADDRESS, 7)


def test_write_failure_messages_match_the_english_translations() -> None:
    import json
    from pathlib import Path

    from custom_components.bacnet_hub.client_runtime import _WRITE_FAILURE_MESSAGES

    base = Path(__file__).resolve().parent.parent / "custom_components" / "bacnet_hub"
    for name in ("strings.json", "translations/en.json"):
        exceptions = json.loads((base / name).read_text(encoding="utf-8"))["exceptions"]
        assert {key: value["message"] for key, value in exceptions.items()} == _WRITE_FAILURE_MESSAGES


async def test_discovery_sends_one_native_who_is_and_skips_the_hub() -> None:
    """F3: bacpypes3's who_is() already broadcasts globally and resolves after
    its timeout; there is no second Who-Is and no outer timeout."""
    from types import SimpleNamespace

    from bacpypes3.apdu import IAmRequest
    from bacpypes3.pdu import Address

    from custom_components.bacnet_hub.client_runtime import (
        CLIENT_DISCOVERY_TIMEOUT_SECONDS,
        _discover_remote_clients,
    )

    def _i_am(instance: int, source: str) -> IAmRequest:
        apdu = IAmRequest(
            iAmDeviceIdentifier=ObjectIdentifier(f"device,{instance}"),
            maxAPDULengthAccepted=1476,
            segmentationSupported="noSegmentation",
            vendorID=999,
        )
        apdu.pduSource = Address(source)
        return apdu

    calls: list[dict[str, Any]] = []
    answers = [[], [_i_am(1031010, "192.168.1.10"), _i_am(8123, "192.168.1.2")]]

    class App:
        async def who_is(self, **kwargs: Any) -> list[Any]:
            calls.append(kwargs)
            return answers.pop()

    server = SimpleNamespace(app=App(), instance=8123)

    assert await _discover_remote_clients(server) == [(1031010, "192.168.1.10")]
    assert await _discover_remote_clients(server) == []
    assert calls == [{"timeout": CLIENT_DISCOVERY_TIMEOUT_SECONDS}] * 2
