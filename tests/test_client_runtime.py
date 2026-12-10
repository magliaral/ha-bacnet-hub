from __future__ import annotations

import asyncio
from typing import Any

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason, Error, RejectPDU, RejectReason
from bacpypes3.primitivedata import Null, ObjectIdentifier
from homeassistant.exceptions import HomeAssistantError

from custom_components.bacnet_hub.client_runtime import (
    DEFAULT_WRITE_PRIORITY,
    WRITE_PRIORITY_OPTIONS,
    _point_entity_id,
    _point_extra_attributes,
    _point_has_priority_array,
    _point_is_commandable,
    _point_is_writable,
    _point_platform,
    _point_unique_id,
    _read_client_object_list,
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
        ("mi", True, False, False),
        ("mo", True, True, True),
        ("mo", False, False, False),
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
        ("mi", False, "sensor"),
        ("mo", True, "select"),
        ("mo", False, "sensor"),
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
        # the throttle's watchdog ends a transaction bacpypes3 never ends
        app.calls.append((args, kwargs))
        raise TimeoutError

    app.write_property = _silent
    with pytest.raises(HomeAssistantError) as excinfo:
        await _write_client_point_present_value(
            app, "192.168.1.10", "analogOutput", 3, 1.0, priority=8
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
    from bacpypes3.pdu import Address

    from custom_components.bacnet_hub.protocol.reads import device_reader

    app = FakeApp(present_value="active")
    await _write_client_point_present_value(
        app, "192.168.1.10", "binaryOutput", 2, "inactive", priority=8
    )
    result = await device_reader(app, "192.168.1.10").read(["binary-output,2"], ["presentValue"])

    assert result.values("binary-output,2") == {"presentValue": "active"}
    assert app.read_calls == [
        (Address("192.168.1.10"), ObjectIdentifier("binary-output,2"), "presentValue")
    ]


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


def test_registry_device_prefers_the_lookup_by_identifier() -> None:
    from types import SimpleNamespace

    from custom_components.bacnet_hub import client_runtime as rt

    class Registry:
        def async_get_device_by_identifier(self, identifier: Any, config_entry_id: str) -> Any:
            return SimpleNamespace(id=f"{identifier[1]}@{config_entry_id}")

        def async_get_device(self, **_kwargs: Any) -> Any:
            raise AssertionError("deprecated, removed in Home Assistant 2027.8")

    class LegacyRegistry:  # Home Assistant 2026.3
        def async_get_device(self, *, identifiers: set[tuple[str, str]]) -> Any:
            return SimpleNamespace(id=next(iter(identifiers))[1])

    assert rt._registry_device(Registry(), ("bacnet_hub", "client-1"), "entry-1").id == (
        "client-1@entry-1"
    )
    assert rt._registry_device(LegacyRegistry(), ("bacnet_hub", "client-1"), "entry-1").id == (
        "client-1"
    )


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


# --- object list ----------------------------------------------------------------

ADDRESS = "192.168.1.10"


class FakeObjectListDevice:
    """Serves a device's object list through both bacpypes3 client calls,
    element-wise ``read_property(..., "objectList", array_index=n)`` and
    ``read_object_list()``. ``fail_index`` (1-based) is an element the device
    does not deliver, which bacpypes3's read_object_list raises;
    ``whole_list_error`` is how the device refuses the whole array;
    ``refused_index`` is an element the device answers with an Error, which
    bacpypes3 raises. Element reads yield to the loop once, so concurrent
    reads overlap and are counted."""

    def __init__(
        self,
        objects: list[Any],
        fail_index: int | None = None,
        whole_list_error: BaseException | None = None,
        refused_index: int | None = None,
        length: Any = None,
    ) -> None:
        self.objects = [
            ObjectIdentifier(item) if isinstance(item, str) and "," in item else item
            for item in objects
        ]
        self.fail_index = fail_index
        self.whole_list_error = whole_list_error
        self.refused_index = refused_index
        self.length = len(self.objects) if length is None else length
        self.targets: set[str] = set()
        self.element_reads: list[int] = []
        self.in_flight = 0
        self.peak_in_flight = 0

    async def read_property(
        self, address: str, objid: Any, prop: str, array_index: int | None = None
    ) -> Any:
        assert prop == "objectList"
        self.targets.add(str(objid))
        self.element_reads.append(array_index)
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
        finally:
            self.in_flight -= 1
        if array_index == 0:
            return self.length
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


def _large_device_objects(count: int) -> list[str]:
    """``count`` objects: every third one a trend log, the rest points."""
    kinds = ["analog-input", "binary-output", "trend-log"]
    return [f"{kinds[index % 3]},{index}" for index in range(count)]


def _supported(objects: list[str]) -> list[tuple[str, int]]:
    points = []
    for item in objects:
        kind, instance = item.split(",")
        if kind != "trend-log":
            points.append((kind, int(instance)))
    return points


async def test_object_list_keeps_supported_point_objects_in_order() -> None:
    device = FakeObjectListDevice(
        [
            "device,1031010",
            "analog-input,0",
            "network-port,1",
            "binary-output,3",
            "trend-log,1",
            "multi-state-value,2",
            "multi-state-input,4",
            "multi-state-output,5",
        ]
    )

    result = await _read_client_object_list(device, ADDRESS, 1031010)

    assert result.points == [
        ("analog-input", 0),
        ("binary-output", 3),
        ("multi-state-value", 2),
        ("multi-state-input", 4),
        ("multi-state-output", 5),
    ]
    assert result.network_port == 1
    assert result.size == 8
    assert device.targets == {"device,1031010"}


async def test_object_list_has_no_entry_limit() -> None:
    """Acceptance criterion 1: every supported object of a device becomes a
    point, however long its object list is."""
    objects = _large_device_objects(3500)
    device = FakeObjectListDevice(objects)

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert result.points == _supported(objects)
    assert len(result.points) > 2000


def _whole_list_refusals() -> list[Any]:
    return [
        Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
        RejectPDU(reason=RejectReason.unrecognizedService),
        AbortPDU(True, 1, AbortReason.apduTooLong),
        AbortPDU(True, 1, AbortReason.outOfResources),
    ]


@pytest.mark.parametrize(
    "refusal", _whole_list_refusals(), ids=["error", "reject", "apdu-too-long", "out-of-resources"]
)
async def test_object_list_refused_as_a_whole_is_read_element_by_element(refusal: Any) -> None:
    """Some devices refuse a whole-array read where bacpypes3 only falls
    back for the Abort reasons the standard prescribes."""
    device = FakeObjectListDevice(
        ["device,7", "analog-input,0", "binary-output,3"], whole_list_error=refusal
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert result.points == [("analog-input", 0), ("binary-output", 3)]
    assert sorted(device.element_reads) == [0, 1, 2, 3]


async def test_object_list_element_fallback_reads_every_entry_with_four_in_flight() -> None:
    objects = _large_device_objects(400)
    device = FakeObjectListDevice(
        objects,
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
    )

    result = await _read_client_object_list(device, ADDRESS, 7)

    assert result.points == _supported(objects)
    assert sorted(device.element_reads) == list(range(401))
    assert device.peak_in_flight == 4


@pytest.mark.parametrize(
    "abort",
    [
        AbortPDU(False, 1, AbortReason.noResponse),
        AbortPDU(True, 1, AbortReason.bufferOverflow),
        AbortPDU(True, 1, AbortReason.segmentationNotSupported),
    ],
    ids=["no-response", "buffer-overflow", "segmentation-not-supported"],
)
async def test_object_list_abort_is_raised_without_element_reads(abort: AbortPDU) -> None:
    """No answer means the device is not answering; bacpypes3 has already
    read the elements itself when it raises a size abort."""
    device = FakeObjectListDevice(["analog-input,0"], whole_list_error=abort)

    with pytest.raises(AbortPDU):
        await _read_client_object_list(device, ADDRESS, 7)
    assert device.element_reads == []


async def test_object_list_read_failure_is_raised_instead_of_a_partial_list() -> None:
    """A partial list makes the point import flag the entries it lacks as
    removed from the device."""
    device = FakeObjectListDevice(
        ["analog-input,0", "analog-input,1", "analog-input,2"], fail_index=2
    )

    with pytest.raises(TimeoutError):
        await _read_client_object_list(device, ADDRESS, 7)


async def test_object_list_element_fallback_raises_instead_of_a_partial_list() -> None:
    device = FakeObjectListDevice(
        [f"analog-input,{index}" for index in range(40)],
        fail_index=17,
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
    )

    with pytest.raises(TimeoutError):
        await _read_client_object_list(device, ADDRESS, 7)
    assert device.in_flight == 0


async def test_object_list_element_refused_by_the_device_is_raised() -> None:
    from bacpypes3.apdu import ErrorRejectAbortNack

    device = FakeObjectListDevice(
        ["analog-input,0", "analog-input,1", "analog-input,2"],
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
        refused_index=2,
    )

    with pytest.raises(ErrorRejectAbortNack):
        await _read_client_object_list(device, ADDRESS, 7)


@pytest.mark.parametrize(
    ("objects", "length"),
    [
        (["analog-input,0", "-no property type-"], None),
        (["analog-input,0", None], None),
        (["analog-input,0"], "-no property type-"),
    ],
    ids=["entry-marker", "entry-none", "length"],
)
async def test_object_list_with_an_invalid_entry_is_invalid_as_a_whole(
    objects: list[Any], length: Any
) -> None:
    """Nothing is imported or flagged as missing from a list that is not one."""
    from custom_components.bacnet_hub.protocol.object_list import InvalidObjectListError

    device = FakeObjectListDevice(objects, length=length)
    refused = FakeObjectListDevice(
        objects,
        length=length,
        whole_list_error=Error(service_choice=12, errorClass="property", errorCode="readAccessDenied"),
    )

    if length is None:
        with pytest.raises(InvalidObjectListError):
            await _read_client_object_list(device, ADDRESS, 7)
    with pytest.raises(InvalidObjectListError):
        await _read_client_object_list(refused, ADDRESS, 7)


def test_write_failure_messages_match_the_english_translations() -> None:
    import json
    from pathlib import Path

    from custom_components.bacnet_hub.client_runtime import _DEVICE_FAILURE_MESSAGES

    base = Path(__file__).resolve().parent.parent / "custom_components" / "bacnet_hub"
    for name in ("strings.json", "translations/en.json"):
        exceptions = json.loads((base / name).read_text(encoding="utf-8"))["exceptions"]
        assert {key: value["message"] for key, value in exceptions.items()} == _DEVICE_FAILURE_MESSAGES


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


class FakeDeviceDataApp:
    """Answers ReadPropertyMultiple like bacpypes3 from a value table per
    object; objects not in the table stay unanswered."""

    def __init__(self, objects: dict[str, dict[str, Any]]) -> None:
        self.objects = {ObjectIdentifier(objid): values for objid, values in objects.items()}
        self.requests: list[list[str]] = []

    async def read_property_multiple(self, address: Any, parameters: list[Any]) -> list[Any]:
        from custom_components.bacnet_hub.protocol.reads import property_name

        self.requests.append([str(objid) for objid in parameters[0::2]])
        answers = []
        for objid, props in zip(parameters[0::2], parameters[1::2]):
            if objid not in self.objects:
                raise TimeoutError
            for prop in props:
                value = self.objects[objid].get(property_name(prop))
                if value is not None:
                    answers.append((objid, prop, None, value))
        return answers

    async def read_property(self, *args: Any, **kwargs: Any) -> Any:
        raise TimeoutError


async def test_device_data_is_read_with_one_request_per_object() -> None:
    from custom_components.bacnet_hub.client_runtime import _read_client_runtime

    app = FakeDeviceDataApp(
        {
            "device,7": {
                "objectName": "OPTA",
                "objectIdentifier": ObjectIdentifier("device,7"),
                "vendorName": "Arduino",
                "firmwareRevision": "1.2",
                "databaseRevision": 42,
            },
            "network-port,3": {
                "objectIdentifier": ObjectIdentifier("network-port,3"),
                "bacnetIPUDPPort": 47808,
            },
        }
    )

    data = await _read_client_runtime(app, 7, ADDRESS, network_port_instance_hint=3)

    assert app.requests == [["device,7"], ["network-port,3"]]
    assert data["online"] is True
    assert data["has_network_object"] is True
    assert data["database_revision"] == 42
    assert data["device"]["vendor_name"] == "Arduino"
    assert data["device"]["firmware_revision"] == "1.2"


async def test_device_that_answers_nothing_is_offline() -> None:
    from custom_components.bacnet_hub.client_runtime import _read_client_runtime

    app = FakeDeviceDataApp({})

    data = await _read_client_runtime(app, 7, ADDRESS)

    assert data["online"] is False
    assert data["has_device_object"] is False
    assert app.requests == [["device,7"]]
