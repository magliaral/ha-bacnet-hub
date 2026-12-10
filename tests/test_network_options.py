"""Device settings step: network mode, BBMD address and registration TTL."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import custom_components.bacnet_hub.config_flow as config_flow
from custom_components.bacnet_hub.config_flow import BacnetHubOptionsFlow

LABEL = "label_bacnet"
NEXT_STEP = {"type": "next"}


@pytest.fixture(autouse=True)
def _no_registries(monkeypatch) -> None:
    async def _address(hass) -> str:
        return "192.0.2.10/24:47808"

    async def _label(hass) -> str:
        return LABEL

    monkeypatch.setattr(config_flow, "_async_default_address", _address)
    monkeypatch.setattr(config_flow, "_async_ensure_default_label", _label)
    monkeypatch.setattr(config_flow, "label_choices", lambda hass: [(LABEL, "BACnet")])


def _flow(data: dict[str, Any] | None = None, options: dict[str, Any] | None = None):
    flow = BacnetHubOptionsFlow(SimpleNamespace(data=data or {}, options=options or {}))
    flow.hass = SimpleNamespace()

    async def _labels(user_input=None):
        return NEXT_STEP

    flow.async_step_labels = _labels
    return flow


def _defaults(result: dict[str, Any]) -> dict[str, Any]:
    defaults = {}
    for key in result["data_schema"].schema:
        suggested = (key.description or {}).get("suggested_value")
        if suggested is not None:
            defaults[str(key)] = suggested
        elif callable(getattr(key, "default", None)):
            defaults[str(key)] = key.default()
    return defaults


def _submit(**network: Any) -> dict[str, Any]:
    return {
        "instance": 8123,
        "address": "192.0.2.10/24:47808",
        "device_name": "Hub",
        "device_description": "Hub",
        "write_priority": "8",
        "import_labels": [LABEL],
        **network,
    }


async def test_new_entry_defaults_to_local_mode() -> None:
    result = await _flow().async_step_device()

    defaults = _defaults(result)
    assert defaults["network_mode"] == "local"
    assert defaults["bbmd_address"] == ""
    assert defaults["foreign_ttl"] == 900


async def test_hand_set_keys_of_older_versions_are_the_defaults() -> None:
    result = await _flow(data={"foreign": "192.0.2.1", "ttl": 10}).async_step_device()

    defaults = _defaults(result)
    assert defaults["network_mode"] == "foreign"
    assert defaults["bbmd_address"] == "192.0.2.1"
    # Below the form's minimum: shown as the minimum.
    assert defaults["foreign_ttl"] == 30


async def test_hand_set_bbmd_mode_keeps_the_local_default() -> None:
    # The server runs such an entry as BBMD; saving the form must not turn
    # it into a foreign device.
    result = await _flow(data={"bbmd": "192.0.2.5", "foreign": "192.0.2.1"}).async_step_device()

    assert _defaults(result)["network_mode"] == "local"


async def test_foreign_mode_is_saved() -> None:
    flow = _flow(data={"foreign": "192.0.2.1"})

    result = await flow.async_step_device(
        _submit(network_mode="foreign", bbmd_address=" 192.0.2.2/24:04780 ", foreign_ttl=600)
    )

    assert result is NEXT_STEP
    assert flow._opts["network_mode"] == "foreign"
    assert flow._opts["bbmd_address"] == "192.0.2.2:4780"
    assert flow._opts["foreign_ttl"] == 600
    # The old keys stay for a downgrade.
    assert "foreign" not in flow._opts


async def test_local_mode_without_address_is_saved() -> None:
    flow = _flow(options={"network_mode": "foreign", "bbmd_address": "192.0.2.1"})

    # A cleared optional field is left out of the form data.
    result = await flow.async_step_device(_submit(network_mode="local", foreign_ttl=900))

    assert result is NEXT_STEP
    assert flow._opts["network_mode"] == "local"
    assert flow._opts["bbmd_address"] == ""


@pytest.mark.parametrize(
    ("network", "field", "error"),
    [
        ({"network_mode": "foreign", "bbmd_address": ""}, "bbmd_address", "invalid_bbmd_address"),
        (
            {"network_mode": "foreign", "bbmd_address": "bbmd.example"},
            "bbmd_address",
            "invalid_bbmd_address",
        ),
        (
            {"network_mode": "local", "bbmd_address": "192.0.2.1:0"},
            "bbmd_address",
            "invalid_bbmd_address",
        ),
        (
            {"network_mode": "foreign", "bbmd_address": "192.0.2.1", "foreign_ttl": 29},
            "foreign_ttl",
            "invalid_foreign_ttl",
        ),
        (
            {"network_mode": "foreign", "bbmd_address": "192.0.2.1", "foreign_ttl": 65536},
            "foreign_ttl",
            "invalid_foreign_ttl",
        ),
    ],
)
async def test_invalid_network_settings_are_refused(network, field, error) -> None:
    flow = _flow()

    result = await flow.async_step_device(_submit(**{"foreign_ttl": 900, **network}))

    assert result["type"] == "form"
    assert result["errors"] == {field: error}
    assert "network_mode" not in flow._opts


async def test_device_settings_keep_the_point_settings() -> None:
    settings = {"5:bo_1": {"cov": False}}
    flow = _flow(options={"point_overrides": settings})

    result = await flow.async_step_device(_submit(network_mode="local"))

    assert result is NEXT_STEP
    assert flow._opts["point_overrides"] == settings
