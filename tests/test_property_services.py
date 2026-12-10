"""bacnet_hub.read_property / write_property, user permissions and the
life-safety priorities of the point services."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import voluptuous as vol
from bacpypes3.apdu import AbortPDU, AbortReason, Error
from bacpypes3.app import Application
from bacpypes3.errors import DecodingError
from bacpypes3.basetypes import PriorityArray, PriorityValue
from bacpypes3.primitivedata import CharacterString, Null, Real
from bacpypes3.vendor import get_vendor_info
from homeassistant.auth import models as auth_models
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.auth.permissions import system_policies
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import device_registry as dr

import custom_components.bacnet_hub.services as services_module
from custom_components.bacnet_hub.const import DOMAIN, KEY_CLIENT_POINT_ENTITIES
from custom_components.bacnet_hub.protocol import throttle as throttle_module
from custom_components.bacnet_hub.protocol.throttle import PeerSilentError, RequestClass
from custom_components.bacnet_hub.services import (
    SERVICE_READ_PROPERTY_SCHEMA,
    SERVICE_RELEASE_SCHEMA,
    SERVICE_WRITE_PROPERTY_SCHEMA,
    async_setup_services,
)

ADDRESS = "192.0.2.10"


class FakeApp:
    """read_property/write_property with bacpypes3 0.1.1's signatures; object
    and property references are parsed by bacpypes3 itself."""

    parse_object_identifier = Application.parse_object_identifier
    parse_property_reference = Application.parse_property_reference

    def __init__(self, read_result: Any = None, error: BaseException | None = None) -> None:
        self.read_result = read_result
        self.error = error
        self.reads: list[tuple[Any, ...]] = []
        self.writes: list[tuple[Any, ...]] = []
        self.read_classes: list[RequestClass | None] = []

    async def get_vendor_info(self, **_kwargs: Any) -> Any:
        return get_vendor_info(0)

    async def read_property(self, address: Any, objid: Any, prop: Any, array_index: Any = None) -> Any:
        self.read_classes.append(throttle_module._marked_class.get())
        self.reads.append((address, str(objid), str(prop), array_index))
        if self.error is not None:
            raise self.error
        return self.read_result

    async def write_property(
        self, address: Any, objid: Any, prop: Any, value: Any, array_index: Any = None, priority: Any = None
    ) -> None:
        self.writes.append((address, str(objid), str(prop), value, array_index, priority))
        if self.error is not None:
            raise self.error


class FakePoint:
    """The parts of a point entity the services use."""

    def __init__(self, entity_id: str, object_type: str, instance: int, app: FakeApp) -> None:
        self.entity_id = entity_id
        self._entry_id = "entry1"
        self._client_id = "client_5"
        self._point = {"object_type": object_type, "object_instance": instance}
        self._app = app
        self.readbacks = 0

    def _get_point(self) -> dict[str, Any]:
        return dict(self._point)

    def _resolve_write_target(self, point: dict[str, Any]) -> tuple[Any, str, str, int]:
        return self._app, ADDRESS, point["object_type"], int(point["object_instance"])

    def schedule_readback(self) -> None:
        self.readbacks += 1

    async def async_release(self, priority: int) -> None:
        self.released = priority


def _user(group_id: str, policy: dict[str, Any]) -> auth_models.User:
    return auth_models.User(
        name=group_id,
        is_owner=False,
        is_active=True,
        system_generated=False,
        groups=[auth_models.Group(id=group_id, name=group_id, policy=policy)],
        # Only consulted for device- or area-based policies.
        perm_lookup=None,
    )


USERS = {
    "admin": _user(GROUP_ID_ADMIN, system_policies.ADMIN_POLICY),
    "user": _user(GROUP_ID_USER, system_policies.USER_POLICY),
    "reader": _user(GROUP_ID_READ_ONLY, system_policies.READ_ONLY_POLICY),
    # May control number.av_1 only.
    "av_only": _user("custom", {"entities": {"entity_ids": {"number.av_1": True}}}),
}


class FakeDeviceRegistry:
    def __init__(self) -> None:
        self.devices = {
            "dev_client": SimpleNamespace(
                identifiers={(DOMAIN, "client_5")},
                config_entries={"entry1"},
                name="OPTA",
                name_by_user=None,
            ),
            "dev_hub": SimpleNamespace(
                identifiers={(DOMAIN, "entry1")}, config_entries={"entry1"}, name="Hub", name_by_user=None
            ),
        }

    def async_get(self, device_id: str) -> Any:
        return self.devices.get(device_id)


@pytest.fixture
async def hass(tmp_path, monkeypatch) -> HomeAssistant:
    hass = HomeAssistant(str(tmp_path))

    async def _get_user(user_id: str) -> auth_models.User | None:
        return USERS.get(user_id)

    hass.auth = SimpleNamespace(async_get_user=_get_user)  # type: ignore[assignment]
    app = FakeApp()
    hass.data[DOMAIN] = {
        "servers": {"entry1": SimpleNamespace(app=app)},
        "client_point_cache": {"entry1": {"client_5": {"av_1": {"client_address": ADDRESS}}}},
        KEY_CLIENT_POINT_ENTITIES: {
            "number.av_1": FakePoint("number.av_1", "analog-value", 1, app),
            "select.mo_3": FakePoint("select.mo_3", "multi-state-output", 3, app),
        },
    }
    hass.app = app  # type: ignore[attr-defined]
    real_device_registry = dr.async_get
    devices = FakeDeviceRegistry()
    monkeypatch.setattr(
        services_module.dr, "async_get", lambda h: devices if h is hass else real_device_registry(h)
    )
    async_setup_services(hass)
    yield hass
    await hass.async_stop(force=True)


async def _call(hass: HomeAssistant, service: str, data: dict[str, Any], user: str | None = None) -> Any:
    response = service == "read_property"
    return await hass.services.async_call(
        DOMAIN,
        service,
        data,
        blocking=True,
        return_response=response,
        context=Context(user_id=user),
    )


# --- schemas ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"device": "dev_client"},
        {"object": "analog-value,1"},
        {"entity_id": "number.av_1", "device": "dev_client", "object": "analog-value,1"},
    ],
)
def test_property_services_need_points_or_a_device_object(data: dict[str, Any]) -> None:
    with pytest.raises(vol.Invalid):
        SERVICE_READ_PROPERTY_SCHEMA(data)


def test_property_defaults_to_the_present_value() -> None:
    assert SERVICE_READ_PROPERTY_SCHEMA({"entity_id": "number.av_1"})["property"] == "presentValue"


@pytest.mark.parametrize(("priority", "valid"), [(1, False), (2, False), (3, True), (16, True), (17, False)])
def test_life_safety_priorities_are_refused(priority: int, valid: bool) -> None:
    for schema, data in (
        (SERVICE_WRITE_PROPERTY_SCHEMA, {"entity_id": "number.av_1", "value": 1}),
        (SERVICE_RELEASE_SCHEMA, {"entity_id": "number.av_1"}),
    ):
        if valid:
            assert schema({**data, "priority": priority})["priority"] == priority
        else:
            with pytest.raises(vol.Invalid):
                schema({**data, "priority": priority})


# --- read_property ------------------------------------------------------------------


async def test_read_property_of_a_point_returns_json(hass) -> None:
    hass.app.read_result = PriorityArray(
        [PriorityValue(null=())] * 7 + [PriorityValue(real=21.5)] + [PriorityValue(null=())] * 8
    )
    result = await _call(hass, "read_property", {"entity_id": "number.av_1", "property": "priorityArray"})
    assert result == {"value": [None] * 7 + [21.5] + [None] * 8}
    assert hass.app.reads == [(ADDRESS, "analog-value,1", "priority-array", None)]
    # A user's read does not wait behind polling and imports.
    assert hass.app.read_classes == [RequestClass.INTERACTIVE]


async def test_read_property_takes_the_index_in_the_property_or_apart(hass) -> None:
    hass.app.read_result = Real(21.5)
    await _call(hass, "read_property", {"entity_id": "number.av_1", "property": "priorityArray[8]"})
    await _call(hass, "read_property", {"entity_id": "number.av_1", "property": "priorityArray", "array_index": 8})
    assert [read[3] for read in hass.app.reads] == [8, 8]
    with pytest.raises(ServiceValidationError):
        await _call(
            hass, "read_property", {"entity_id": "number.av_1", "property": "priorityArray[8]", "array_index": 7}
        )


async def test_read_property_reads_one_point(hass) -> None:
    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_property", {"entity_id": ["number.av_1", "select.mo_3"]})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_property", {"entity_id": "number.av_1", "property": "noSuchProperty"})
    assert hass.app.reads == []


async def test_read_property_of_any_device_object(hass) -> None:
    hass.app.read_result = CharacterString("Lüftung")
    result = await _call(
        hass,
        "read_property",
        {"device": "dev_client", "object": "multi-state-value:7", "property": "description"},
        user="admin",
    )
    assert result == {"value": "Lüftung"}
    assert hass.app.reads == [(ADDRESS, "multi-state-value,7", "description", None)]


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"device": "dev_hub", "object": "analog-value,1"}, ServiceValidationError),
        ({"device": "unknown", "object": "analog-value,1"}, ServiceValidationError),
        ({"device": "dev_client", "object": "no-such-type,1"}, ServiceValidationError),
    ],
)
async def test_read_property_needs_a_client_device_and_object(hass, data, error) -> None:
    with pytest.raises(error):
        await _call(hass, "read_property", data)


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (Error(service_choice=12, errorClass="property", errorCode="unknownProperty"), "read_rejected"),
        (AbortPDU(False, 1, AbortReason.noResponse), "read_no_answer"),
        (PeerSilentError("silent"), "read_no_answer"),
    ],
)
async def test_read_property_reports_the_device_failure(hass, error, key) -> None:
    hass.app.error = error
    with pytest.raises(HomeAssistantError) as raised:
        await _call(hass, "read_property", {"entity_id": "number.av_1"})
    assert raised.value.translation_key == key


async def test_read_property_reports_an_undecodable_answer(hass) -> None:
    hass.app.read_result = "-no property type-"
    with pytest.raises(HomeAssistantError) as raised:
        await _call(hass, "read_property", {"entity_id": "number.av_1"})
    assert raised.value.translation_key == "read_not_decodable"
    # An answer that does not fit the property's datatype.
    hass.app.error = DecodingError("unexpected tag 21.5")
    with pytest.raises(HomeAssistantError) as raised:
        await _call(hass, "read_property", {"entity_id": "number.av_1"})
    assert raised.value.translation_key == "read_not_decodable"
    assert "21.5" not in str(raised.value)


# --- write_property ------------------------------------------------------------------


async def test_write_property_writes_each_point_once_and_reads_it_back(hass) -> None:
    await _call(
        hass,
        "write_property",
        {"entity_id": ["number.av_1", "select.mo_3"], "property": "relinquishDefault", "value": 2},
    )
    assert hass.app.writes == [
        (ADDRESS, "analog-value,1", "relinquish-default", 2, None, None),
        (ADDRESS, "multi-state-output,3", "relinquish-default", 2, None, None),
    ]
    points = hass.data[DOMAIN][KEY_CLIENT_POINT_ENTITIES]
    assert points["number.av_1"].readbacks == points["select.mo_3"].readbacks == 1


async def test_write_property_with_null_and_priority_releases(hass) -> None:
    await _call(hass, "write_property", {"entity_id": "number.av_1", "value": None, "priority": 8})
    (_, _, prop, value, index, priority) = hass.app.writes[0]
    assert (prop, index, priority) == ("present-value", None, 8)
    assert isinstance(value, Null)


async def test_write_property_is_never_repeated(hass) -> None:
    hass.app.error = AbortPDU(False, 1, AbortReason.noResponse)
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await _call(hass, "write_property", {"entity_id": "number.av_1", "value": 21.5, "priority": 8})
    assert len(hass.app.writes) == 1


async def test_write_property_of_a_device_object_reads_its_point_back(hass) -> None:
    await _call(
        hass,
        "write_property",
        {"device": "dev_client", "object": "multi-state-output:3", "property": "stateText", "array_index": 2, "value": "Hand"},
    )
    assert hass.app.writes == [(ADDRESS, "multi-state-output,3", "state-text", "Hand", 2, None)]
    assert hass.data[DOMAIN][KEY_CLIENT_POINT_ENTITIES]["select.mo_3"].readbacks == 1


@pytest.mark.parametrize(
    "data",
    [
        {"property": "priorityArray[1]", "value": None, "priority": 8},
        {"property": "priorityArray", "array_index": 2, "value": 0},
        {"property": "priorityArray[8]", "value": 21},
        {"property": "87", "value": None},
    ],
)
async def test_write_property_never_writes_the_priority_array(hass, data) -> None:
    # Slots 1 and 2 belong to life safety; commands go to presentValue.
    with pytest.raises(ServiceValidationError, match="priorityArray"):
        await _call(hass, "write_property", {"entity_id": "number.av_1", **data})
    with pytest.raises(ServiceValidationError, match="priorityArray"):
        await _call(hass, "write_property", {"device": "dev_client", "object": "analog-value,1", **data})
    assert hass.app.writes == []


# --- permissions ----------------------------------------------------------------------


async def test_users_need_control_permission_to_write(hass) -> None:
    for service, data in (
        ("write_property", {"entity_id": "number.av_1", "value": 1}),
        ("set_present_value", {"entity_id": "number.av_1", "value": 1}),
        ("set_out_of_service", {"entity_id": "number.av_1", "out_of_service": True}),
        ("release", {"entity_id": "number.av_1"}),
    ):
        with pytest.raises(Unauthorized):
            await _call(hass, service, data, user="reader")
    assert hass.app.writes == []
    # Users with the default permissions and automations write as before.
    await _call(hass, "write_property", {"entity_id": "number.av_1", "value": 1}, user="user")
    await _call(hass, "write_property", {"entity_id": "number.av_1", "value": 2})
    assert len(hass.app.writes) == 2


async def test_entities_of_a_targeted_area_are_left_out_without_permission(hass, monkeypatch) -> None:
    from homeassistant.helpers import target as target_helper

    monkeypatch.setattr(
        services_module.target_helper,
        "async_extract_referenced_entity_ids",
        lambda h, selection: target_helper.SelectedEntities(
            # The area holds a device's diagnostics and other integrations'
            # entities as well; only the points are written.
            indirectly_referenced={
                "number.av_1",
                "select.mo_3",
                "binary_sensor.bacnet_doi_5_connection",
                "light.kitchen",
            }
        ),
    )
    await _call(hass, "write_property", {"area_id": "plant", "value": 1}, user="av_only")
    assert [write[1] for write in hass.app.writes] == ["analog-value,1"]
    await _call(hass, "write_property", {"area_id": "plant", "value": 1})  # automation
    assert len(hass.app.writes) == 3
    assert (await _call(hass, "read_property", {"area_id": "plant"}, user="av_only")) == {"value": None}


async def test_an_unknown_user_is_refused(hass) -> None:
    with pytest.raises(UnknownUser):
        await _call(hass, "write_property", {"entity_id": "number.av_1", "value": 1}, user="gone")
    with pytest.raises(UnknownUser):
        await _call(hass, "write_property", {"device": "dev_client", "object": "analog-value,1", "value": 1}, user="gone")
    assert hass.app.writes == []


async def test_read_only_users_may_read_points(hass) -> None:
    hass.app.read_result = Real(1.0)
    assert await _call(hass, "read_property", {"entity_id": "number.av_1"}, user="reader") == {"value": 1.0}


@pytest.mark.parametrize("service", ["read_property", "write_property"])
async def test_device_objects_are_for_administrators(hass, service) -> None:
    hass.app.read_result = Real(1.0)
    data = {"device": "dev_client", "object": "analog-value,1", "value": 1}
    if service == "read_property":
        data.pop("value")
    with pytest.raises(Unauthorized):
        await _call(hass, service, data, user="user")
    await _call(hass, service, data, user="admin")
    await _call(hass, service, data)  # automation
    assert len(hass.app.reads) + len(hass.app.writes) == 2


async def test_reload_and_removing_points_are_for_administrators(hass, monkeypatch) -> None:
    import custom_components.bacnet_hub as integration

    reloads: list[str] = []

    async def _reload(entry_id: str) -> None:
        reloads.append(entry_id)

    hass.config_entries = SimpleNamespace(async_reload=_reload)  # type: ignore[assignment]
    hass.data[DOMAIN][integration.KEY_FRONTEND_REGISTERED] = True
    monkeypatch.setattr(services_module, "_remove_missing_points", lambda h: [])
    assert await integration.async_setup(hass, {})

    for service in ("reload", "remove_missing_points"):
        with pytest.raises(Unauthorized):
            await _call(hass, service, {}, user="user")
        await _call(hass, service, {}, user="admin")
        await _call(hass, service, {})  # automation
    assert reloads == ["entry1", "entry1"]
    # Data the services took so far is still accepted.
    await _call(hass, "reload", {"entry_id": "entry1"})
    await _call(hass, "remove_missing_points", {"unused": 1})
    assert reloads == ["entry1"] * 3
