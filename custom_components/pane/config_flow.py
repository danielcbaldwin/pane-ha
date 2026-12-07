"""Config flow: one Pane entry, nothing to ask. Its Configure button sets which layout each screen shows."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .const import DOMAIN

class PaneConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add Pane from Settings → Devices & services."""

    VERSION = 1

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="Pane", data={})
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PaneOptionsFlow()


class PaneOptionsFlow(OptionsFlow):
    """Configure: every screen with the layout it shows (until one is chosen: the one named like it, else default).
    The same choice as each screen's Layout entity; a change shows on the screen at once."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        hub = self.hass.data[DOMAIN]
        await hub.refresh_layouts()
        reg = dr.async_get(self.hass)
        screens = {}
        for s in sorted(hub.screens.values(), key=lambda x: x.title.lower()):
            dev = reg.async_get_device(identifiers={(DOMAIN, s.id)})
            label = (dev.name_by_user or dev.name) if dev else s.title
            while label in screens:
                label += " "
            screens[label] = s
        if user_input is not None:
            for label, s in screens.items():
                want = user_input.get(label)
                if want and want != hub.showing(s):
                    hub.set_layout(s, want)
            return self.async_create_entry(data={})
        if not hub.layouts:
            return self.async_abort(reason="no_layouts")
        schema = {}
        for label, s in screens.items():
            cur = hub.showing(s) or hub.layouts[0]
            schema[vol.Required(label, default=cur)] = SelectSelector(
                SelectSelectorConfig(options=hub.layouts, mode=SelectSelectorMode.DROPDOWN))
        if not screens:
            return self.async_abort(reason="no_screens")
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
