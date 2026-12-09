"""The Pane hub: known screens, layouts on disk, and server modules (feeds and actions)."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN, CONFIG_DIR, SIGNAL_SCREEN_ADDED, SIGNAL_SCREEN_UPDATED, STORAGE_KEY, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
KIOSK = ("auto_brightness", "night_level", "day_level", "off_after", "wake_motion", "wake_noise", "motion_sens", "noise_sens", "full_off_after",
         "pin", "wake_word", "wake_sens", "voice_volume")
# what a screen reports about its own health (sensors in HA)
HEALTH = ("rssi", "ssid", "battery_temp", "storage_free", "mem_free", "booted", "hold", "charge_limit", "battery_reported", "battery_held",
          "charge_cap")
QUIET_AFTER = 180          # seconds without a word from a connected screen: something is wrong with it
ALERT_AFTER = 600          # seconds a screen has been unreachable before HA raises a notification
RESERVED_SERVICES = {"show_page", "popup", "run", "reload", "restore_app", "set_layout", "recipe_import", "recipe_open",
                     "recipe_export"}   # the integration's own services


@dataclass
class Screen:
    """A Pane screen (a tablet running the app, or a browser running the web build)."""

    id: str
    name: str = ""
    type: str = "tablet"
    layout: str = ""            # layout file to show; empty: the screen's name, else "default"
    version: str = ""
    # reported state (not stored)
    connected: bool = field(default=False, metadata={"live": True})
    page: str | None = field(default=None, metadata={"live": True})
    pages: list[str] = field(default_factory=list, metadata={"live": True})
    battery: int | None = field(default=None, metadata={"live": True})
    charging: bool | None = field(default=None, metadata={"live": True})
    brightness: int | None = field(default=None, metadata={"live": True})
    screen_on: bool | None = field(default=None, metadata={"live": True})
    screen: str | None = field(default=None, metadata={"live": True})     # "on", "dark" (soft off) or "off" (display off)
    # what the screen can sense ("light", "camera", "mic") and what it senses
    caps: list[str] = field(default_factory=list, metadata={"live": True})
    lux: float | None = field(default=None, metadata={"live": True})
    motion: bool | None = field(default=None, metadata={"live": True})
    sound: int | None = field(default=None, metadata={"live": True})
    media: str | None = field(default=None, metadata={"live": True})      # the speaker: "playing" / "idle"
    volume: float | None = field(default=None, metadata={"live": True})   # 0-1
    # apps Pane turned off on the tablet (Slim): count, and package -> "disabled" | "neutralized"
    apps_off: int | None = field(default=None, metadata={"live": True})
    apps: dict = field(default_factory=dict, metadata={"live": True})
    # kiosk settings (kept here, sent to the screen on connect and when changed)
    auto_brightness: bool = True
    night_level: int = 3        # brightness (%) in the dark; under ~10 the screen dims past the backlight's lowest
    day_level: int = 85         # brightness (%) in daylight
    off_after: int = 10         # minutes with no touch, motion or noise before the screen goes dark; 0 = never
    full_off_after: int = 0     # minutes with nobody around before the display really turns off (needs Pane as device admin); 0 = never
    wake_motion: bool = True
    wake_noise: bool = True
    motion_sens: int = 5        # 1-10
    noise_sens: int = 5         # 1-10
    pin: str = ""               # the PIN for the tablet's own settings screen (empty: no PIN asked)
    wake_word: str = ""         # on-device wake word model ("okay_nabu", "hey_jarvis", "hey_mycroft"); "" = off
    wake_sens: int = 5          # 1-10
    voice_volume: int = 80      # % of the speaker for spoken answers; 0 = the media volume
    # health (Pane on a tablet reports these about once a minute)
    rssi: int | None = field(default=None, metadata={"live": True})             # Wi-Fi signal, dBm
    ssid: str | None = field(default=None, metadata={"live": True})
    battery_temp: float | None = field(default=None, metadata={"live": True})   # deg C
    storage_free: float | None = field(default=None, metadata={"live": True})   # GB
    mem_free: int | None = field(default=None, metadata={"live": True})         # MB available
    booted: float | None = field(default=None, metadata={"live": True})         # epoch seconds the tablet started
    hold: str | None = field(default=None, metadata={"live": True})
    # a charge cap (Fire tablets): battery/charging above are then the real ones; what Android said, and whether it's held
    charge_limit: int | None = field(default=None, metadata={"live": True})
    charge_cap: str | None = field(default=None, metadata={"live": True})   # Fire tablets: on / off / unsupported
    battery_reported: int | None = field(default=None, metadata={"live": True})
    battery_held: bool | None = field(default=None, metadata={"live": True})             # a hold set at the tablet: "on" / "dark" until ...
    last_seen: float | None = field(default=None, metadata={"live": True})      # epoch seconds HA last heard from it
    width: int | None = field(default=None, metadata={"live": True})
    height: int | None = field(default=None, metadata={"live": True})

    @property
    def title(self) -> str:
        return self.name or f"Pane {self.type}"

    @property
    def problem(self) -> str | None:
        """Why this screen needs looking at, or None: it isn't connected, or it's connected but has gone quiet."""
        if not self.connected:
            return "not connected"
        if self.last_seen and time.time() - self.last_seen > QUIET_AFTER:
            return "not answering"
        return None

    def stored(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if not self.__dataclass_fields__[k].metadata.get("live")}


class Hub:
    """Everything the integration keeps."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.root = Path(hass.config.path(CONFIG_DIR))
        self.layout_dir = self.root / "layouts"
        self.module_dir = self.root / "modules"
        self.screens: dict[str, Screen] = {}
        self.debug_key = ""
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        # screen id -> callables sending a command to each live connection of that screen
        self._links: dict[str, list[Callable[[dict], None]]] = {}
        # tunnelled debug requests waiting for their screen: req -> (future, chunks)
        self._debug: dict[str, tuple[asyncio.Future, list[str]]] = {}
        # layout name -> callables told when it changes
        self._layout_watchers: dict[str, list[Callable[[], None]]] = {}
        self._modules: dict[str, tuple[float, Any]] = {}
        self._module_lock = asyncio.Lock()
        # module name -> its async_setup's cleanup, and the pane.<service> names it registered
        self._mod_cleanup: dict[str, Callable[[], Any] | None] = {}
        self._mod_services: dict[str, set[str]] = {}
        self.layouts: list[str] = []            # layout files there are (for the Layout select), refreshed as they change
        self._mtimes: dict[str, float] = {}     # layout name -> file mtime, to notice files edited by hand
        # the app update HA offers screens: /config/pane/app/pane.apk + version.json {"version", "sha256"}
        self.app_dir = self.root / "app"
        self.app: dict[str, str] = {}
        self.app_nonce = ""                     # the download link's secret (the tablet fetches without logging in)
        self._down_since: dict[str, float] = {}  # screen id -> when it started having a problem
        self._alerted: set[str] = set()          # screens HA has raised a notification for

    async def async_load(self) -> None:
        def mkdirs() -> str:
            self.layout_dir.mkdir(parents=True, exist_ok=True)
            self.app_dir.mkdir(parents=True, exist_ok=True)
            self.module_dir.mkdir(parents=True, exist_ok=True)
            # the debug tunnel's key (DebugView): made once; delete it (and restart) to revoke
            f = self.root / "debug.key"
            if not f.exists():
                fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
                os.write(fd, os.urandom(24).hex().encode())
                os.close(fd)
            os.chmod(f, 0o640)      # owner and group (the HA host's tools read it); nobody else
            return f.read_text().strip()
        self.debug_key = await self.hass.async_add_executor_job(mkdirs)
        await self.refresh_layouts()
        await self.refresh_app()
        data = await self._store.async_load() or {}
        for sid, d in data.get("screens", {}).items():
            known = {k: v for k, v in d.items() if k in Screen.__dataclass_fields__}
            self.screens[sid] = Screen(**known)

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"screens": {s.id: s.stored() for s in self.screens.values()}}, 2)

    # ------------------------------------------------------------------ screens
    @callback
    def screen_connected(self, sid: str, info: dict, send: Callable[[dict], None]) -> Callable[[], None]:
        """A screen opened its command channel; returns the function to call when it closes."""
        s = self.screens.get(sid)
        new = s is None
        if s is None:
            s = Screen(id=sid)
            self.screens[sid] = s
        renamed = bool(info.get("name")) and info["name"] != s.name
        upgraded = bool(info.get("version")) and str(info["version"]) != s.version
        for k in ("name", "type", "version"):
            if info.get(k) is not None:
                setattr(s, k, str(info[k]))
        if renamed and not new:
            self._rename_device(s)
        if upgraded and not new:            # the device page's firmware follows the app (it showed the first one, 12-09)
            dev = self.device(s)
            if dev is not None:
                dr.async_get(self.hass).async_update_device(dev.id, sw_version=s.version)
        s.width, s.height = info.get("w"), info.get("h")
        s.connected = True
        s.last_seen = time.time()
        self._links.setdefault(sid, []).append(send)
        self._save()
        if new:
            async_dispatcher_send(self.hass, SIGNAL_SCREEN_ADDED, s)
        self._updated(s)

        @callback
        def closed() -> None:
            links = self._links.get(sid, [])
            if send in links:
                links.remove(send)
            if not links:
                s.connected = False
                self._updated(s)
        return closed

    @callback
    def forget_screen(self, sid: str) -> bool:
        """Drop a screen that isn't connected (its device is being deleted). False: unknown, or connected now."""
        s = self.screens.get(sid)
        if s is None or s.connected or self._links.get(sid):
            return False
        del self.screens[sid]
        self._links.pop(sid, None)
        self._save()
        return True

    @callback
    def _rename_device(self, s: Screen) -> None:
        """The screen got a (new) name: its device follows (a name set by hand in HA still wins)."""
        dev = self.device(s)
        if dev is not None:
            dr.async_get(self.hass).async_update_device(dev.id, name=s.title)

    @callback
    def screen_state(self, sid: str, state: dict) -> None:
        s = self.screens.get(sid)
        if s is None:
            return
        for k in ("page", "pages", "battery", "charging", "brightness", "screen_on", "screen", "caps", "lux", "motion", "sound", "media", "volume", "apps_off", "apps", *HEALTH):
            if k in state:
                setattr(s, k, state[k])
        s.last_seen = time.time()
        self._updated(s)

    def device(self, s: Screen) -> dr.DeviceEntry | None:
        """The screen's device (its name as people know it: name_by_user, else name)."""
        reg = dr.async_get(self.hass)
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            for dev in dr.async_entries_for_config_entry(reg, entry.entry_id):
                if (DOMAIN, s.id) in dev.identifiers:
                    return dev
        return None

    def device_name(self, s: Screen) -> str:
        dev = self.device(s)
        return (dev.name_by_user or dev.name or s.title) if dev else s.title

    def kiosk_cmd(self, s: Screen) -> dict:
        """The screen's settings, and the name people know it by (its device's name in HA) for its settings screen."""
        title = self.device_name(s)
        dev = self.device(s)                 # its HA device: Pane passes it to Assist (timers belong to it)
        return {"cmd": "kiosk", "title": title, "device_id": dev.id if dev else None, **{k: getattr(s, k) for k in KIOSK}}

    def showing(self, s: Screen) -> str | None:
        """The layout a screen gets now: its chosen one, else the one named like it, else default (files that exist)."""
        return next((n for n in self.layout_name(s.id) if n in self.layouts), None)

    @callback
    def set_layout(self, s: Screen, name: str) -> None:
        """Give a screen a layout. Choosing the one it would get anyway (its own name's, else default) clears the choice,
        so it keeps following its name."""
        if name and name == next((n for n in self.layout_name(s.id)[1 if s.layout else 0:] if n in self.layouts), None):
            name = ""
        s.layout = name
        self._save()
        self.command({"cmd": "layout"}, s.id)      # it asks for its layout again
        self.command(self.kiosk_cmd(s), s.id)
        self._updated(s)

    async def refresh_layouts(self) -> None:
        """The layout files there are; a file changed on disk (not through pane/layout/set) is sent to its screens too."""
        def scan() -> dict[str, float]:
            return {p.stem: p.stat().st_mtime for p in self.layout_dir.glob("*.json")}
        mtimes = await self.hass.async_add_executor_job(scan)
        if self._mtimes:
            for name, t in mtimes.items():
                if self._mtimes.get(name) not in (None, t):
                    _LOGGER.info("pane: layout %s changed on disk", name)
                    self.layout_changed(name)
        self._mtimes = mtimes
        self.layouts = sorted(mtimes)

    # ------------------------------------------------------------------ app updates
    async def refresh_app(self) -> None:
        """What /config/pane/app holds: version.json {"version": "0.9", "sha256": "..."} next to pane.apk."""
        def read() -> dict:
            v = self.app_dir / "version.json"
            if not v.is_file() or not (self.app_dir / "pane.apk").is_file():
                return {}
            d = json.loads(v.read_text())
            return {"version": str(d["version"]), "sha256": str(d["sha256"]).lower()} if d.get("version") and d.get("sha256") else {}
        try:
            self.app = await self.hass.async_add_executor_job(read)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("pane: unreadable %s", self.app_dir / "version.json")
            self.app = {}
        for s in self.screens.values():
            self._updated(s)

    @callback
    def install_app(self, s: Screen) -> bool:
        """Tell a screen to fetch the APK HA has and install it (Pane's own shell does that silently)."""
        if not self.app:
            return False
        if not self.app_nonce:
            self.app_nonce = os.urandom(16).hex()
        return self.command({"cmd": "update", "path": f"/api/pane/app/{self.app_nonce}/pane.apk",
                             "version": self.app["version"], "sha256": self.app["sha256"]}, s.id) > 0

    # ------------------------------------------------------------------ health watch
    @callback
    def check_health(self, _now: Any = None) -> None:
        """Every minute: a screen that's been unreachable for a while gets a notification; it goes when it's back."""
        from homeassistant.components import persistent_notification  # noqa: PLC0415
        now = time.time()
        for s in self.screens.values():
            nid = f"pane_problem_{s.id}"
            why = s.problem
            if why is None:
                self._down_since.pop(s.id, None)
                if s.id in self._alerted:
                    self._alerted.discard(s.id)
                    persistent_notification.async_dismiss(self.hass, nid)
                continue
            since = self._down_since.setdefault(s.id, now)
            self._updated(s)            # the Problem sensor follows "not answering" (no report would update it)
            if now - since >= ALERT_AFTER and s.id not in self._alerted:
                self._alerted.add(s.id)
                name = self.device_name(s)
                mins = int((now - min(since, s.last_seen or since)) // 60)
                persistent_notification.async_create(
                    self.hass, f"{name} has been {why} for {mins} minutes. This goes away by itself when it's back.",
                    title=f"{name} isn't responding", notification_id=nid)

    @callback
    def set_kiosk(self, s: Screen, key: str, value: Any) -> None:
        """A kiosk setting changed in HA: keep it and tell the screen."""
        setattr(s, key, value)
        self._save()
        self.command(self.kiosk_cmd(s), s.id)
        self._updated(s)

    @callback
    def _updated(self, s: Screen) -> None:
        async_dispatcher_send(self.hass, SIGNAL_SCREEN_UPDATED.format(s.id), s)

    @callback
    def command(self, cmd: dict, screen: str | None = None) -> int:
        """Send a command to a screen (by id or name) or, with none, to all; returns how many got it."""
        n = 0
        for sid, links in self._links.items():
            s = self.screens.get(sid)
            if screen and s and screen not in (s.id, s.name):
                continue
            for send in list(links):
                send(cmd)
                n += 1
        return n

    async def debug(self, screen: str, method: str, path: str, query: dict, body: bytes,
                    timeout: float = 90, limited: bool = False) -> tuple[int, str, bytes]:
        """Send a debug-server request to a connected screen (id or name) and wait for its answer."""
        s = next((x for x in self.screens.values() if screen in (x.id, x.name)), None)
        links = self._links.get(s.id, []) if s else []
        if not links:
            raise LookupError(f"no connected screen '{screen}'")
        req = os.urandom(8).hex()
        fut = self.hass.loop.create_future()
        self._debug[req] = (fut, [])
        links[-1]({"cmd": "debug", "req": req, "method": method, "path": path, "query": query, "limited": limited,
                   "body": base64.b64encode(body).decode() if body else ""})
        try:
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            self._debug.pop(req, None)

    @callback
    def debug_reply(self, msg: dict) -> None:
        got = self._debug.get(msg["req"])
        if got is None:
            return
        fut, chunks = got
        chunks.append(msg["chunk"])
        if msg["done"] and not fut.done():
            fut.set_result((msg["status"], msg["ctype"], base64.b64decode("".join(chunks))))

    # ------------------------------------------------------------------ layouts
    def layout_name(self, screen: str | None) -> list[str]:
        """Candidates for a screen (id or name): its chosen layout, its name, then "default"."""
        out: list[str] = []
        s = next((x for x in self.screens.values() if screen and screen in (x.id, x.name)), None)
        if s and s.layout:
            out.append(s.layout)
        if screen and NAME_RE.match(screen):
            out.append(screen)
        if s and s.name and NAME_RE.match(s.name):
            out.append(s.name)
        out.append("default")
        return out

    async def read_layout(self, screen: str | None) -> tuple[str, Any] | None:
        for name in self.layout_name(screen):
            path = self.layout_dir / f"{name}.json"

            def read(p: Path = path) -> str | None:
                return p.read_text() if p.is_file() else None
            text = await self.hass.async_add_executor_job(read)
            if text is not None:
                return name, json.loads(text)
        return None

    async def write_layout(self, name: str, layout: Any) -> None:
        if not NAME_RE.match(name):
            raise ValueError("layout names are letters, digits, - and _")
        text = json.dumps(layout, ensure_ascii=False, separators=(",", ":"))
        path = self.layout_dir / f"{name}.json"

        def write() -> None:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        await self.hass.async_add_executor_job(write)
        if name not in self.layouts:
            self.layouts = sorted([*self.layouts, name])
        self._mtimes[name] = await self.hass.async_add_executor_job(lambda: path.stat().st_mtime)
        self.layout_changed(name)

    async def list_layouts(self) -> list[str]:
        def ls() -> list[str]:
            return sorted(p.stem for p in self.layout_dir.glob("*.json"))
        return await self.hass.async_add_executor_job(ls)

    @callback
    def watch_layout(self, name: str, fn: Callable[[], None]) -> Callable[[], None]:
        self._layout_watchers.setdefault(name, []).append(fn)

        @callback
        def unwatch() -> None:
            w = self._layout_watchers.get(name, [])
            if fn in w:
                w.remove(fn)
        return unwatch

    @callback
    def layout_changed(self, name: str) -> None:
        for fn in list(self._layout_watchers.get(name, [])):
            fn()

    # ------------------------------------------------------------------ server modules
    async def module(self, name: str) -> Any:
        """/config/pane/modules/<name>.py, imported (again when the file changed)."""
        if not NAME_RE.match(name):
            raise ValueError(f"bad module name: {name}")
        path = self.module_dir / f"{name}.py"
        async with self._module_lock:
            mtime = await self.hass.async_add_executor_job(lambda: path.stat().st_mtime if path.is_file() else None)
            if mtime is None:
                raise ValueError(f"no module {name} (put it in {path})")
            cached = self._modules.get(name)
            if cached and cached[0] == mtime:
                return cached[1]

            def load() -> Any:
                spec = importlib.util.spec_from_file_location(f"pane_modules.{name}", path)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                return mod
            mod = await self.hass.async_add_executor_job(load)
            self._modules[name] = (mtime, mod)
            _LOGGER.info("pane: loaded module %s", name)
            await self._activate(name, mod)
            return mod

    # A module can own real HA services and background work, so things outside Pane (pyscript, other dashboards) can use it:
    #   async def service_<name>(hass, data) -> dict | None   becomes the service pane.<name> (response optional)
    #   async def async_setup(hass) -> cleanup | None         runs when the module loads (timers…); cleanup when it reloads
    # Modules that have either are loaded when HA starts; a changed file is picked up on its next use (a service call too).
    async def _activate(self, name: str, mod: Any) -> None:
        await self._deactivate(name)
        from homeassistant.core import ServiceCall, SupportsResponse  # noqa: PLC0415
        names = {a[len("service_"):] for a in dir(mod) if a.startswith("service_") and callable(getattr(mod, a))}
        for svc in sorted(names):
            if svc in RESERVED_SERVICES or not NAME_RE.match(svc):
                _LOGGER.warning("pane: module %s: service name %s not allowed", name, svc)
                continue

            async def handle(call: ServiceCall, _svc: str = svc) -> Any:
                m = await self.module(name)                         # the current file, reloaded if it changed
                fn = getattr(m, f"service_{_svc}", None)
                if fn is None:
                    raise ValueError(f"modules/{name}.py no longer has service_{_svc}")
                r = await fn(self.hass, dict(call.data))
                return r if call.return_response else None
            self.hass.services.async_register(DOMAIN, svc, handle, supports_response=SupportsResponse.OPTIONAL)
            self._mod_services.setdefault(name, set()).add(svc)
        setup = getattr(mod, "async_setup", None)
        if setup is not None:
            try:
                self._mod_cleanup[name] = await setup(self.hass)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("pane: module %s: async_setup failed", name)

    async def _deactivate(self, name: str) -> None:
        stop = self._mod_cleanup.pop(name, None)
        if stop is not None:
            try:
                r = stop()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # noqa: BLE001
                _LOGGER.exception("pane: module %s: cleanup failed", name)
        for svc in self._mod_services.pop(name, set()):
            self.hass.services.async_remove(DOMAIN, svc)

    async def start_modules(self) -> None:
        """At HA start: load the modules that own services or background work."""
        def scan() -> list[str]:
            out = []
            for p in sorted(self.module_dir.glob("*.py")):
                try:
                    src = p.read_text(encoding="utf-8")
                except OSError:
                    continue
                if NAME_RE.match(p.stem) and ("\nasync def service_" in src or "\nasync def async_setup(" in src):
                    out.append(p.stem)
            return out
        for name in await self.hass.async_add_executor_job(scan):
            try:
                await self.module(name)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("pane: loading module %s failed", name)

    async def forget_modules(self) -> None:
        for name in list(self._modules):
            await self._deactivate(name)
        self._modules.clear()
        await self.start_modules()

    async def function(self, ref: str, kind: str) -> Callable:
        """"music.sessions" → modules/music.py's feed_sessions (kind "feed") or action_sessions (kind "action")."""
        mod_name, _, fn = ref.partition(".")
        if not fn:
            raise ValueError(f"{kind} names are module.name: {ref}")
        mod = await self.module(mod_name)
        f = getattr(mod, f"{kind}_{fn}", None)
        if f is None:
            raise ValueError(f"modules/{mod_name}.py has no {kind}_{fn}")
        return f


class FeedContext:
    """What a feed function gets: hass, its args, push(value) to send a new value, and helpers."""

    def __init__(self, hass: HomeAssistant, args: dict, push: Callable[[Any], None]) -> None:
        self.hass = hass
        self.args = args
        self._push = push
        self._cleanups: list[Callable[[], None]] = []
        self._last: str | None = None
        self.started = time.monotonic()

    def push(self, value: Any) -> None:
        """Send [value] to the screen (skipped when it equals the last one sent)."""
        try:
            text = json.dumps(value, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = None
        if text is not None and text == self._last:
            return
        self._last = text
        self._push(value)

    def on_cleanup(self, fn: Callable[[], None]) -> None:
        """Run [fn] when the screen stops listening (unsubscribe listeners, cancel timers)."""
        self._cleanups.append(fn)

    def close(self) -> None:
        for fn in self._cleanups:
            try:
                fn()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("pane feed cleanup failed")
        self._cleanups.clear()
