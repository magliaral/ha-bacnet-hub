"""Button per imported device: read the metadata of its points now."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo, EntityCategory

from .client_runtime import _client_cache_get, _client_device_info, _device_failure, _doi_entity_id
from .const import client_display_name
from .device_health import setup_device_entities
from .metadata import MetadataNotRead, metadata_sync


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    setup_device_entities(
        hass,
        entry,
        async_add_entities,
        lambda client_id, client_instance: [
            BacnetMetadataRefreshButton(hass, entry.entry_id, client_id, client_instance)
        ],
    )


class BacnetMetadataRefreshButton(ButtonEntity):
    """Reads names, units, state texts, limits and commandability of the
    device's points instead of waiting for the hourly run."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "refresh_metadata"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, hass: HomeAssistant, entry_id: str, client_id: str, client_instance: int
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._client_id = client_id
        self._client_instance = int(client_instance)
        self._attr_unique_id = f"{entry_id}-{client_id}-refresh-metadata"
        self.entity_id = _doi_entity_id(
            self._client_instance, "refresh_metadata", network=False, domain="button"
        )

    @property
    def device_info(self) -> DeviceInfo:
        return _client_device_info(self.hass, self._entry_id, self._client_id, self._client_instance)

    async def async_press(self) -> None:
        sync = metadata_sync(self.hass, self._entry_id)
        if sync is None:
            raise HomeAssistantError("BACnet hub not running")
        try:
            await sync.async_refresh(self._client_id)
        except MetadataNotRead as err:
            name = _client_cache_get(self.hass, self._entry_id, self._client_id).get("name")
            raise _device_failure(
                "metadata_not_read",
                device=str(name or client_display_name(self._client_instance)),
            ) from err
