"""The PIN for the tablet's own settings screen (hold the top-left corner for 5 seconds)."""

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Pin(ScreenEntity, TextEntity):
    key = "pin"
    _attr_icon = "mdi:dialpad"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = TextMode.PASSWORD
    _attr_native_min = 0
    _attr_native_max = 8
    _attr_pattern = r"^([0-9]{0,8}|•{4})$"

    @property
    def available(self) -> bool:     # the app has the settings screen
        return super().available and self.screen.apps_off is not None

    @property
    def native_value(self) -> str:
        """Never the PIN itself (states are readable by every HA user and kept in history): dots when one is set.
        Type a new PIN to change it; clear the field to remove it."""
        return "•" * 4 if self.screen.pin else ""

    async def async_set_value(self, value: str) -> None:
        if value == "•" * 4:     # the dots sent back unchanged
            return
        self.hub.set_kiosk(self.screen, "pin", value)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [Pin(hub, s)])
