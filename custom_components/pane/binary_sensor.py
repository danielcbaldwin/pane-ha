"""Connected and charging."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Connected(ScreenEntity, BinarySensorEntity):
    key = "connected"
    always_available = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return self.screen.connected


class Charging(ScreenEntity, BinarySensorEntity):
    key = "charging"
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    @property
    def available(self) -> bool:
        return super().available and self.screen.charging is not None

    @property
    def is_on(self) -> bool | None:
        return self.screen.charging

    @property
    def extra_state_attributes(self) -> dict | None:
        """Plugged in but not charging: held at the charge cap's limit."""
        s = self.screen
        return {"held_at_limit": s.battery_held, "charge_limit": s.charge_limit} if s.charge_limit is not None else None


class Motion(ScreenEntity, BinarySensorEntity):
    """Movement in front of the tablet, from its front camera (frames never leave the tablet)."""

    key = "motion"
    _attr_device_class = BinarySensorDeviceClass.MOTION

    @property
    def available(self) -> bool:
        return super().available and self.screen.motion is not None

    @property
    def is_on(self) -> bool | None:
        return self.screen.motion


class Problem(ScreenEntity, BinarySensorEntity):
    """On when the tablet needs looking at: it isn't connected, or it's connected but hasn't said anything for 3 minutes
    (stuck). After 10 minutes HA also raises a notification, which clears itself when the tablet is back."""

    key = "problem"
    always_available = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return self.screen.problem is not None

    @property
    def extra_state_attributes(self) -> dict:
        return {"reason": self.screen.problem}


class Hold(ScreenEntity, BinarySensorEntity):
    """Someone at the tablet asked for the screen to stay on (or dark) for a while, from its settings screen."""

    key = "hold"
    _attr_icon = "mdi:hand-back-left"

    @property
    def available(self) -> bool:
        return super().available and self.screen.apps_off is not None

    @property
    def is_on(self) -> bool:
        return bool(self.screen.hold)

    @property
    def extra_state_attributes(self) -> dict:
        return {"hold": self.screen.hold}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [Connected(hub, s), Charging(hub, s), Motion(hub, s), Problem(hub, s), Hold(hub, s)])
