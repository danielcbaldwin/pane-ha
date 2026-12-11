"""Pane on Google Nest Hubs, through Home Assistant Cast.

A Nest Hub can't run an app, but it shows what's cast to it. HA's own cast receiver shows a dashboard view; a view with
just the Pane card (www/cast.js: `custom:pane-cast-card`, name: <screen>) runs the Pane web renderer in it, and the Hub
becomes a Pane screen like a tablet (its layout by name, the photo frame, ...).

- Login: the receiver is signed in as HA's "Home Assistant Cast" user; the card asks `pane/cast/token` for a login as
  "Pane cast", a person made for this (not an admin, like the tablets), and Pane connects with that.
- Keeping it up: `pane.cast_start` {player, screen, dashboard, view, dark_entity, dark_below} remembers a Hub; every
  minute, a Hub that isn't showing anything gets Pane cast again (never over music or something else cast to it; when
  someone stops it on the Hub, not for half an hour). In
  the dark (a light sensor in that room under dark_below lux, two minutes running) it's taken off, so the Hub goes back
  to its own dim clock; light again (2.5x that), it comes back. `pane.cast_stop` {player} forgets it and stops it.
  HA can't read the Hub's own light sensor, hence a sensor of the room's.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
PERSON = "Pane cast"
CLIENT = "https://pane.cast/"
HA_CAST_USER = "Home Assistant Cast"
HA_CAST_APP = "A078F6B0"              # HA Cast's receiver app id
BUSY = ("playing", "paused", "buffering")
AGAIN = 90                            # seconds between casts to a Hub that keeps dropping it
DARK_FOR = 120                        # seconds under the level before it goes off
LEFT_ALONE = 1800                     # someone stopped it ("Hey Google, stop", or off by hand): back after this
NO_SHOW = 240                         # the dashboard's up but Pane hasn't connected this long after a cast: cast again


class Casts:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store = Store(hass, 1, "pane.cast")
        self.user_id: str | None = None
        self.targets: dict[str, dict[str, Any]] = {}      # player -> {screen, dashboard, view, dark_entity, dark_below}
        self.cast_at: dict[str, float] = {}
        self.dark_since: dict[str, float] = {}
        self.dark: dict[str, bool] = {}
        self.showing: dict[str, bool] = {}                # Pane was up at the last look
        self.alone_until: dict[str, float] = {}
        self.failed: dict[str, int] = {}                  # casts in a row Pane didn't start after (HA unreachable)

    async def load(self) -> None:
        data = await self.store.async_load() or {}
        self.user_id = data.get("user")
        self.targets = data.get("targets", {})

    def save(self) -> None:
        self.store.async_delay_save(lambda: {"user": self.user_id, "targets": self.targets}, 2)

    async def token(self) -> dict[str, Any]:
        """A login for "Pane cast" (made the first time): an access token, good for half an hour."""
        auth = self.hass.auth
        user = await auth.async_get_user(self.user_id) if self.user_id else None
        if user is None:
            user = await auth.async_create_user(PERSON, group_ids=[GROUP_ID_USER])
            self.user_id = user.id
            self.save()
        rt = next((t for t in user.refresh_tokens.values() if t.client_id == CLIENT), None)
        if rt is None:
            rt = await auth.async_create_refresh_token(user, client_id=CLIENT)
        return {"token": auth.async_create_access_token(rt), "expires": int(rt.access_token_expiration.total_seconds())}

    # ---------------------------------------------------------------- keeping it on the Hubs
    def ours(self, st: Any) -> bool:
        return st.attributes.get("app_id") == HA_CAST_APP or "home assistant" in str(st.attributes.get("app_name", "")).lower()

    def is_dark(self, player: str, t: dict[str, Any]) -> bool:
        ent = t.get("dark_entity")
        if not ent:
            return False
        s = self.hass.states.get(ent)
        try:
            lux = float(s.state) if s else None
        except ValueError:
            lux = None
        if lux is None:
            return self.dark.get(player, False)
        below = float(t.get("dark_below", 5))
        now = time.time()
        if self.dark.get(player):
            if lux > below * 2.5:
                self.dark[player] = False
        elif lux < below:
            self.dark_since.setdefault(player, now)
            if now - self.dark_since[player] >= DARK_FOR:
                self.dark[player] = True
        else:
            self.dark_since.pop(player, None)
        return self.dark.get(player, False)

    async def tick(self) -> None:
        for player, t in list(self.targets.items()):
            st = self.hass.states.get(player)
            if st is None or st.state == "unavailable":
                continue
            mine = self.ours(st) and st.state not in ("off",)
            was, self.showing[player] = self.showing.get(player, False), mine
            if self.is_dark(player, t):
                if mine:
                    _LOGGER.info("pane cast: %s: the room is dark, off", player)
                    self.showing[player] = False
                    await self.hass.services.async_call("media_player", "turn_off", {"entity_id": player}, blocking=False)
                continue
            now = time.time()
            if was and not mine and st.state not in BUSY:       # it was up and someone stopped it: leave it be a while
                self.alone_until[player] = now + LEFT_ALONE
                _LOGGER.info("pane cast: %s: stopped on the Hub, back in %d min", player, LEFT_ALONE // 60)
            if now < self.alone_until.get(player, 0):
                continue
            if mine and self.connected(t):
                self.failed.pop(player, None)
            # Pane didn't start (12-10: Nabu Casa's remote link, which the Hub loads HA through, was down for hours):
            # cast again, waiting longer each time (4, 8, 16, then every 30 min), not every 4 minutes all evening
            wait = min(NO_SHOW * 2 ** self.failed.get(player, 0), 1800)
            if mine and not self.connected(t) and now - self.cast_at.get(player, 0) > wait:
                self.failed[player] = self.failed.get(player, 0) + 1
                _LOGGER.info("pane cast: %s: the dashboard's up but Pane didn't start; again (%d)", player, self.failed[player])
                await self.cast(player, t, fresh=True)
                continue
            if mine or st.state in BUSY:
                continue                                        # showing Pane, or someone's using it
            if time.time() - self.cast_at.get(player, 0) < AGAIN:
                continue
            await self.cast(player, t)

    def connected(self, t: dict[str, Any]) -> bool:
        """Pane is running on it: its screen (cast-<name>) is connected."""
        hub = self.hass.data.get(DOMAIN)
        slug = "-".join(filter(None, "".join(c if c.isalnum() else " " for c in t["screen"].lower()).split()))
        # a screen given as "cast-kitchen-hub" is that screen, not "cast-cast-kitchen-hub" (12-10: never seen as up, so
        # the Hub was cast again every few minutes)
        sid = slug if slug.startswith("cast-") else "cast-" + slug
        s = getattr(hub, "screens", {}).get(sid) if hub is not None else None
        return bool(s and getattr(s, "connected", False))

    async def cast(self, player: str, t: dict[str, Any], fresh: bool = False) -> None:
        """Show the view. fresh: close the receiver first (casting the view it already shows doesn't load the page
        again, so new Pane code or a page that broke would stay)."""
        self.cast_at[player] = time.time()
        self.showing[player] = False      # our own turn-off (or a cast that fails) isn't someone stopping it
        try:
            if fresh:
                await self.hass.services.async_call("media_player", "turn_off", {"entity_id": player}, blocking=True)
                await asyncio.sleep(4)
            await self.hass.services.async_call("cast", "show_lovelace_view", {
                "entity_id": player, "dashboard_path": t["dashboard"], "view_path": t["view"]}, blocking=True)
            _LOGGER.debug("pane cast: %s: cast %s/%s", player, t["dashboard"], t["view"])
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("pane cast: couldn't cast to %s: %s", player, e)


def _casts(hass: HomeAssistant) -> Casts:
    return hass.data["pane_casts"]


async def setup(hass: HomeAssistant) -> Casts:
    cs = Casts(hass)
    await cs.load()
    hass.data["pane_casts"] = cs
    websocket_api.async_register_command(hass, ws_cast_token)

    async def start(call: ServiceCall) -> None:
        d = call.data
        player = d["player"]
        cs.targets[player] = {"screen": d["screen"], "dashboard": d.get("dashboard", "pane-cast"), "view": d.get("view") or d["screen"],
                              "dark_entity": d.get("dark_entity"), "dark_below": d.get("dark_below", 5)}
        cs.dark.pop(player, None)
        cs.dark_since.pop(player, None)
        cs.save()
        st = hass.states.get(player)
        await cs.cast(player, cs.targets[player], fresh=bool(st and cs.ours(st) and st.state != "off"))

    async def stop(call: ServiceCall) -> None:
        player = call.data["player"]
        if cs.targets.pop(player, None) is not None:
            cs.save()
            await hass.services.async_call("media_player", "turn_off", {"entity_id": player}, blocking=False)

    hass.services.async_register(DOMAIN, "cast_start", start, vol.Schema({
        vol.Required("player"): cv.entity_id, vol.Required("screen"): cv.string, vol.Optional("dashboard"): cv.string,
        vol.Optional("view"): cv.string, vol.Optional("dark_entity"): cv.entity_id, vol.Optional("dark_below"): vol.Coerce(float)}))
    hass.services.async_register(DOMAIN, "cast_stop", stop, vol.Schema({vol.Required("player"): cv.entity_id}))
    return cs


@websocket_api.websocket_command({vol.Required("type"): "pane/cast/token", vol.Required("name"): str})
@websocket_api.async_response
async def ws_cast_token(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The cast card's login for Pane. Only for HA's cast receiver (its own user) or an admin."""
    u = connection.user
    if not (u.is_admin or (u.system_generated and u.name == HA_CAST_USER)):
        connection.send_error(msg["id"], "unauthorized", "only HA's cast receiver gets a Pane cast login")
        return
    connection.send_result(msg["id"], await _casts(hass).token())
