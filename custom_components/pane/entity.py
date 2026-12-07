"""Entities of a Pane screen."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_SCREEN_ADDED, SIGNAL_SCREEN_UPDATED
from .hub import Hub, Screen


class ScreenEntity(Entity):
    """One value of a screen; follows the screen's reports."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    key = ""
    always_available = False

    def __init__(self, hub: Hub, screen: Screen) -> None:
        self.hub = hub
        self.screen = screen
        self._attr_unique_id = f"{screen.id}_{self.key}"
        self._attr_translation_key = self.key

    @property
    def device_info(self) -> DeviceInfo:
        s = self.screen
        return DeviceInfo(identifiers={(DOMAIN, s.id)}, name=s.title, manufacturer="Pane",
                          model={"tablet": "Wall tablet", "phone": "Phone", "desktop": "Browser"}.get(s.type, s.type.title()),
                          sw_version=s.version or None)

    @property
    def available(self) -> bool:
        return self.always_available or self.screen.connected

    async def async_added_to_hass(self) -> None:
        @callback
        def updated(_s: Screen) -> None:
            self.async_write_ha_state()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SCREEN_UPDATED.format(self.screen.id), updated))


def setup_platform(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback,
                   make: Callable[[Hub, Screen], list[ScreenEntity]]) -> None:
    """Entities for every known screen now, and for screens that appear later."""
    hub: Hub = hass.data[DOMAIN]
    add([e for s in hub.screens.values() for e in make(hub, s)])

    @callback
    def added(s: Screen) -> None:
        add(make(hub, s))
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_SCREEN_ADDED, added))
