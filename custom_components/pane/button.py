"""Reload the layout, restart the app."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Command(ScreenEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub, screen, key: str, cmd: str, icon: str, restart: bool = False) -> None:
        self.key = key
        self.cmd = cmd
        super().__init__(hub, screen)
        self._attr_icon = icon
        if restart:
            self._attr_device_class = ButtonDeviceClass.RESTART

    @property
    def available(self) -> bool:     # restarting needs the app (a browser has no such thing); slim/reboot a newer one
        if self.cmd in ("slim", "reboot"):
            return super().available and self.screen.apps_off is not None
        return super().available and (self.cmd != "restart" or self.screen.media is not None)

    async def async_press(self) -> None:
        self.hub.command({"cmd": self.cmd}, self.screen.id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [Command(hub, s, "reload", "reload", "mdi:refresh"),
                                                     Command(hub, s, "restart", "restart", "mdi:restart", restart=True),
                                                     Command(hub, s, "reboot", "reboot", "mdi:restart-alert", restart=True),
                                                     Command(hub, s, "slim", "slim", "mdi:broom")])
