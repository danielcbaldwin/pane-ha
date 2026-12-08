"""Screen brightness, and the kiosk settings of screens that sense their room."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Brightness(ScreenEntity, NumberEntity):
    key = "brightness"
    _attr_icon = "mdi:brightness-6"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def available(self) -> bool:
        return super().available and self.screen.brightness is not None

    @property
    def native_value(self) -> int | None:
        return self.screen.brightness

    async def async_set_native_value(self, value: float) -> None:
        if self.screen.auto_brightness and "light" in self.screen.caps:   # a level set by hand: auto brightness stops
            self.hub.set_kiosk(self.screen, "auto_brightness", False)
        self.hub.command({"cmd": "brightness", "brightness": int(value)}, self.screen.id)


class Setting(ScreenEntity, NumberEntity):
    """A kiosk setting, shown for screens that have the sensor it's about."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_step = 1
    cap = ""

    def __init__(self, hub, screen, key: str, cap: str, lo: int, hi: int, unit: str | None, icon: str,
                 mode: NumberMode = NumberMode.SLIDER) -> None:
        self.key = key
        self.cap = cap
        super().__init__(hub, screen)
        self._attr_native_min_value = lo
        self._attr_native_max_value = hi
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_mode = mode

    @property
    def available(self) -> bool:
        return super().available and (self.cap in self.screen.caps if self.cap else bool(self.screen.caps))

    @property
    def native_value(self) -> int:
        return getattr(self.screen, self.key)

    async def async_set_native_value(self, value: float) -> None:
        self.hub.set_kiosk(self.screen, self.key, int(value))


def _make(hub, s):
    return [
        Brightness(hub, s),
        Setting(hub, s, "night_level", "light", 0, 100, PERCENTAGE, "mdi:weather-night"),
        Setting(hub, s, "day_level", "light", 0, 100, PERCENTAGE, "mdi:weather-sunny"),
        Setting(hub, s, "off_after", "", 0, 240, UnitOfTime.MINUTES, "mdi:timer-sand", NumberMode.BOX),
        Setting(hub, s, "full_off_after", "off", 0, 720, UnitOfTime.MINUTES, "mdi:power-sleep", NumberMode.BOX),
        Setting(hub, s, "motion_sens", "camera", 1, 10, None, "mdi:motion-sensor"),
        Setting(hub, s, "noise_sens", "mic", 1, 10, None, "mdi:ear-hearing"),
        Setting(hub, s, "wake_sens", "wake", 1, 10, None, "mdi:account-voice"),
        Setting(hub, s, "voice_volume", "wake", 0, 100, PERCENTAGE, "mdi:volume-high"),
    ]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, _make)
