"""Plain-value views of BACnet property values (protocol/values.py)."""

from __future__ import annotations

from bacpypes3.basetypes import (
    BinaryPV,
    DeviceStatus,
    ObjectPropertyReference,
    PriorityArray,
    PriorityValue,
    StatusFlags,
)
from bacpypes3.constructeddata import Any as AnyValue
from bacpypes3.constructeddata import Choice, Sequence
from bacpypes3.primitivedata import (
    CharacterString,
    Null,
    ObjectIdentifier,
    OctetString,
    Real,
    Unsigned,
)

from custom_components.bacnet_hub.protocol.values import (
    ipv4_text,
    json_value,
    mac_colon_text,
    mac_from_ip_port,
    mac_hex,
    parse_device_status,
    parse_priority_array,
    parse_status_flag_names,
    parse_status_flags,
)


def test_status_flag_names_and_flags() -> None:
    assert parse_status_flag_names(StatusFlags([0, 1, 0, 1])) == ["fault", "out-of-service"]
    assert parse_status_flag_names(StatusFlags([1, 0, 1, 0])) == ["in-alarm", "overridden"]
    assert parse_status_flag_names(StatusFlags([0, 0, 0, 0])) == []
    assert parse_status_flag_names("in-alarm") == ["in-alarm"]
    assert parse_status_flag_names(["fault"]) == ["fault"]
    assert parse_status_flag_names(None) is None
    assert parse_status_flags([]) == {
        "in_alarm": False, "fault": False, "overridden": False, "out_of_service": False,
    }
    assert parse_status_flags("in-alarm;overridden;out-of-service") == {
        "in_alarm": True, "fault": False, "overridden": True, "out_of_service": True,
    }
    assert parse_status_flags(StatusFlags([0, 1, 0, 0]))["fault"] is True
    assert list(parse_status_flags([])) == ["in_alarm", "fault", "overridden", "out_of_service"]
    assert parse_status_flags(None) is None


def test_priority_array() -> None:
    raw = [PriorityValue(null=()), PriorityValue(real=21.5), PriorityValue(unsigned=3)]
    normalized = parse_priority_array(raw)
    assert normalized is not None
    assert len(normalized) == 16
    assert normalized[0] is None
    assert normalized[1] == 21.5
    assert isinstance(normalized[1], float)
    assert normalized[2] == 3
    assert normalized[3:] == [None] * 13

    # Missing priorityArray stays None (drives has_priority_array).
    assert parse_priority_array(None) is None
    # Plain scalars pass through; short arrays are padded to 16 slots.
    assert parse_priority_array([None, 1.0])[:3] == [None, 1.0, None]
    assert len(parse_priority_array([])) == 16


def test_device_status() -> None:
    assert parse_device_status(DeviceStatus("operational")) == (0, "operational")
    assert parse_device_status(DeviceStatus(1)) == (1, "operational_read_only")
    assert parse_device_status(4) == (4, "non_operational")
    assert parse_device_status("non-operational") == (4, "non_operational")
    assert parse_device_status("download_in_progress") == (3, "download_in_progress")
    assert parse_device_status("5") == (5, "backup_in_progress")
    assert parse_device_status("operationalReadOnly") == (1, "operational_read_only")
    assert parse_device_status("OPERATIONAL") == (0, "operational")
    assert parse_device_status("DeviceStatus.non_operational") == (4, "non_operational")
    # Vendor and unknown states carry no label.
    assert parse_device_status(9) == (None, None)
    assert parse_device_status("nonsense") == (None, None)
    assert parse_device_status("") == (None, None)
    assert parse_device_status(None) == (None, None)


def test_addresses() -> None:
    assert ipv4_text(OctetString(b"\xc0\xa8\x01\x02")) == "192.168.1.2"
    assert ipv4_text("10.0.0.7") == "10.0.0.7"
    assert ipv4_text("999.1.1.1") is None
    assert ipv4_text("192.168.001.010") == "192.168.1.10"
    assert ipv4_text("1.2.3") is None
    assert ipv4_text(b"\x01\x02") is None
    assert ipv4_text(4) is None
    assert ipv4_text(None) is None

    assert mac_from_ip_port("192.168.1.2", 47808) == "C0A80102BAC0"
    assert mac_from_ip_port("192.168.1.2", 70000) is None
    assert mac_from_ip_port("192.168.001.010", 47808) == "C0A8010ABAC0"
    assert mac_from_ip_port("host", 47808) is None
    assert mac_from_ip_port("192.168.1.2", None) is None

    assert mac_hex(OctetString(b"\xc0\xa8\x01\x02\xba\xc0")) == "C0A80102BAC0"
    assert mac_hex("c0:a8:01:02:ba:c0") == "C0A80102BAC0"
    assert mac_hex("12:34") is None
    assert mac_colon_text("C0A80102BAC0") == "C0:A8:01:02:BA:C0"
    assert mac_colon_text(None) is None


def test_read_values_as_json_data() -> None:
    assert json_value(None) is None
    assert json_value(Null(())) is None
    assert json_value(Real(21.5)) == 21.5
    assert json_value(Unsigned(3)) == 3
    assert json_value(CharacterString("Aus")) == "Aus"
    assert json_value(BinaryPV("active")) == "active"
    assert json_value(StatusFlags([0, 1, 0, 0])) == ["fault"]
    assert json_value(ObjectIdentifier("analog-value,1")) == "analog-value,1"
    slots = [PriorityValue(null=())] * 16
    slots[7] = PriorityValue(real=21.5)
    assert json_value(PriorityArray(slots)) == [None] * 7 + [21.5] + [None] * 8
    reference = ObjectPropertyReference(
        objectIdentifier=ObjectIdentifier("analog-value,1"), propertyIdentifier="presentValue"
    )
    assert json_value(reference) == {
        "objectIdentifier": "analog-value,1",
        "propertyIdentifier": "present-value",
    }
    assert json_value(AnyValue(Real(1.5))) == [{"real": "3fc00000"}]


def test_sequences_and_choices_name_their_elements() -> None:
    # json_value walks _elements, as bacpypes3's own JSON helpers do.
    assert issubclass(Choice, Sequence)
    assert list(PriorityValue._elements)[:2] == ["null", "real"]
    assert list(ObjectPropertyReference._elements) == [
        "objectIdentifier",
        "propertyIdentifier",
        "propertyArrayIndex",
    ]
