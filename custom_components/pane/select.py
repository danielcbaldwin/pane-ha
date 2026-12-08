"""The page a screen shows: pick one to switch it."""

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Page(ScreenEntity, SelectEntity):
    key = "page"
    _attr_icon = "mdi:book-open-page-variant"

    @property
    def options(self) -> list[str]:
        pages = list(self.screen.pages or [])
        if self.screen.page and self.screen.page not in pages:
            pages.append(self.screen.page)
        return pages

    @property
    def current_option(self) -> str | None:
        return self.screen.page

    async def async_select_option(self, option: str) -> None:
        self.hub.command({"cmd": "page", "page": option}, self.screen.id)


class Layout(ScreenEntity, SelectEntity):
    """Which layout the screen shows: any layout in /config/pane/layouts. Until one is chosen it's the one named like
    the screen (else default), and that's what this shows. The screen switches at once."""

    key = "layout"
    always_available = True
    _attr_icon = "mdi:view-dashboard-edit"
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def options(self) -> list[str]:
        cur = self.current_option
        return self.hub.layouts + ([cur] if cur and cur not in self.hub.layouts else [])

    @property
    def current_option(self) -> str | None:
        return self.hub.showing(self.screen) or self.screen.layout or None

    async def async_select_option(self, option: str) -> None:
        self.hub.set_layout(self.screen, option)


WAKE_WORDS = {"Off": "", "Okay Nabu": "okay_nabu", "Hey Jarvis": "hey_jarvis", "Hey Mycroft": "hey_mycroft"}


class WakeWord(ScreenEntity, SelectEntity):
    """Listen for a wake word on the tablet itself (nothing leaves it until the word is heard), then ask HA's Assist."""

    key = "wake_word"
    _attr_icon = "mdi:account-voice"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(WAKE_WORDS)

    @property
    def available(self) -> bool:
        return super().available and "wake" in self.screen.caps

    @property
    def current_option(self) -> str | None:
        return next((k for k, v in WAKE_WORDS.items() if v == self.screen.wake_word), "Off")

    async def async_select_option(self, option: str) -> None:
        self.hub.set_kiosk(self.screen, self.key, WAKE_WORDS[option])


THIS_SCREEN = "This screen"


class VoiceDevice(ScreenEntity, SelectEntity):
    """Who hears and speaks for the screen: itself, or a voice device (a Home Assistant Voice or other Assist satellite);
    the screen then shows the conversation (voice_link.py)."""

    key = "voice_device"
    always_available = True
    _attr_icon = "mdi:microphone-message"
    _attr_entity_category = EntityCategory.CONFIG

    def _links(self):
        return self.hass.data.get("pane_voice")

    @property
    def options(self) -> list[str]:
        v = self._links()
        return [THIS_SCREEN] + (sorted(v.satellites().values()) if v is not None else [])

    @property
    def current_option(self) -> str | None:
        v = self._links()
        eid = v.links.get(self.screen.id) if v is not None else None
        if not eid:
            return THIS_SCREEN
        return v.satellites().get(eid, eid)

    async def async_select_option(self, option: str) -> None:
        v = self._links()
        if v is None:
            return
        eid = None if option == THIS_SCREEN else next((e for e, n in v.satellites().items() if n == option), None)
        v.link(self.screen.id, eid)
        self.async_write_ha_state()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [Page(hub, s), Layout(hub, s), WakeWord(hub, s), VoiceDevice(hub, s)])
