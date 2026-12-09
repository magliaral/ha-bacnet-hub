"""Diagnostics download: throttle counters per device, point state, no addresses."""

from __future__ import annotations

import json
from types import SimpleNamespace

from bacpypes3.pdu import Address

from custom_components.bacnet_hub.client_runtime import _client_cov_unsupported
from custom_components.bacnet_hub.const import DOMAIN, KEY_CLIENT_POINT_ENTITIES
from custom_components.bacnet_hub.diagnostics import async_get_config_entry_diagnostics
from custom_components.bacnet_hub.protocol.throttle import PeerStats

DEVICE = "192.0.2.10"
SUBSCRIBER = "192.0.2.99"


class FakeThrottle:
    def snapshot(self):
        counters = {"queued": 0, "in_flight": 1, "silent": False, **vars(PeerStats(sent=7))}
        return {Address(DEVICE): counters, Address(SUBSCRIBER): dict(counters)}


async def test_diagnostics_name_devices_by_instance_and_leave_out_addresses() -> None:
    entity = SimpleNamespace(
        _entry_id="entry1",
        _client_id="client_5",
        _point_key="bo_2",
        _cov_registered=True,
        _cov_context=SimpleNamespace(issue_confirmed_notifications=True),
        _cov_property_active={"priorityArray"},
        _priority_poll_unsub=object(),
        _cov_covers_priority_properties=lambda: True,
        _cov_retry_delay_seconds=10.0,
    )
    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "servers": {"entry1": SimpleNamespace(app=SimpleNamespace(throttle=FakeThrottle()))},
                "client_point_cache": {
                    "entry1": {
                        "client_5": {
                            "bo_2": {
                                "point_key": "bo_2", "type_slug": "bo", "client_address": DEVICE,
                                "has_priority_array": True,
                            },
                            "ai_1": {
                                "point_key": "ai_1", "type_slug": "ai", "client_address": DEVICE,
                                "_cov_unavailable": True, "_cov_unavailable_reason": "cov_register_failed",
                            },
                        }
                    }
                },
                KEY_CLIENT_POINT_ENTITIES: {"switch.bacnet_doi_5_bo_2": entity},
            }
        }
    )
    _client_cov_unsupported(hass, "entry1", "client_5").add("binary-output:priorityArray")

    result = await async_get_config_entry_diagnostics(hass, SimpleNamespace(entry_id="entry1"))

    assert set(result["throttle"]) == {"client_5", "other_1"}
    assert result["throttle"]["client_5"]["sent"] == 7
    device = result["devices"]["client_5"]
    assert device["declined_property_subscriptions"] == ["binary-output:priorityArray"]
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
        "cov": None,
    }
    text = json.dumps(result)
    assert DEVICE not in text and SUBSCRIBER not in text
