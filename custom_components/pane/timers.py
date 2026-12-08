"""Timers on screens: HA's own Assist timers ("set a pasta timer for 10 minutes"), shown and run from a Pane tablet.

HA only offers timers to a voice request from a device that can show them. Each screen's device registers as one here,
so its Assist requests (Pane passes its device id) can start, change and cancel timers, and every change goes to the
screen: {"cmd": "timers", "timers": [{id, name, left, total, active}], "event": {"type", "id", "name"}}.
The screen's own buttons (start, +1 min, cancel, pause) go through the pane/timer/* commands to the same timers, so
voice and touch always agree. HA keeps the timers; a tablet that reconnects gets the current list.
"""

from __future__ import annotations

import inspect
import logging
from datetime import timedelta
from typing import Any, Callable

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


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

    @callback
    def attach(self, sid: str) -> str | None:
        """Make the screen's device a timer device (once). Returns its device id, or None if HA can't do timers yet."""
        if sid in self.registered:
            return self.device_of[sid]
        s = self.hub.screens.get(sid)
        dev = self.hub.device(s) if s else None
        if dev is None or _manager(self.hass) is None:
            return None
        from homeassistant.components.intent import async_register_timer_handler

        @callback
        def handler(event_type: Any, timer: Any) -> None:
            mine = self.timers.setdefault(sid, {})
            kind = str(event_type)
            if kind in ("cancelled", "finished"):
                mine.pop(timer.id, None)
            else:
                mine[timer.id] = timer
            self.push(sid, {"type": kind, "id": timer.id, "name": timer.name or ""})

        try:
            self.registered[sid] = async_register_timer_handler(self.hass, dev.id, handler)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("pane: couldn't make %s a timer device", sid)
            return None
        self.device_of[sid] = dev.id
        return dev.id

    @staticmethod
    def item(t: Any) -> dict[str, Any]:
        return {"id": t.id, "name": t.name or "", "left": t.seconds_left, "total": getattr(t, "created_seconds", t.seconds),
                "active": t.is_active}

    @callback
    def push(self, sid: str, event: dict | None = None) -> None:
        cmd: dict[str, Any] = {"cmd": "timers", "timers": [self.item(t) for t in self.timers.get(sid, {}).values()]}
        if event:
            cmd["event"] = event
        self.hub.command(cmd, sid)

    @callback
    def screen_for_timer(self, timer_id: str) -> str | None:
        return next((sid for sid, ts in self.timers.items() if timer_id in ts), None)


def _timers(hass: HomeAssistant) -> ScreenTimers:
    return hass.data["pane_timers"]


def setup(hass: HomeAssistant, hub: Any) -> ScreenTimers:
    st = ScreenTimers(hass, hub)
    hass.data["pane_timers"] = st
    for cmd in (ws_timer_start, ws_timer_change):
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


__all__ = ["DOMAIN", "ScreenTimers", "setup"]
