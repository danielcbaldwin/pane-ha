"""The tablet's speaker: play a URL or a media-source item (a chime, TTS), stop, volume."""

from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScreenEntity, setup_platform


class Speaker(ScreenEntity, MediaPlayerEntity):
    key = "speaker"
    _attr_supported_features = (MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP
                                | MediaPlayerEntityFeature.VOLUME_SET | MediaPlayerEntityFeature.BROWSE_MEDIA)

    @property
    def available(self) -> bool:
        return super().available and self.screen.media is not None

    @property
    def state(self) -> MediaPlayerState | None:
        return MediaPlayerState.PLAYING if self.screen.media == "playing" else MediaPlayerState.IDLE

    @property
    def volume_level(self) -> float | None:
        return self.screen.volume

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        if media_source.is_media_source_id(media_id):
            media_id = (await media_source.async_resolve_media(self.hass, media_id, self.entity_id)).url
        self.hub.command({"cmd": "sound", "url": async_process_play_media_url(self.hass, media_id)}, self.screen.id)

    async def async_media_stop(self) -> None:
        self.hub.command({"cmd": "sound", "stop": True}, self.screen.id)

    async def async_set_volume_level(self, volume: float) -> None:
        self.hub.command({"cmd": "sound", "volume": volume}, self.screen.id)

    async def async_browse_media(self, media_content_type: str | None = None, media_content_id: str | None = None) -> BrowseMedia:
        return await media_source.async_browse_media(self.hass, media_content_id,
                                                     content_filter=lambda item: item.media_content_type.startswith("audio/"))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, lambda hub, s: [Speaker(hub, s)])
