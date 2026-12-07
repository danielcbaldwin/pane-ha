"""Update Pane: HA offers the app it has (/config/pane/app) and the tablet installs it itself, no USB or Mac."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class PaneApp(ScreenEntity, UpdateEntity):
    key = "app"
    _attr_supported_features = UpdateEntityFeature.INSTALL
    _attr_title = "Pane"

    def __init__(self, hub, screen) -> None:
        super().__init__(hub, screen)
        self._installing: str | None = None     # the version sent, until the screen comes back with it
        self._sent_at = 0.0                     # a failed install clears itself after 3 minutes

    @property
    def available(self) -> bool:     # only the app can install itself (a browser screen has no app)
        return super().available and self.screen.apps_off is not None

    @property
    def installed_version(self) -> str | None:
        return self.screen.version or None

    @property
    def latest_version(self) -> str | None:
        return self.hub.app.get("version") or self.installed_version

    @property
    def in_progress(self) -> bool:
        if self._installing and (self._installing == self.screen.version or time.monotonic() - self._sent_at > 180):
            self._installing = None
        return self._installing is not None

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        if self.hub.install_app(self.screen):
            self._installing = self.hub.app["version"]
            self._sent_at = time.monotonic()
            # come back to it when the time is up (a screen that failed says nothing more)
            async_call_later(self.hass, 181, callback(lambda _now: self.async_write_ha_state()))
            self.async_write_ha_state()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [PaneApp(hub, s)])
