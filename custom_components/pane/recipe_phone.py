"""Sending a recipe to a screen from a phone.

QR code: the screen's "Send from phone" asks for a code (pane/recipe/phone/code, a connected screen only) and shows a
QR code of the link to HA's page /pane-recipe?code=… (www/recipe.js). Anyone signed in to HA can use that page: the
code says which screen the recipe goes to, nothing more. From it they paste a link, or take or choose photos (made
≤1600 px JPEGs on the phone, sent in parts like the tablet's own scan). The page's last call waits for the reading,
so it can say "It's on the kitchen screen" or what went wrong; the screen shows the same as it happens
({"cmd": "recipe", "phone": {"state": receiving | reading | failed | done, "message"}}) and opens the recipe.
Codes live in memory, LIFE seconds from their last use.

Share menu: the Home Assistant phone apps (iOS and Android) have a "Home Assistant" entry in the share sheet that fires
mobile_app.share with the shared url / text. A shared link (the first http(s) address in url, text or what was typed)
is imported to the kitchen screen like pane.recipe_import, public addresses only.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import panel_custom, websocket_api
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .recipes import MAX_PAGES, SAY_FAILED, Recipes, plain

_LOGGER = logging.getLogger(__name__)
PANEL = "pane-recipe"
LIFE = 30 * 60            # seconds a code works after the screen showed it or a phone last used it
CODE_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"
SAY_CODE = "This code has run out. Tap “Send from phone” on the kitchen screen again and scan the new code."
SAY_OFF = "The kitchen screen isn't on right now. Check that it's switched on, then try again."
SAY_BUSY = "The last recipe is still being read. Wait a moment, then try again."
SAY_PHOTO = "One of the photos couldn't be used. Try taking it again."
SAY_NO_LINK = "That doesn't look like a web link. Copy the link to the recipe page and paste it here."
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


class Phones:
    def __init__(self, hass: HomeAssistant, rs: Recipes) -> None:
        self.hass = hass
        self.rs = rs
        self.codes: dict[str, dict] = {}                # code -> {"sid", "until"}
        self.busy: set[str] = set()                     # screens reading something from a phone

    def code_for(self, sid: str) -> str:
        """The screen's code (the same one while it lasts, so a QR code already scanned keeps working)."""
        now = time.monotonic()
        for c, v in list(self.codes.items()):
            if v["until"] < now:
                del self.codes[c]
        for c, v in self.codes.items():
            if v["sid"] == sid and v["until"] - now > LIFE / 2:
                v["until"] = now + LIFE
                return c
        c = "".join(secrets.choice(CODE_CHARS) for _ in range(10))
        self.codes[c] = {"sid": sid, "until": now + LIFE}
        return c

    def screen(self, code: str) -> str:
        """The screen a code sends to; raises with words for the phone."""
        v = self.codes.get((code or "").strip().lower())
        if not v or v["until"] < time.monotonic():
            raise HomeAssistantError(SAY_CODE)
        v["until"] = time.monotonic() + LIFE
        if not self.rs.connected(v["sid"]):
            raise HomeAssistantError(SAY_OFF)
        return v["sid"]

    def name(self, sid: str) -> str:
        s = self.rs.hub.screens.get(sid)
        n = (self.rs.hub.device_name(s) if s else "") or "kitchen"
        n = re.sub(r"\s*(screen|tablet|display)$", "", n, flags=re.I).strip() or n
        return f"the {n.lower()} screen" if n.lower() == "kitchen" else f"the {n} screen"

    @callback
    def status(self, sid: str, state: str, message: str = "") -> None:
        self.rs.hub.command({"cmd": "recipe", "phone": {"state": state, "message": message}}, sid)

    async def from_photos(self, code: str, count: int) -> dict:
        sid = self.screen(code)
        key = f"phone-{code}"
        if sid in self.busy:
            raise HomeAssistantError(SAY_BUSY)
        self.busy.add(sid)
        self.status(sid, "reading")
        try:
            recipe = await self.rs.read_pages(key, count)
        except HomeAssistantError as e:
            self.status(sid, "failed", str(e))
            raise
        finally:
            self.busy.discard(sid)
        self.rs.open_unsaved(sid, recipe)
        self.status(sid, "done")
        self.rs.push(sid, show=True)
        return {"title": recipe["title"], "screen": self.name(sid)}

    async def from_link(self, sid: str, url: str) -> dict:
        if sid in self.busy:
            raise HomeAssistantError(SAY_BUSY)
        self.busy.add(sid)
        self.status(sid, "reading")
        try:
            recipe = await self.rs.import_url(url)
        except HomeAssistantError as e:
            self.status(sid, "failed", plain(e))
            raise HomeAssistantError(plain(e)) from e
        except Exception as e:
            _LOGGER.exception("pane recipes: a link from a phone failed")
            self.status(sid, "failed", SAY_FAILED)
            raise HomeAssistantError(SAY_FAILED) from e
        finally:
            self.busy.discard(sid)
        rid = self.rs.store_recipe(recipe, url=url)         # a link sent on purpose: kept, like pane.recipe_import
        self.status(sid, "done")
        self.rs.open_recipe(sid, dict(self.rs.saved[rid]), rid)
        return {"title": recipe["title"], "screen": self.name(sid)}


def first_link(*texts: Any) -> str | None:
    for t in texts:
        if isinstance(t, str):
            m = URL_RE.search(t)
            if m:
                return m.group(0).rstrip(").,;!?»”’")
    return None


def _phones(hass: HomeAssistant) -> Phones:
    return hass.data["pane_recipe_phones"]


def setup(hass: HomeAssistant, rs: Recipes) -> Phones:
    phones = Phones(hass, rs)
    hass.data["pane_recipe_phones"] = phones
    for cmd in (ws_code, ws_info, ws_page, ws_read, ws_link):
        websocket_api.async_register_command(hass, cmd)

    @callback
    def shared(event: Event) -> None:
        """Something shared to Home Assistant from a phone's share menu: a link goes to the kitchen."""
        d = event.data
        url = first_link(d.get("url"), d.get("text"), d.get("entered"), d.get("subject"))
        if not url:
            return
        sid = rs.default_screen()
        if sid is None or not rs.connected(sid):
            _LOGGER.info("pane recipes: a link was shared but the kitchen screen isn't on")
            return

        async def go() -> None:
            try:
                await phones.from_link(sid, url)
            except HomeAssistantError:
                pass                                    # the screen says what went wrong
        hass.async_create_task(go())
    hass.data.setdefault("pane_unsub", []).append(hass.bus.async_listen("mobile_app.share", shared))
    return phones


async def register_panel(hass: HomeAssistant, version: str) -> None:
    """The phone's page: hidden from the sidebar (no title), for everyone signed in."""
    try:
        await panel_custom.async_register_panel(hass, frontend_url_path=PANEL, webcomponent_name="pane-recipe",
                                                module_url=f"/pane/recipe.js?v={version}", require_admin=False)
    except ValueError:      # already there (the integration was reloaded)
        pass


def _link(hass: HomeAssistant, code: str) -> str:
    try:
        base = get_url(hass, prefer_external=False, allow_cloud=False)
    except NoURLAvailableError:
        base = ""
    return f"{base}/{PANEL}?code={code}"


# ---------------------------------------------------------------------- the screen
@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/phone/code", vol.Required("screen_id"): str})
@callback
def ws_code(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _phones(hass)
    if not p.rs.connected(msg["screen_id"]):
        connection.send_error(msg["id"], "unknown_screen", "This screen isn't linked")
        return
    code = p.code_for(msg["screen_id"])
    connection.send_result(msg["id"], {"url": _link(hass, code)})


# ---------------------------------------------------------------------- the phone (anyone signed in, with a code)
def _fail(connection: websocket_api.ActiveConnection, msg: dict, e: Exception) -> None:
    connection.send_error(msg["id"], "failed", str(e) if isinstance(e, HomeAssistantError) and str(e) else SAY_FAILED)


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/phone/info", vol.Required("code"): str})
@callback
def ws_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _phones(hass)
    try:
        sid = p.screen(msg["code"])
    except HomeAssistantError as e:
        _fail(connection, msg, e)
        return
    connection.send_result(msg["id"], {"screen": p.name(sid)})


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/phone/page", vol.Required("code"): str,
                                  vol.Required("page"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_PAGES - 1)),
                                  vol.Required("chunk"): str, vol.Optional("done", default=True): bool})
@websocket_api.async_response
async def ws_page(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _phones(hass)
    try:
        code = msg["code"].strip().lower()
        sid = p.screen(code)
        key = f"phone-{code}"
        if msg["page"] == 0 and not p.rs.chunks.get((key, 0)):
            p.status(sid, "receiving")
        try:
            got = p.rs.page_chunk(key, msg["page"], msg["chunk"], msg["done"])
            if got is not None:
                await p.rs.write_page(key, msg["page"], *got)
        except (ValueError, OSError) as e:
            _LOGGER.warning("pane recipes: a photo from a phone refused: %s", e)
            await p.rs.drop_pages(key)
            p.status(sid, "failed", SAY_PHOTO)
            raise HomeAssistantError(SAY_PHOTO) from e
    except HomeAssistantError as e:
        _fail(connection, msg, e)
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/phone/read", vol.Required("code"): str,
                                  vol.Required("pages"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_PAGES))})
@websocket_api.async_response
async def ws_read(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Read the photos sent; answers when the recipe is open on the screen (or with what went wrong)."""
    try:
        res = await _phones(hass).from_photos(msg["code"].strip().lower(), msg["pages"])
    except Exception as e:  # noqa: BLE001
        _fail(connection, msg, e)
        return
    connection.send_result(msg["id"], res)


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/phone/link", vol.Required("code"): str,
                                  vol.Required("url"): str})
@websocket_api.async_response
async def ws_link(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _phones(hass)
    try:
        sid = p.screen(msg["code"])
        url = first_link(msg["url"])
        if not url:
            raise HomeAssistantError(SAY_NO_LINK)
        res = await p.from_link(sid, url)
    except Exception as e:  # noqa: BLE001
        _fail(connection, msg, e)
        return
    connection.send_result(msg["id"], res)


__all__ = ["Phones", "setup", "register_panel", "first_link"]
