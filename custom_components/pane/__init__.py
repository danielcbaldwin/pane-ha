"""Pane: dashboards for wall tablets and browsers, driven by Home Assistant.

- serves the web renderer at /pane/ (same origin as HA, so it logs in with HA's own login)
- keeps layouts in /config/pane/layouts/<name>.json: GET /api/pane/layout?screen=…, pane/layout/* WebSocket commands
- runs server modules (/config/pane/modules/<name>.py): feeds ({"feed": "music.sessions"} data sources) and actions
  ({"server": "music.dislike"}), for work too heavy or too shared to do on a tablet
- Assist timers on screens: a screen's device can run voice timers and shows them (timers.py)
- recipes: scanned with the tablet's camera or imported from a link, read by an AI Task, cooked step by step (recipes.py)
- a photo frame: photos from Immich (HA's Immich integration), picked like a Nest Hub (photos.py)
- signs tablets in from a phone: the tablet shows a QR code, an admin approves it (pair.py)
- makes each screen a device: page (select), connected, battery, charging, brightness, screen on; services to
  show a page, open a popup, run an action or reload
"""

from __future__ import annotations

import hmac
from datetime import timedelta
import inspect
import posixpath
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import web

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.loader import async_get_integration

from .const import DOMAIN, PLATFORMS
from .hub import FeedContext, Hub
from . import answers, cast, pair, photos, recipe_phone, recipes, reload, timers

_LOGGER = logging.getLogger(__name__)
WWW = Path(__file__).parent / "www"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Once per HA start: the hub, the web page, the WebSocket commands and services."""
    hub = Hub(hass)
    await hub.async_load()
    hass.data[DOMAIN] = hub
    hass.http.register_view(WebView())
    hass.http.register_view(LayoutView(hub))
    hass.http.register_view(DebugView(hub))
    hass.http.register_view(AppView(hub))
    for cmd in (ws_layout_get, ws_layout_set, ws_layout_list, ws_layout_subscribe, ws_feed, ws_run, ws_screen_connect, ws_screen_state,
                ws_screen_reply):
        websocket_api.async_register_command(hass, cmd)
    _register_services(hass, hub)
    pair.setup(hass)                     # signing tablets in from a phone (QR code)
    await timers.setup(hass, hub)              # Assist timers shown and run on screens
    rs = await recipes.setup(hass, hub)        # recipes: scan or import, cook step by step, voice
    recipe_phone.setup(hass, rs)               # ...sent from a phone (QR code page, share menu)
    await photos.setup(hass, hub)              # the photo frame: Immich photos, picked like a Nest Hub
    await cast.setup(hass)                     # Pane on Nest Hubs, through HA Cast
    await answers.setup(hass, hub)             # the voice assistant's rich answers: cards on the screen that asked
    integration = await async_get_integration(hass, DOMAIN)
    await pair.register_panel(hass, str(integration.version))
    await recipe_phone.register_panel(hass, str(integration.version))

    async def start_modules(_h: HomeAssistant) -> None:     # modules that own services / background work
        await hub.start_modules()
    async_at_started(hass, start_modules)
    await reload.remember(hass)                # updates to the live parts load without a restart (reload.py)

    async def reload_code(call: ServiceCall) -> dict:
        return {"reloaded": await reload.reload_code(hass)}
    hass.services.async_register(DOMAIN, "reload_code", reload_code, supports_response=SupportsResponse.OPTIONAL)

    @callback
    def minute(now: Any) -> None:       # screens gone quiet; layout files and the app update added by hand
        hub.check_health(now)
        hass.async_create_task(hub.refresh_layouts())
        hass.async_create_task(hub.refresh_app())
        hass.async_create_task(reload.check(hass))
        if "pane_casts" in hass.data:
            hass.async_create_task(hass.data["pane_casts"].tick())
    async_track_time_interval(hass, minute, timedelta(minutes=1))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """The config entry holds the screens' entities."""
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry) -> bool:
    """Delete device (Settings): forget a screen that isn't connected; HA then removes its device and entities.
    A connected screen can't be deleted (it would come straight back)."""
    hub = hass.data.get(DOMAIN)
    sids = [i[1] for i in device.identifiers if i[0] == DOMAIN]
    if hub is None or not sids:
        return True
    sid = sids[0]
    if sid not in hub.screens:
        return True
    return hub.forget_screen(sid)


def _hub(hass: HomeAssistant) -> Hub:
    hub = hass.data.get(DOMAIN)
    if hub is None:
        raise websocket_api.HomeAssistantError("Pane isn't set up")
    return hub


# ---------------------------------------------------------------------- HTTP
class WebView(HomeAssistantView):
    """The web renderer: /pane/ (index.html, pane.js, mdi.txt). No auth: the page logs in itself."""

    url = "/pane"
    extra_urls = ["/pane/{path:.*}"]
    name = "pane:web"
    requires_auth = False
    cors_allowed = True       # a Nest Hub runs Pane inside HA's cast receiver (another origin)

    async def get(self, request: web.Request, path: str = "") -> web.StreamResponse:
        if path == "" and not request.path.endswith("/"):
            raise web.HTTPFound(request.path + "/" + (f"?{request.query_string}" if request.query_string else ""))
        name = path or "index.html"
        target = (WWW / name).resolve()
        if WWW.resolve() not in target.parents or not target.is_file():
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "no-cache"}
        return web.FileResponse(target, headers=headers)


class LayoutView(HomeAssistantView):
    """GET /api/pane/layout?screen=<id or name>: that screen's layout (its chosen one, its name's, or "default")."""

    url = "/api/pane/layout"
    name = "api:pane:layout"
    cors_allowed = True       # a Nest Hub runs Pane inside HA's cast receiver (another origin)

    def __init__(self, hub: Hub) -> None:
        self.hub = hub

    async def get(self, request: web.Request) -> web.Response:
        got = await self.hub.read_layout(request.query.get("screen") or request.query.get("name"))
        if got is None:
            return self.json_message("no layout (put one in /config/pane/layouts/default.json)", 404)
        name, layout = got
        return self.json(layout, headers={"X-Pane-Layout": name, "Cache-Control": "no-cache"})


class AppView(HomeAssistantView):
    """GET /api/pane/app/<secret>/pane.apk: the Pane app HA offers its screens (Update Pane). The tablet downloads it
    without logging in, so the link carries a random secret made when an update is sent; the tablet checks the APK's
    sha256 before installing."""

    url = "/api/pane/app/{nonce}/pane.apk"
    name = "api:pane:app"
    requires_auth = False

    def __init__(self, hub: Hub) -> None:
        self.hub = hub

    async def get(self, request: web.Request, nonce: str) -> web.StreamResponse:
        if not self.hub.app_nonce or not hmac.compare_digest(nonce, self.hub.app_nonce):
            raise web.HTTPNotFound()
        f = self.hub.app_dir / "pane.apk"
        if not await self.hub.hass.async_add_executor_job(f.is_file):
            raise web.HTTPNotFound()
        return web.FileResponse(f, headers={"Content-Type": "application/vnd.android.package-archive", "Cache-Control": "no-store"})


class DebugView(HomeAssistantView):
    """/api/pane/debug/<screen>/<path>: a request to that screen's debug server, tunnelled over its HA connection.

    Allowed for HA admins, or with the header X-Pane-Debug-Key: <the key in /config/pane/debug.key> (made on first
    start; delete the file and restart HA to revoke it). The key opens only this tunnel, and through it not the tablet's
    /ha routes (HA calls as the tablet's user); it can do what someone at the tablet could. Any method; query and body
    pass through, e.g. GET …/basement/screenshot?fmt=jpg, GET …/log?n=200, POST …/run, PUT …/layout."""

    url = "/api/pane/debug/{screen}/{path:.*}"
    name = "api:pane:debug"
    requires_auth = False      # checked below: an admin's login, or the debug key

    def __init__(self, hub: Hub) -> None:
        self.hub = hub

    async def _any(self, request: web.Request, screen: str, path: str) -> web.Response:
        user = request.get("hass_user")          # set by HA only for a valid login
        admin = user is not None and user.is_admin
        key = request.headers.get("X-Pane-Debug-Key", "")
        path = posixpath.normpath("/" + path)     # no //ha or x/../ha tricks
        if not admin:
            if not key or not self.hub.debug_key or not hmac.compare_digest(key, self.hub.debug_key):
                return self.json_message("an admin login or the Pane debug key is needed", 401)
            p = path.lstrip("/").lower()
            if p == "ha" or p.startswith("ha/"):
                return self.json_message("the debug key doesn't open the tablet's HA routes", 403)
        try:
            status, ctype, body = await self.hub.debug(screen, request.method, path, dict(request.query), await request.read(),
                                                       limited=not admin)
        except LookupError as e:
            return self.json_message(str(e), 404)
        except TimeoutError:
            return self.json_message("the screen didn't answer", 504)
        return web.Response(status=status, body=body, headers={"Content-Type": ctype, "Cache-Control": "no-store"})

    get = post = put = delete = _any


# ---------------------------------------------------------------------- WebSocket
@websocket_api.websocket_command({vol.Required("type"): "pane/layout/get", vol.Optional("screen"): str})
@websocket_api.async_response
async def ws_layout_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    got = await _hub(hass).read_layout(msg.get("screen"))
    if got is None:
        connection.send_error(msg["id"], "not_found", "no layout")
        return
    connection.send_result(msg["id"], {"name": got[0], "layout": got[1]})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "pane/layout/set", vol.Required("name"): str, vol.Required("layout"): dict})
@websocket_api.async_response
async def ws_layout_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    try:
        await _hub(hass).write_layout(msg["name"], msg["layout"])
    except ValueError as e:
        connection.send_error(msg["id"], "invalid", str(e))
        return
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "pane/layout/list"})
@websocket_api.async_response
async def ws_layout_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    hub = _hub(hass)
    connection.send_result(msg["id"], {
        "layouts": await hub.list_layouts(),
        "screens": [{"id": s.id, "name": s.name, "type": s.type, "layout": s.layout, "connected": s.connected, "page": s.page}
                    for s in hub.screens.values()],
    })


@websocket_api.websocket_command({vol.Required("type"): "pane/layout/subscribe", vol.Required("name"): str})
@callback
def ws_layout_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """An event whenever the named layout changes (screens reload it)."""
    @callback
    def changed() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"changed": msg["name"]}))
    connection.subscriptions[msg["id"]] = _hub(hass).watch_layout(msg["name"], changed)
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "pane/feed", vol.Required("feed"): str, vol.Optional("args", default={}): dict})
@websocket_api.async_response
async def ws_feed(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A server feed: modules/<module>.py's feed_<name>(ctx); every ctx.push(value) arrives as an event {"value": …}."""
    hub = _hub(hass)
    try:
        fn = await hub.function(msg["feed"], "feed")
    except Exception as e:  # noqa: BLE001
        connection.send_error(msg["id"], "not_found", str(e))
        return

    @callback
    def push(value: Any) -> None:
        if msg["id"] in connection.subscriptions:
            connection.send_message(websocket_api.event_message(msg["id"], {"value": value}))

    ctx = FeedContext(hass, msg["args"], push)
    connection.subscriptions[msg["id"]] = ctx.close
    connection.send_result(msg["id"])
    try:
        r = fn(ctx)
        if inspect.isawaitable(r):
            r = await r
        if callable(r):
            ctx.on_cleanup(r)
        elif r is not None:
            ctx.push(r)
    except Exception as e:  # noqa: BLE001
        _LOGGER.exception("pane feed %s failed", msg["feed"])
        connection.send_message(websocket_api.event_message(msg["id"], {"error": str(e)}))


@websocket_api.websocket_command({vol.Required("type"): "pane/run", vol.Required("action"): str, vol.Optional("args", default={}): dict})
@websocket_api.async_response
async def ws_run(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A server action: modules/<module>.py's action_<name>(hass, args); its return value is the result."""
    try:
        fn = await _hub(hass).function(msg["action"], "action")
    except ValueError as e:
        connection.send_error(msg["id"], "not_found", str(e))
        return
    try:
        r = fn(hass, msg["args"])
        if inspect.isawaitable(r):
            r = await r
    except Exception as e:  # noqa: BLE001
        _LOGGER.exception("pane action %s failed", msg["action"])
        connection.send_error(msg["id"], "failed", str(e))
        return
    connection.send_result(msg["id"], r)


@websocket_api.websocket_command({
    vol.Required("type"): "pane/screen/connect",
    vol.Required("screen_id"): str,
    vol.Optional("name"): str,
    vol.Optional("device"): str,
    vol.Optional("version"): str,
    vol.Optional("w"): vol.Coerce(int),
    vol.Optional("h"): vol.Coerce(int),
})
@callback
def ws_screen_connect(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A screen's command channel: events {"cmd": "page"|"popup"|"run"|"reload"|"brightness"|"screen", …}."""
    @callback
    def send(cmd: dict) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], cmd))
    info = {"name": msg.get("name"), "type": msg.get("device"), "version": msg.get("version"), "w": msg.get("w"), "h": msg.get("h")}
    hub = _hub(hass)
    connection.subscriptions[msg["id"]] = hub.screen_connected(msg["screen_id"], info, send)
    connection.send_result(msg["id"])
    st = hass.data.get("pane_timers")
    if st is not None:
        st.attach(msg["screen_id"])          # its device can now run Assist timers (needs its device to exist)
    send(hub.kiosk_cmd(hub.screens[msg["screen_id"]]))      # its kiosk settings (screens that have none ignore them)
    if st is not None:
        st.push(msg["screen_id"])            # the timers it has running (a tablet that reconnects)
    rs = hass.data.get("pane_recipes")
    if rs is not None:
        rs.push(msg["screen_id"])            # its open recipe and the saved ones


@websocket_api.websocket_command({
    vol.Required("type"): "pane/screen/state",
    vol.Required("screen_id"): str,
    vol.Optional("page"): vol.Any(str, None),
    vol.Optional("pages"): [str],
    vol.Optional("battery"): vol.Any(vol.Coerce(int), None),
    vol.Optional("charging"): vol.Any(bool, None),
    vol.Optional("brightness"): vol.Any(vol.Coerce(int), None),
    vol.Optional("screen_on"): vol.Any(bool, None),
    vol.Optional("screen"): vol.Any(str, None),
    vol.Optional("caps"): [str],
    vol.Optional("lux"): vol.Any(vol.Coerce(float), None),
    vol.Optional("motion"): vol.Any(bool, None),
    vol.Optional("sound"): vol.Any(vol.Coerce(int), None),
    vol.Optional("media"): vol.Any(str, None),
    vol.Optional("volume"): vol.Any(vol.Coerce(float), None),
    vol.Optional("apps_off"): vol.Any(vol.Coerce(int), None),
    vol.Optional("apps"): dict,
    vol.Extra: object,   # a newer Pane may report more: ignore it rather than drop the whole update
})
@callback
def ws_screen_state(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    _hub(hass).screen_state(msg["screen_id"], {k: v for k, v in msg.items() if k not in ("id", "type", "screen_id")})
    connection.send_result(msg["id"])


@websocket_api.websocket_command({
    vol.Required("type"): "pane/screen/reply",
    vol.Required("screen_id"): str,
    vol.Required("req"): str,
    vol.Optional("status", default=200): vol.Coerce(int),
    vol.Optional("ctype", default="text/plain"): str,
    vol.Optional("chunk", default=""): str,
    vol.Optional("done", default=True): bool,
})
@callback
def ws_screen_reply(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A part of a screen's answer to a tunnelled debug request."""
    _hub(hass).debug_reply(msg)
    connection.send_result(msg["id"])


# ---------------------------------------------------------------------- services
def _register_services(hass: HomeAssistant, hub: Hub) -> None:
    screen = vol.Optional("screen")

    async def show_page(call: ServiceCall) -> None:
        hub.command({"cmd": "page", "page": call.data["page"]}, call.data.get("screen"))

    async def popup(call: ServiceCall) -> None:
        hub.command({"cmd": "popup", "popup": call.data["popup"], "args": call.data.get("args")}, call.data.get("screen"))

    async def run(call: ServiceCall) -> None:
        hub.command({"cmd": "run", "action": call.data["action"]}, call.data.get("screen"))

    async def reload(call: ServiceCall) -> None:
        await hub.forget_modules()
        hub.command({"cmd": "reload"}, call.data.get("screen"))

    hass.services.async_register(DOMAIN, "show_page", show_page, vol.Schema({vol.Required("page"): str, screen: str}))
    hass.services.async_register(DOMAIN, "popup", popup, vol.Schema({vol.Required("popup"): str, vol.Optional("args"): object, screen: str}))
    hass.services.async_register(DOMAIN, "run", run, vol.Schema({vol.Required("action"): object, screen: str}))
    hass.services.async_register(DOMAIN, "reload", reload, vol.Schema({screen: str}))

    async def restore_app(call: ServiceCall) -> None:
        hub.command({"cmd": "restore_app", "package": call.data["package"]}, call.data["screen"])

    async def set_layout(call: ServiceCall) -> None:
        name = call.data["layout"].strip()
        await hub.refresh_layouts()
        if name not in hub.layouts:
            raise ServiceValidationError(f"no layout '{name}' in /config/pane/layouts")
        found = [s for s in hub.screens.values() if call.data["screen"] in (s.id, s.name, s.title)]
        if not found:
            raise ServiceValidationError(f"no screen '{call.data['screen']}'")
        for s in found:
            hub.set_layout(s, name)

    hass.services.async_register(DOMAIN, "set_layout", set_layout,
                                 vol.Schema({vol.Required("screen"): str, vol.Required("layout"): str}))

    hass.services.async_register(DOMAIN, "restore_app", restore_app,
                                 vol.Schema({vol.Required("screen"): str, vol.Required("package"): str}))
