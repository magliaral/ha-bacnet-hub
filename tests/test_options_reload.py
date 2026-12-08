"""Reloads after options changes, and the one-shot suppression around them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import custom_components.bacnet_hub as bacnet_hub_init
from custom_components.bacnet_hub import (
    KEY_SUPPRESS_RELOAD,
    _async_update_listener,
    _copy_published,
    _refresh_friendly_names_inplace,
    _save_options_without_reload,
)
from custom_components.bacnet_hub.const import DOMAIN

ENTRY_ID = "entry-1"


class FakeConfigEntries:
    """Home Assistant reports whether an update changed the entry. With
    changes=None it decides as Home Assistant does, by comparing the options."""

    def __init__(self, entry: Any, *, changes: bool | None) -> None:
        self.entry = entry
        self.changes = changes
        self.updates: list[dict[str, Any]] = []
        self.reloaded: list[str] = []

    def async_update_entry(self, entry: Any, *, options: dict[str, Any]) -> bool:
        self.updates.append(options)
        changed = self.changes if self.changes is not None else options != entry.options
        if changed:
            entry.options = options
        return changed

    def async_get_entry(self, entry_id: str) -> Any:
        return self.entry if entry_id == self.entry.entry_id else None

    async def async_reload(self, entry_id: str) -> None:
        self.reloaded.append(entry_id)


def _hass(*, changes: bool | None, listener: bool = True, options: dict | None = None) -> SimpleNamespace:
    entry = SimpleNamespace(
        entry_id=ENTRY_ID,
        options=options or {"debug_bacpypes": False, "published": []},
        # registered at the end of async_setup_entry
        update_listeners=[_async_update_listener] if listener else [],
    )
    return SimpleNamespace(
        data={},
        config_entries=FakeConfigEntries(entry, changes=changes),
        states=SimpleNamespace(get=lambda entity_id: SimpleNamespace(name="Kitchen lamp", attributes={})),
    )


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


def test_save_before_the_listener_is_registered_leaves_no_suppression() -> None:
    """The first friendly-name sync runs during setup, before the update
    listener exists: no listener call would consume the flag."""
    hass = _hass(changes=True, listener=False)

    assert _save_options_without_reload(hass, hass.config_entries.entry, {"published": []}) is True
    assert KEY_SUPPRESS_RELOAD not in hass.data.get(DOMAIN, {})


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


async def test_options_change_after_a_save_during_setup_still_reloads(monkeypatch) -> None:
    _no_side_work(monkeypatch)
    hass = _hass(changes=True, listener=False)
    entry = hass.config_entries.entry
    _save_options_without_reload(hass, entry, {**entry.options, "published": [{"friendly_name": "x"}]})
    entry.update_listeners = [_async_update_listener]  # end of setup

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


def test_friendly_name_sync_saves_the_change_without_touching_entry_options() -> None:
    """Changing the mappings inside entry.options in place made new and old
    options equal, so Home Assistant saw nothing to save."""
    stored = {"entity_id": "light.kitchen", "friendly_name": "Old name"}
    hass = _hass(changes=None, options={"published": [stored]})
    entry = hass.config_entries.entry

    published = _copy_published(entry.options["published"])
    assert _refresh_friendly_names_inplace(hass, published) is True
    assert stored["friendly_name"] == "Old name"

    saved = _save_options_without_reload(
        hass, entry, {**entry.options, "published": _copy_published(published)}
    )

    assert saved is True
    assert entry.options["published"][0]["friendly_name"] == "Kitchen lamp"
    # later syncs change the setup's copies, never the stored options
    published[0]["friendly_name"] = "Changed again"
    assert entry.options["published"][0]["friendly_name"] == "Kitchen lamp"


def test_friendly_name_sync_keeps_the_stored_name_while_the_entity_has_no_state() -> None:
    """While Home Assistant starts, most entities have no state yet: the sync
    then fell back to the entity ID and saved it in place of the name."""
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None))
    stored = {"entity_id": "light.kitchen", "friendly_name": "Kitchen lamp"}
    unnamed = {"entity_id": "light.hall"}

    published = [dict(stored)]
    assert _refresh_friendly_names_inplace(hass, published) is False
    assert published == [stored]

    # a mapping without a name still gets one
    published = [dict(unnamed)]
    assert _refresh_friendly_names_inplace(hass, published) is True
    assert published[0]["friendly_name"] == "light.hall"
