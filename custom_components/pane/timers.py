"""Timers on screens: HA's own Assist timers ("set a pasta timer for 10 minutes"), shown and run from a Pane tablet.

HA only offers timers to a voice request from a device that can show them. Each screen's device registers as one here,
so its Assist requests (Pane passes its device id) can start, change and cancel timers, and every change goes to the
screen: {"cmd": "timers", "timers": [{id, name, left, total, active}], "ringing": [{name}], "event": {"type", "id", "name"},
"recent": [{name, secs}] (timers set lately, most used first, not a recipe's)}.
The screen's own buttons (start, +1 min, cancel, pause) go through the pane/timer/* commands to the same timers, so
voice and touch always agree. HA keeps the timers; a tablet that reconnects gets the current list.

Durable: HA keeps its timers only in memory, so this saves them (when each ends, or how long a paused one has left)
and starts them again when the screen reconnects after a restart. One that ran out meanwhile rings then. Finished
timers ring until the screen says stop (pane/timer/stop) or 5 minutes pass, so a tablet that restarts mid-ring rings on.
"""

from __future__ import annotations

import inspect
import logging
import time
from datetime import timedelta
from typing import Any, Callable

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
SHORTEST = 30                    # shorter timers aren't kept as 'set lately'
RING_FOR = 300          # seconds a finished timer rings unless stopped (as the app's own limit)
HALF_LIFE = 21 * 86400  # a use counts half as much three weeks on (what's set lately ranks first)
FORGET = 90 * 86400     # a timer not set in three months drops off the list
RECENT_MAX = 12


def _manager(hass: HomeAssistant) -> Any:
    try:
        from homeassistant.components.intent.const import TIMER_DATA
    except ImportError:
        return None
    return hass.data.get(TIMER_DATA)


class ScreenTimers:
    """One registration per screen device; pushes the device's timers to the screen."""

    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.registered: dict[str, Callable[[], None]] = {}   # screen id -> unregister
        self.device_of: dict[str, str] = {}                     # screen id -> device id
        self.timers: dict[str, dict[str, Any]] = {}             # screen id -> timer id -> TimerInfo
        self.totals: dict[str, float] = {}                      # timer id -> its full length, for restarted ones
        self.ringing: dict[str, list[dict[str, Any]]] = {}      # screen id -> [{name, at}] finished, not stopped
        self.saved: dict[str, list[dict[str, Any]]] = {}        # screen id -> timers to start again when it connects
        self.recent: dict[str, list[dict[str, Any]]] = {}       # screen id -> [{name, secs, at, score}] timers set lately
        self.restoring = False
        self.store: Store = Store(hass, 1, "pane.timers")

    async def load(self) -> None:
        data = await self.store.async_load() or {}
        self.saved = data.get("timers", {})
        self.ringing = data.get("ringing", {})
        self.recent = data.get("recent", {})

    @callback
    def save(self) -> None:
        self.store.async_delay_save(self._data, 1)

    def _data(self) -> dict[str, Any]:
        now = time.time()
        timers = {sid: list(ts) for sid, ts in self.saved.items()}
        for sid, ts in self.timers.items():
            if sid in self.saved:
                continue
            timers[sid] = [{"name": t.name or "", "total": self.total(t), "active": t.is_active,
                            "left": t.seconds_left, "end": now + t.seconds_left} for t in ts.values()]
        return {"timers": timers, "ringing": self.ringing, "recent": self.recent}

    @callback
    def used(self, sid: str, t: Any) -> None:
        """A timer was started (voice or touch): remember it, for the screen's "set lately" buttons. A recipe's own
        timer isn't one (it belongs to the recipe), nor a timer restarted after HA restarted."""
        if self.restoring:
            return
        name = (t.name or "").strip()
        secs = int(round(self.total(t)))
        rs = self.hass.data.get("pane_recipes")
        if name and rs is not None:
            from .recipes import _short
            if name.lower() in {_short(r.get("title", "")).lower() for r in rs.saved.values()}:
                return
        if secs < SHORTEST:                     # a few seconds: a test or a slip, not one to offer again
            return
        now = time.time()
        key = name.lower() or f"{secs}s"
        lst = [r for r in self.recent.get(sid, []) if now - r["at"] < FORGET]
        old = next((r for r in lst if (r["name"].lower() or f"{r['secs']}s") == key), None)
        if old:
            lst.remove(old)
        score = (old["score"] * 0.5 ** ((now - old["at"]) / HALF_LIFE) if old else 0) + 1
        lst.append({"name": name, "secs": secs, "at": now, "score": score})
        self.recent[sid] = lst

    def recent_list(self, sid: str) -> list[dict[str, Any]]:
        """Most used lately first: [{name, secs}]."""
        now = time.time()
        lst = [r for r in self.recent.get(sid, []) if now - r["at"] < FORGET and r["secs"] >= SHORTEST]
        lst.sort(key=lambda r: r["score"] * 0.5 ** ((now - r["at"]) / HALF_LIFE), reverse=True)
        return [{"name": r["name"], "secs": r["secs"]} for r in lst[:RECENT_MAX]]

    def total(self, t: Any) -> float:
        return max(self.totals.get(t.id, 0), getattr(t, "created_seconds", t.seconds))

    @callback
    def restore(self, sid: str, device: str) -> None:
        """After a restart: start this screen's saved timers again with the time they have left."""
        saved = self.saved.pop(sid, None)
        if not saved:
            return
        mgr, now = _manager(self.hass), time.time()
        for t in saved:
            left = int(round(t["end"] - now)) if t.get("active", True) else int(t.get("left", 0))
            if left <= 0:                                       # it ran out while HA was down: ring now
                self.ringing.setdefault(sid, []).append({"name": t.get("name", ""), "at": now})
                continue
            try:
                self.restoring = True
                tid = mgr.start_timer(device, left // 3600, left % 3600 // 60, left % 60, self.hass.config.language,
                                      name=t.get("name") or None)
                self.totals[tid] = t.get("total", left)
                if not t.get("active", True):
                    self.hass.async_create_task(_call(mgr, ("async_pause_timer", "pause_timer"), tid))
            except Exception:  # noqa: BLE001
                _LOGGER.exception("pane: couldn't restart a timer on %s", sid)
            finally:
                self.restoring = False
        self.save()

    @callback
    def stop_ringing(self, sid: str) -> None:
        if self.ringing.pop(sid, None):
            self.save()
            self.push(sid)

    @callback
    def attach(self, sid: str) -> str | None:
        """Make the screen's device a timer device (once). Returns its device id, or None if HA can't do timers yet."""
        if sid in self.registered:
            self.restore(sid, self.device_of[sid])
            return self.device_of[sid]
        s = self.hub.screens.get(sid)
        dev = self.hub.device(s) if s else None
        if dev is None or _manager(self.hass) is None:
            return None
        from homeassistant.components.intent import async_register_timer_handler

        @callback
        def handler(event_type: Any, timer: Any) -> None:
            self.on_timer(sid, event_type, timer)

        try:
            self.registered[sid] = async_register_timer_handler(self.hass, dev.id, handler)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("pane: couldn't make %s a timer device", sid)
            return None
        self.device_of[sid] = dev.id
        self.restore(sid, dev.id)
        return dev.id

    @callback
    def on_timer(self, sid: str, event_type: Any, timer: Any, ring: bool = True) -> None:
        """A timer of the screen's changed. [ring] False: one of its voice device's (voice_link.py), which rings itself."""
        mine = self.timers.setdefault(sid, {})
        kind = str(event_type)
        if kind in ("cancelled", "finished"):
            mine.pop(timer.id, None)
            self.totals.pop(timer.id, None)
            if kind == "finished" and ring:
                self.ringing.setdefault(sid, []).append({"name": timer.name or "", "at": time.time()})
        else:
            mine[timer.id] = timer
            if kind == "started":
                self.used(sid, timer)
        self.save()
        self.push(sid, {"type": kind if ring or kind != "finished" else "cancelled", "id": timer.id, "name": timer.name or ""})

    def item(self, t: Any) -> dict[str, Any]:
        return {"id": t.id, "name": t.name or "", "left": t.seconds_left, "total": self.total(t), "active": t.is_active}

    @callback
    def push(self, sid: str, event: dict | None = None) -> None:
        now = time.time()
        ring = [r for r in self.ringing.get(sid, []) if now - r.get("at", now) < RING_FOR]
        if ring:
            self.ringing[sid] = ring
        else:
            self.ringing.pop(sid, None)
        cmd: dict[str, Any] = {"cmd": "timers", "timers": [self.item(t) for t in self.timers.get(sid, {}).values()],
                               "ringing": [{"name": r.get("name", "")} for r in ring], "recent": self.recent_list(sid)}
        if event:
            cmd["event"] = event
        self.hub.command(cmd, sid)

    @callback
    def screen_for_timer(self, timer_id: str) -> str | None:
        return next((sid for sid, ts in self.timers.items() if timer_id in ts), None)


def _timers(hass: HomeAssistant) -> ScreenTimers:
    return hass.data["pane_timers"]


async def setup(hass: HomeAssistant, hub: Any) -> ScreenTimers:
    st = ScreenTimers(hass, hub)
    await st.load()
    hass.data["pane_timers"] = st
    for cmd in (ws_timer_start, ws_timer_change, ws_timer_stop):
        websocket_api.async_register_command(hass, cmd)
    return st


async def _call(mgr: Any, names: tuple[str, ...], *args: Any) -> None:
    """The timer manager's methods are async in newer HA, plain in older: whichever this HA has."""
    for n in names:
        fn = getattr(mgr, n, None)
        if fn is not None:
            r = fn(*args)
            if inspect.isawaitable(r):
                await r
            return
    raise AttributeError(names[0])


@websocket_api.websocket_command({vol.Required("type"): "pane/timer/start", vol.Required("screen_id"): str,
                                  vol.Required("seconds"): vol.All(vol.Coerce(int), vol.Range(min=1, max=86_400)),
                                  vol.Optional("name"): vol.Any(str, None)})
@websocket_api.async_response
async def ws_timer_start(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A timer started from the screen (its quick-start buttons)."""
    st, mgr = _timers(hass), _manager(hass)
    device = st.attach(msg["screen_id"])
    if device is None or mgr is None:
        connection.send_error(msg["id"], "unavailable", "Timers aren't ready on this screen yet")
        return
    s = int(msg["seconds"])
    tid = mgr.start_timer(device, s // 3600, s % 3600 // 60, s % 60, hass.config.language, name=(msg.get("name") or None))
    connection.send_result(msg["id"], {"id": tid})


@websocket_api.websocket_command({vol.Required("type"): "pane/timer/change", vol.Required("timer_id"): str,
                                  vol.Required("do"): vol.In(["add", "cancel", "pause", "resume"]),
                                  vol.Optional("seconds", default=60): vol.Coerce(int)})
@websocket_api.async_response
async def ws_timer_change(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """+time (or -time), cancel, pause or resume one of a screen's timers."""
    st, mgr = _timers(hass), _manager(hass)
    tid = msg["timer_id"]
    if mgr is None or st.screen_for_timer(tid) is None:      # only timers that belong to a screen
        connection.send_error(msg["id"], "not_found", "That timer has already finished")
        return
    try:
        if msg["do"] == "add":
            sec = msg["seconds"]                     # negative takes time off
            if hasattr(mgr, "async_add_time"):
                await mgr.async_add_time(tid, timedelta(seconds=sec))
            elif sec >= 0:
                mgr.add_time(tid, sec)
            else:
                mgr.remove_time(tid, -sec)
        elif msg["do"] == "cancel":
            await _call(mgr, ("async_cancel_timer", "cancel_timer"), tid)
        elif msg["do"] == "pause":
            await _call(mgr, ("async_pause_timer", "pause_timer"), tid)
        else:
            await _call(mgr, ("async_unpause_timer", "unpause_timer"), tid)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("pane timer %s %s: %s", msg["do"], tid, e)
        connection.send_error(msg["id"], "failed", str(e))
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "pane/timer/stop", vol.Required("screen_id"): str})
@callback
def ws_timer_stop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The screen silenced its finished timers (Stop, or "stop")."""
    _timers(hass).stop_ringing(msg["screen_id"])
    connection.send_result(msg["id"])


__all__ = ["DOMAIN", "ScreenTimers", "setup"]
