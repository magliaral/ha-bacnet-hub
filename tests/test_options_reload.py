"""Reloads after options changes, and the one-shot suppression around them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import custom_components.bacnet_hub as bacnet_hub_init
from custom_components.bacnet_hub import (
    KEY_SUPPRESS_RELOAD,
    _async_update_listener,
    _save_options_without_reload,
)
from custom_components.bacnet_hub.const import DOMAIN

ENTRY_ID = "entry-1"


class FakeConfigEntries:
    """Home Assistant reports whether an update changed the entry."""

    def __init__(self, entry: Any, *, changes: bool) -> None:
        self.entry = entry
        self.changes = changes
        self.updates: list[dict[str, Any]] = []
        self.reloaded: list[str] = []

    def async_update_entry(self, entry: Any, *, options: dict[str, Any]) -> bool:
        self.updates.append(options)
        if self.changes:
            entry.options = options
        return self.changes

    def async_get_entry(self, entry_id: str) -> Any:
        return self.entry if entry_id == self.entry.entry_id else None

    async def async_reload(self, entry_id: str) -> None:
        self.reloaded.append(entry_id)


def _hass(*, changes: bool) -> SimpleNamespace:
    entry = SimpleNamespace(entry_id=ENTRY_ID, options={"debug_bacpypes": False, "published": []})
    return SimpleNamespace(data={}, config_entries=FakeConfigEntries(entry, changes=changes))


def _no_side_work(monkeypatch) -> None:
    async def _no_auto_sync(hass: Any, entry_id: str) -> bool:
        return False

    monkeypatch.setattr(bacnet_hub_init, "_async_sync_auto_mappings", _no_auto_sync)
    monkeypatch.setattr(
        bacnet_hub_init, "_cleanup_orphan_published_entities", lambda hass, entry, published: 0
    )


def test_saved_options_keep_the_suppression_for_the_listener_call() -> None:
    hass = _hass(changes=True)

    assert _save_options_without_reload(hass, hass.config_entries.entry, {"published": []}) is True
    assert hass.data[DOMAIN][KEY_SUPPRESS_RELOAD] is True


def test_unchanged_options_leave_no_suppression_behind() -> None:
    """Home Assistant does not call the update listener for an unchanged
    entry, so nothing would ever consume the flag."""
    hass = _hass(changes=False)

    assert _save_options_without_reload(hass, hass.config_entries.entry, {"published": []}) is False
    assert KEY_SUPPRESS_RELOAD not in hass.data[DOMAIN]


async def test_options_change_after_an_unchanged_save_still_reloads(monkeypatch) -> None:
    """The friendly-name sync at startup saved options that were already
    current; the next options change (debug logging switched on in the
    options flow) must reload the entry instead of being swallowed."""
    _no_side_work(monkeypatch)
    hass = _hass(changes=False)
    entry = hass.config_entries.entry
    _save_options_without_reload(hass, entry, dict(entry.options))

    entry.options = {**entry.options, "debug_bacpypes": True}
    await _async_update_listener(hass, entry)

    assert hass.config_entries.reloaded == [ENTRY_ID]


async def test_friendly_name_save_does_not_reload(monkeypatch) -> None:
    _no_side_work(monkeypatch)
    hass = _hass(changes=True)
    entry = hass.config_entries.entry
    _save_options_without_reload(hass, entry, {**entry.options, "published": [{"friendly_name": "x"}]})

    # the listener call Home Assistant schedules for that update
    await _async_update_listener(hass, entry)

    assert hass.config_entries.reloaded == []
    assert KEY_SUPPRESS_RELOAD not in hass.data[DOMAIN]
