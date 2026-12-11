"""Diagnostics download: network mode, throttle counters per device, point state, no addresses."""

from __future__ import annotations

import json
from types import SimpleNamespace

from bacpypes3.pdu import Address

import custom_components.bacnet_hub.client_updates as updates_module
from custom_components.bacnet_hub.alarms import KEY_ALARM_MONITOR
from custom_components.bacnet_hub.client_runtime import _client_cov_unsupported
from custom_components.bacnet_hub.client_updates import KEY_CLIENT_UPDATES, ClientPointUpdates
from custom_components.bacnet_hub.const import DOMAIN, KEY_CLIENT_POINT_ENTITIES
from custom_components.bacnet_hub.diagnostics import async_get_config_entry_diagnostics
from custom_components.bacnet_hub.metadata import KEY_METADATA_SYNC
from custom_components.bacnet_hub.protocol.errors import FailureKind
from custom_components.bacnet_hub.protocol.poller import CONTROL_POLL_SECONDS, POLL_SECONDS, Stream
from custom_components.bacnet_hub.protocol.reads import DeviceReader
from custom_components.bacnet_hub.protocol.throttle import PeerStats

DEVICE = "192.0.2.10"
SUBSCRIBER = "192.0.2.99"


class FakeThrottle:
    def snapshot(self):
        counters = {"queued": 0, "in_flight": 1, "silent": False, **vars(PeerStats(sent=7))}
        return {Address(DEVICE): counters, Address(SUBSCRIBER): dict(counters)}


async def _no_subscribe() -> None:
    return None


async def test_diagnostics_name_devices_by_instance_and_leave_out_addresses(monkeypatch) -> None:
    monkeypatch.setattr(updates_module, "async_call_later", lambda *a, **k: lambda: None)
    entity = SimpleNamespace(
        _entry_id="entry1",
        _client_id="client_5",
        _point_key="bo_2",
        _cov_registered=True,
        update_mode="cov",
        _cov_context=SimpleNamespace(issue_confirmed_notifications=True),
        _cov_property_active={"priorityArray"},
        _cov_retry_delay_seconds=10.0,
    )
    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "servers": {
                    "entry1": SimpleNamespace(
                        app=SimpleNamespace(throttle=FakeThrottle(), device_readers={}),
                        network_snapshot=lambda: {"mode": "local"},
                    )
                },
                "client_point_cache": {
                    "entry1": {
                        "client_5": {
                            "bo_2": {
                                "point_key": "bo_2", "type_slug": "bo", "client_address": DEVICE,
                                "has_priority_array": True,
                                "_overrides": {"platform": "binary_sensor", "cov": False},
                            },
                            "ai_1": {
                                "point_key": "ai_1", "type_slug": "ai", "client_address": DEVICE,
                                "_cov_unavailable": True, "_cov_unavailable_reason": "cov_register_failed",
                            },
                        }
                    }
                },
                KEY_CLIENT_POINT_ENTITIES: {"switch.bacnet_doi_5_bo_2": entity},
                "client_diag_cache": {"entry1": {"client_5": {"object_list_size": 42}}},
                KEY_METADATA_SYNC: {
                    "entry1": SimpleNamespace(snapshot=lambda client_id: {"runs": 3, "device": client_id})
                },
                KEY_ALARM_MONITOR: {
                    "entry1": SimpleNamespace(snapshot=lambda client_id: {"active": 2, "device": client_id})
                },
            }
        }
    )
    _client_cov_unsupported(hass, "entry1", "client_5").add("binary-output:priorityArray")
    app = hass.data[DOMAIN]["servers"]["entry1"].app
    app.device_readers[Address(DEVICE)] = DeviceReader(app, Address(DEVICE))
    updates = ClientPointUpdates(hass, "entry1", "client_5", 5)
    hass.data[DOMAIN][KEY_CLIENT_UPDATES] = {"entry1": {"client_5": updates}}
    for key, objid in (("bo_2", "binary-output,2"), ("ai_1", "analog-input,1")):
        updates.register(key, objid.split(",")[0], _no_subscribe)
        updates.poll(key, objid, {Stream.VALUE: CONTROL_POLL_SECONDS})
    updates.cov_result("ai_1", FailureKind.CAPACITY)
    updates.poll("ai_1", "analog-input,1", {Stream.VALUE: POLL_SECONDS})

    result = await async_get_config_entry_diagnostics(hass, SimpleNamespace(entry_id="entry1"))

    assert result["network"] == {"mode": "local"}
    assert set(result["throttle"]) == {"client_5", "other_1"}
    assert result["throttle"]["client_5"]["sent"] == 7
    device = result["devices"]["client_5"]
    assert device["object_list_size"] == 42
    assert device["declined_property_subscriptions"] == ["binary-output:priorityArray"]
    assert device["reader"] == {
        "rpm": True,
        "rpm_retry_in_seconds": 0,
        "rpm_timeouts": 0,
        "objects_per_request": {},
        "quarantined_objects": 0,
    }
    assert device["poller"]["points"] == 2
    assert device["poller"]["streams"] == {"value_300s": 1, "value_900s": 1}
    assert device["poller"]["cov_declined"] == {"no resources": 1}
    assert device["metadata"] == {"runs": 3, "device": "client_5"}
    assert device["alarms"] == {"active": 2, "device": "client_5"}
    assert device["points"]["bo_2"]["platform"] == "binary_sensor"
    assert device["points"]["bo_2"]["settings"] == {"platform": "binary_sensor", "cov": False}
    assert device["points"]["bo_2"]["update_mode"] == "cov"
    assert device["points"]["bo_2"]["poll_seconds"] == CONTROL_POLL_SECONDS
    assert device["points"]["bo_2"]["cov"] == {
        "subscribed": True,
        "confirmed_notifications": True,
        "property_subscriptions": ["priorityArray"],
        "priority_polled": False,
        "retry_delay_seconds": 10.0,
    }
    assert device["points"]["ai_1"] == {
        "platform": "sensor",
        "available": False,
        "unavailable_reason": "cov_register_failed",
        "missing": False,
        "entity_loaded": False,
        "update_mode": "poll",
        "poll_seconds": POLL_SECONDS,
        "cov": None,
    }
    text = json.dumps(result)
    assert DEVICE not in text and SUBSCRIBER not in text
