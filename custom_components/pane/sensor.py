"""Battery."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from datetime import datetime, timezone

from homeassistant.const import LIGHT_LUX, PERCENTAGE, SIGNAL_STRENGTH_DECIBELS_MILLIWATT, UnitOfInformation, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.helpers.entity import EntityCategory
from .entity import ScreenEntity, setup_platform


class Battery(ScreenEntity, SensorEntity):
    key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def available(self) -> bool:
        return super().available and self.screen.battery is not None

    @property
    def native_value(self) -> int | None:
        return self.screen.battery

    @property
    def extra_state_attributes(self) -> dict | None:
        """With a charge cap the level is the real charge (from the voltage); Android's own figure doesn't know the cap."""
        s = self.screen
        if s.charge_limit is None:
            return None
        return {"charge_limit": s.charge_limit, "android_reports": s.battery_reported, "held_at_limit": s.battery_held}


class Light(ScreenEntity, SensorEntity):
    """The room's light level, from the tablet's light sensor."""

    key = "lux"
    _attr_device_class = SensorDeviceClass.ILLUMINANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = LIGHT_LUX

    @property
    def available(self) -> bool:
        return super().available and self.screen.lux is not None

    @property
    def native_value(self) -> float | None:
        return self.screen.lux


class Sound(ScreenEntity, SensorEntity):
    """How loud the room is, from the microphone (rough dB, not calibrated; nothing is recorded)."""

    key = "sound"
    _attr_icon = "mdi:waveform"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "dB"

    @property
    def available(self) -> bool:
        return super().available and self.screen.sound is not None

    @property
    def native_value(self) -> int | None:
        return self.screen.sound


class AppsOff(ScreenEntity, SensorEntity):
    """How many apps Pane turned off on the tablet; the list (package: disabled / neutralized) is in the attributes."""

    key = "apps_off"
    _attr_icon = "mdi:package-variant-closed-minus"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return super().available and self.screen.apps_off is not None

    @property
    def native_value(self) -> int | None:
        return self.screen.apps_off

    @property
    def extra_state_attributes(self) -> dict | None:
        return dict(sorted(self.screen.apps.items())) if self.screen.apps else None


class Health(ScreenEntity, SensorEntity):
    """One of the values Pane reports about the tablet's health, about once a minute."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub, screen, key: str, unit: str | None, icon: str | None = None, device_class=None,
                 state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT, enabled: bool = True) -> None:
        self.key = key
        super().__init__(hub, screen)
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_entity_registry_enabled_default = enabled

    @property
    def available(self) -> bool:
        return super().available and getattr(self.screen, self.key) is not None

    @property
    def native_value(self):
        v = getattr(self.screen, self.key)
        if self.key == "booted" and v is not None:
            return datetime.fromtimestamp(round(v / 60) * 60, timezone.utc)    # to the minute: no churn
        return v


class LastSeen(ScreenEntity, SensorEntity):
    """When HA last heard from the screen (kept while it's away: that's when it is useful)."""

    key = "last_seen"
    always_available = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:clock-check-outline"

    @property
    def native_value(self) -> datetime | None:
        v = self.screen.last_seen
        return datetime.fromtimestamp(v // 60 * 60, timezone.utc) if v else None     # to the minute: not a change a minute


class ChargeCap(ScreenEntity, SensorEntity):
    """Fire tablets only: whether charging stops at about 80% (Fire OS's demo-mode charge voltage). A tablet that
    isn't a Fire (a Lenovo) never has it: the entity removes itself once the tablet says what it is (12-09)."""

    key = "charge_cap"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["on", "off", "unsupported"]
    _attr_icon = "mdi:battery-charging-80"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return super().available and self.screen.charge_cap is not None

    @property
    def native_value(self) -> str | None:
        return self.screen.charge_cap

    @property
    def extra_state_attributes(self) -> dict | None:
        s = self.screen
        if s.charge_cap is None:
            return None
        return {"limit": f"{s.charge_limit}%" if s.charge_limit else None, "held_at_limit": s.battery_held}

    def async_write_ha_state(self) -> None:
        if self.screen.caps and "fire" not in self.screen.caps and self.registry_entry is not None:
            from homeassistant.helpers import entity_registry as er
            er.async_get(self.hass).async_remove(self.entity_id)     # not a Fire tablet: no charge limit to show
            return
        super().async_write_ha_state()


def _make(hub, s):
    return [Battery(hub, s), Light(hub, s), Sound(hub, s), AppsOff(hub, s),
            Health(hub, s, "rssi", SIGNAL_STRENGTH_DECIBELS_MILLIWATT, device_class=SensorDeviceClass.SIGNAL_STRENGTH),
            Health(hub, s, "battery_temp", UnitOfTemperature.CELSIUS, device_class=SensorDeviceClass.TEMPERATURE),
            Health(hub, s, "storage_free", UnitOfInformation.GIGABYTES, "mdi:harddisk", SensorDeviceClass.DATA_SIZE),
            Health(hub, s, "mem_free", UnitOfInformation.MEGABYTES, "mdi:memory", SensorDeviceClass.DATA_SIZE),
            Health(hub, s, "booted", None, "mdi:restart", SensorDeviceClass.TIMESTAMP, state_class=None),
            Health(hub, s, "ssid", None, "mdi:wifi", state_class=None, enabled=False),
            LastSeen(hub, s), ChargeCap(hub, s)]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, _make)
