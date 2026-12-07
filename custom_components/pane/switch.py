"""Screen on/off (screens that can turn their display off), and the kiosk switches."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class ScreenOn(ScreenEntity, SwitchEntity):
    key = "screen"
    _attr_icon = "mdi:tablet"

    @property
    def available(self) -> bool:
        return super().available and self.screen.screen_on is not None

    @property
    def is_on(self) -> bool | None:
        return self.screen.screen_on

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        # "dark": soft off (black, sensors running, a touch wakes it); "off": the display is off (motion/sound/HA wake it)
        return {"mode": self.screen.screen} if self.screen.screen else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.hub.command({"cmd": "screen", "on": True}, self.screen.id)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.hub.command({"cmd": "screen", "on": False}, self.screen.id)


class KioskSwitch(ScreenEntity, SwitchEntity):
    """Auto brightness, wake on motion, wake on noise: shown for screens with that sensor."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub, screen, key: str, cap: str, icon: str) -> None:
        self.key = key
        self.cap = cap
        super().__init__(hub, screen)
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return super().available and self.cap in self.screen.caps

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.screen, self.key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.hub.set_kiosk(self.screen, self.key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.hub.set_kiosk(self.screen, self.key, False)


def _make(hub, s):
    return [ScreenOn(hub, s),
            KioskSwitch(hub, s, "auto_brightness", "light", "mdi:brightness-auto"),
            KioskSwitch(hub, s, "wake_motion", "camera", "mdi:motion-sensor"),
            KioskSwitch(hub, s, "wake_noise", "mic", "mdi:ear-hearing")]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, _make)
