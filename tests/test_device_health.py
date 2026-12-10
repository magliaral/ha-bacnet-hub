"""Device reachability: connectivity entity, point counters, repair issues."""

from __future__ import annotations

import errno
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from custom_components.bacnet_hub import _async_start_server
from custom_components.bacnet_hub.client_point_entities import BacnetClientPointSensor
from custom_components.bacnet_hub.const import DOMAIN, KEY_CLIENT_POINT_ENTITIES
import custom_components.bacnet_hub.device_health as health_module
from custom_components.bacnet_hub.device_health import (
    UNREACHABLE_ISSUE_SECONDS,
    BacnetDeviceConnection,
    BacnetDevicePointCount,
    async_clear_device_health,
    async_update_device_health,
    device_health,
    health_signal,
    setup_device_entities,
)
from custom_components.bacnet_hub.protocol.throttle import PeerContact

ENTRY_ID = "entry1"
ISSUE_ID = f"device_unreachable_{ENTRY_ID}_5"


class FakeThrottle:
    def __init__(self) -> None:
        self.contacts: dict[str, PeerContact | None] = {}

    def contact(self, address: Any) -> PeerContact | None:
        return self.contacts.get(str(address))


def _point(key: str = "ai_1") -> dict[str, Any]:
    return {
        "point_key": key,
        "type_slug": "ai",
        "object_type": "analog-input",
        "object_instance": 1,
        "client_instance": 5,
        "client_address": "192.0.2.10",
    }


class FakeDeviceRegistry:
    def __init__(self) -> None:
        self.client_ids = {"client_5"}

    def async_get_device_by_identifier(self, identifier: tuple[str, str], entry_id: str) -> Any:
        assert entry_id == ENTRY_ID
        return object() if identifier[1] in self.client_ids else None

    def async_get_device(self, **_kwargs: Any) -> Any:
        raise AssertionError("deprecated, removed in Home Assistant 2027.8")


@pytest.fixture
async def hass(tmp_path, monkeypatch) -> HomeAssistant:
    hass = HomeAssistant(str(tmp_path))
    await ir.async_load(hass)
    devices = FakeDeviceRegistry()
    monkeypatch.setattr(health_module.dr, "async_get", lambda hass: devices)
    hass.devices = devices  # type: ignore[attr-defined]
    throttle = FakeThrottle()
    hass.data[DOMAIN] = {
        "servers": {ENTRY_ID: SimpleNamespace(app=SimpleNamespace(throttle=throttle))},
        "client_point_cache": {ENTRY_ID: {"client_5": {"ai_1": _point()}}},
        KEY_CLIENT_POINT_ENTITIES: {
            f"sensor.p{index}": SimpleNamespace(
                _entry_id=ENTRY_ID, _client_id="client_5", update_mode=mode
            )
            for index, mode in enumerate(["cov", "cov", "poll", "none"])
        }
        | {"sensor.other": SimpleNamespace(_entry_id="other", _client_id="client_5", update_mode="cov")},
    }
    hass.throttle = throttle  # type: ignore[attr-defined]
    yield hass
    await hass.async_stop(force=True)


def _contact(
    hass: HomeAssistant,
    heard_ago: float | None,
    unanswered_for: float | None,
    unanswered_requests: int | None = None,
) -> None:
    if unanswered_requests is None:
        unanswered_requests = 0 if unanswered_for is None else 2
    hass.throttle.contacts["192.0.2.10"] = PeerContact(  # type: ignore[attr-defined]
        heard_ago, unanswered_for, unanswered_requests
    )


def _issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)


async def test_device_without_requests_yet_is_unknown(hass) -> None:
    async_update_device_health(hass, ENTRY_ID)
    health = device_health(hass, ENTRY_ID, "client_5")
    assert health is not None
    assert (health.connected, health.cov_points, health.polled_points) == (None, 2, 1)
    assert _issue(hass) is None


async def test_device_that_answers_is_connected(hass) -> None:
    _contact(hass, 5.0, None)
    async_update_device_health(hass, ENTRY_ID)
    assert device_health(hass, ENTRY_ID, "client_5").connected is True


async def test_one_lost_answer_does_not_disconnect(hass) -> None:
    _contact(hass, 50.0, 30.0)
    async_update_device_health(hass, ENTRY_ID)
    assert device_health(hass, ENTRY_ID, "client_5").connected is True


async def test_a_single_unanswered_request_never_disconnects(hass) -> None:
    """The hub may not ask a quiet COV device again for many minutes."""
    _contact(hass, UNREACHABLE_ISSUE_SECONDS + 60.0, UNREACHABLE_ISSUE_SECONDS, 1)
    async_update_device_health(hass, ENTRY_ID)
    assert device_health(hass, ENTRY_ID, "client_5").connected is True
    assert _issue(hass) is None


async def test_a_device_without_registry_entry_gets_no_issue(hass) -> None:
    _contact(hass, None, UNREACHABLE_ISSUE_SECONDS)
    async_update_device_health(hass, ENTRY_ID)
    assert _issue(hass) is not None

    hass.devices.client_ids.clear()  # the user deleted the device
    async_update_device_health(hass, ENTRY_ID)
    assert _issue(hass) is None
    assert device_health(hass, ENTRY_ID, "client_5") is None


async def test_a_device_whose_points_all_went_away_loses_its_issue(hass) -> None:
    signals: list[None] = []
    async_dispatcher_connect(
        hass, health_signal(ENTRY_ID, "client_5"), callback(lambda: signals.append(None))
    )
    _contact(hass, None, UNREACHABLE_ISSUE_SECONDS)
    async_update_device_health(hass, ENTRY_ID)
    assert _issue(hass) is not None

    hass.data[DOMAIN]["client_point_cache"][ENTRY_ID]["client_5"].clear()
    async_update_device_health(hass, ENTRY_ID)
    assert _issue(hass) is None
    assert device_health(hass, ENTRY_ID, "client_5") is None
    assert len(signals) == 2  # its entities show unknown again


async def test_unreachable_device_gets_a_repair_issue_that_goes_when_it_answers(
    hass, monkeypatch
) -> None:
    signals: list[None] = []

    @callback
    def _on_health() -> None:
        signals.append(None)

    async_dispatcher_connect(hass, health_signal(ENTRY_ID, "client_5"), _on_health)
    # 0.1 s past a full second: the two checks below round to different
    # seconds unless the earlier contact time is kept.
    start = dt_util.utcnow().replace(microsecond=100000)
    now = [start]
    monkeypatch.setattr(dt_util, "utcnow", lambda: now[0])

    _contact(hass, 120.3, 90.0)
    async_update_device_health(hass, ENTRY_ID)
    health = device_health(hass, ENTRY_ID, "client_5")
    assert health.connected is False
    assert health.last_contact == (start - timedelta(seconds=120.3)).replace(microsecond=0)
    assert _issue(hass) is None
    assert len(signals) == 1

    now[0] = start + timedelta(seconds=UNREACHABLE_ISSUE_SECONDS - 90.0 + 0.9)
    _contact(hass, UNREACHABLE_ISSUE_SECONDS + 30.0 + 0.9, UNREACHABLE_ISSUE_SECONDS + 0.9)
    async_update_device_health(hass, ENTRY_ID)
    # Nothing new arrived: the last contact and therefore the state stay.
    assert device_health(hass, ENTRY_ID, "client_5") == health
    assert len(signals) == 1
    issue = _issue(hass)
    assert issue is not None and issue.active
    assert issue.translation_key == "device_unreachable"
    assert issue.translation_placeholders == {"device": "BACnet Client 5", "instance": "5"}
    assert not issue.is_persistent

    _contact(hass, 0.0, None)
    async_update_device_health(hass, ENTRY_ID)
    health = device_health(hass, ENTRY_ID, "client_5")
    assert (health.connected, health.last_contact) == (True, None)
    assert _issue(hass) is None
    assert len(signals) == 2


async def test_a_later_contact_replaces_the_shown_one(hass) -> None:
    _contact(hass, 600.0, 500.0)
    async_update_device_health(hass, ENTRY_ID)
    first = device_health(hass, ENTRY_ID, "client_5").last_contact
    # The device answered in between and went silent again.
    _contact(hass, 200.0, 100.0)
    async_update_device_health(hass, ENTRY_ID)
    assert device_health(hass, ENTRY_ID, "client_5").last_contact - first > timedelta(seconds=390)


async def test_unloading_the_entry_withdraws_its_issues(hass) -> None:
    _contact(hass, None, UNREACHABLE_ISSUE_SECONDS)
    async_update_device_health(hass, ENTRY_ID)
    assert _issue(hass) is not None
    ir.async_create_issue(
        hass, DOMAIN, "device_unreachable_other_5", is_fixable=False,
        severity=ir.IssueSeverity.WARNING, translation_key="device_unreachable",
    )

    async_clear_device_health(hass, ENTRY_ID)

    assert _issue(hass) is None
    assert device_health(hass, ENTRY_ID, "client_5") is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_unreachable_other_5") is not None


async def test_device_entities_follow_the_health(hass) -> None:
    connection = BacnetDeviceConnection(hass, ENTRY_ID, "client_5", 5)
    cov = BacnetDevicePointCount(hass, ENTRY_ID, "client_5", 5, "cov_subscriptions")
    polled = BacnetDevicePointCount(hass, ENTRY_ID, "client_5", 5, "polled_points")
    assert connection.entity_id == "binary_sensor.bacnet_doi_5_connection"
    assert cov.entity_id == "sensor.bacnet_doi_5_cov_subscriptions"
    assert polled.entity_id == "sensor.bacnet_doi_5_polled_points"
    assert not cov.entity_registry_enabled_default and connection.entity_registry_enabled_default
    assert "last_contact" in connection._unrecorded_attributes

    _contact(hass, 120.0, 90.0)
    async_update_device_health(hass, ENTRY_ID)
    for entity in (connection, cov, polled):
        entity._apply(device_health(hass, ENTRY_ID, "client_5"))
    assert connection.is_on is False
    assert set(connection.extra_state_attributes) == {"last_contact"}
    assert (cov.native_value, polled.native_value) == (2, 1)

    _contact(hass, 1.0, None)
    async_update_device_health(hass, ENTRY_ID)
    connection._apply(device_health(hass, ENTRY_ID, "client_5"))
    assert connection.is_on is True
    assert connection.extra_state_attributes == {}


async def test_a_new_device_entity_checks_the_device_at_once(hass) -> None:
    _contact(hass, 3.0, None)
    connection = BacnetDeviceConnection(hass, ENTRY_ID, "client_5", 5)
    await connection.async_added_to_hass()
    assert connection.is_on is True
    first = device_health(hass, ENTRY_ID, "client_5")

    # Later entities of the device reuse the result until the next tick.
    _contact(hass, 120.0, 90.0)
    polled = BacnetDevicePointCount(hass, ENTRY_ID, "client_5", 5, "polled_points")
    await polled.async_added_to_hass()
    assert device_health(hass, ENTRY_ID, "client_5") is first
    assert polled.native_value == 1


async def test_device_entities_are_added_once_per_device_with_points(hass) -> None:
    added: list[Any] = []
    entry = SimpleNamespace(entry_id=ENTRY_ID, async_on_unload=lambda func: None)
    setup_device_entities(
        hass, entry, added.extend, lambda client_id, instance: [(client_id, instance)]
    )
    hass.data[DOMAIN]["client_point_cache"][ENTRY_ID]["client_7"] = {}
    setup_device_entities(
        hass, entry, added.extend, lambda client_id, instance: [(client_id, instance)]
    )
    assert added == [("client_5", 5), ("client_5", 5)]


async def test_update_mode_attribute_follows_the_subscription(hass, monkeypatch) -> None:
    sensor = BacnetClientPointSensor(hass, ENTRY_ID, "client_5", 5, "ai_1")
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sensor, "async_write_ha_state", lambda: written.append(dict(sensor.extra_state_attributes))
    )
    assert "update_mode" in sensor._unrecorded_attributes
    sensor._handle_points_update()
    assert written[-1]["update_mode"] == "none"

    async def _subscribed() -> None:
        sensor._cov_registered = True

    monkeypatch.setattr(sensor, "_async_subscribe_cov", _subscribed)
    sensor.platform = SimpleNamespace()
    await sensor._async_register_cov()
    assert written[-1]["update_mode"] == "cov"
    count = len(written)
    await sensor._async_register_cov()
    assert len(written) == count  # unchanged mode, no extra state write


async def test_port_in_use_raises_not_ready_and_an_issue_until_the_server_starts(hass) -> None:
    class Server:
        udp_port = 47808

        def __init__(self) -> None:
            self.error: OSError | None = OSError(errno.EADDRINUSE, "Address already in use")

        async def start(self) -> None:
            if self.error is not None:
                raise self.error

    server = Server()
    with pytest.raises(ConfigEntryNotReady):
        await _async_start_server(hass, ENTRY_ID, server)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"port_in_use_{ENTRY_ID}")
    assert issue is not None
    assert (issue.translation_key, issue.translation_placeholders) == ("port_in_use", {"port": "47808"})

    server.error = None
    await _async_start_server(hass, ENTRY_ID, server)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"port_in_use_{ENTRY_ID}") is None


async def test_a_server_that_failed_after_binding_is_stopped(hass) -> None:
    class Server:
        udp_port = 47808
        app = None
        stopped = False

        async def start(self) -> None:
            self.app = object()
            raise RuntimeError("publisher failed")

        async def stop(self) -> None:
            self.stopped = True
            self.app = None

    server = Server()
    with pytest.raises(RuntimeError):
        await _async_start_server(hass, ENTRY_ID, server)
    assert server.stopped
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"port_in_use_{ENTRY_ID}") is None


async def test_removing_the_entry_withdraws_its_issues(hass, monkeypatch) -> None:
    import custom_components.bacnet_hub as init_module

    monkeypatch.setattr(init_module, "_hard_cleanup_entry_registries", lambda hass, entry_id: (0, 0))
    hass.data[DOMAIN].update({"published": {}, "client_iam_cache": {}})
    for issue_id in (f"port_in_use_{ENTRY_ID}", ISSUE_ID):
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.ERROR, translation_key="port_in_use",
        )

    await init_module.async_remove_entry(hass, SimpleNamespace(entry_id=ENTRY_ID))

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"port_in_use_{ENTRY_ID}") is None
    assert _issue(hass) is None


async def test_other_start_errors_pass_unchanged(hass) -> None:
    class Server:
        udp_port = 47808

        async def start(self) -> None:
            raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")

    with pytest.raises(OSError) as raised:
        await _async_start_server(hass, ENTRY_ID, Server())
    assert raised.value.errno == errno.EADDRNOTAVAIL
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"port_in_use_{ENTRY_ID}") is None
