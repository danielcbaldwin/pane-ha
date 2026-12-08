"""Updating the integration without restarting Home Assistant.

A restart drops every screen for half a minute and makes the whole house "unavailable" while HA starts, so the parts
that change often (the photo frame, recipes and their voice, timers) reload their code in place instead: when their
files change (HACS put a new version in) or on the pane.reload_code service. Their live state (open recipes, running
timers, the frame's history) carries over to the new code, and screens stay connected.

The rest (this package's __init__, hub, the screens' entities, pairing) still needs a restart; a change there is
said in the log and a notification, and HA is never restarted from here.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
HERE = Path(__file__).parent
# reloaded in this order (each after what it uses)
LIVE = ["recipe_math", "recipe_voice", "recipes", "recipe_phone", "recipe_manage", "timers", "photos", "cast", "recipe_search", "voice_link", "voice_guard", "answers"]
KEEP = ["__init__", "hub", "const", "pair", "reload", "screen", "sensor", "binary_sensor", "select", "number", "switch",
        "button", "text", "update", "media_player", "config_flow", "diagnostics"]
SETTLE = int(os.environ.get("PANE_RELOAD_SETTLE", "20"))   # seconds files must be untouched before a reload
# the live objects and what of them is tied to the old code (never carried over)
OBJECTS = {"timers": ("pane_timers", {"hass", "hub", "registered"}),
           "recipes": ("pane_recipes", {"hass", "hub"}),
           "recipe_phone": ("pane_recipe_phones", {"hass", "rs"}),
           "photos": ("pane_photos", {"hass", "hub"}),
           "cast": ("pane_casts", {"hass"}),
           "answers": ("pane_answers", {"hass", "hub", "finder"})}


def _sums(names: list[str]) -> dict[str, str]:
    out = {}
    for n in names:
        p = HERE / f"{n}.py"
        if p.is_file():
            out[n] = hashlib.sha1(p.read_bytes()).hexdigest()
    return out


def _all_py() -> list[str]:
    return sorted(p.stem for p in HERE.glob("*.py"))


async def remember(hass: HomeAssistant) -> None:
    """At start: what the running code is."""
    hass.data["pane_code"] = await hass.async_add_executor_job(_sums, _all_py())


async def check(hass: HomeAssistant) -> None:
    """Every minute: new files? Reload the live parts; tell about the rest."""
    was = hass.data.get("pane_code")
    if was is None:
        return
    now = await hass.async_add_executor_job(_sums, _all_py())
    if now == was:
        return
    if await hass.async_add_executor_job(_settling):
        return                                            # files still being written (an update): next minute
    changed = sorted(n for n in set(now) | set(was) if now.get(n) != was.get(n))
    live = [n for n in changed if n in LIVE]
    other = [n for n in changed if n not in LIVE]
    if live:
        await reload_code(hass)
    if other and other != hass.data.get("pane_code_told"):
        hass.data["pane_code_told"] = other
        _LOGGER.warning("pane: updated files that only take effect after a Home Assistant restart: %s", ", ".join(other))
        from homeassistant.components import persistent_notification
        persistent_notification.async_create(
            hass, "Part of the Pane update (" + ", ".join(other) + ") takes effect at the next Home Assistant restart. "
            "Nothing is broken meanwhile; restart when it suits you.", "Pane", "pane_restart_later")
    hass.data["pane_code"] = {**now, **{n: was[n] for n in other if n in was}}   # the rest is still the old code


def _settling() -> bool:
    """A file here changed in the last SETTLE seconds: an update is still writing them."""
    now = time.time()
    return any(now - p.stat().st_mtime < SETTLE for p in HERE.glob("*.py"))


def _broken() -> str | None:
    """Why the live parts' new code can't load (a file missing or not Python), or None. Checked before anything of the
    running code is taken down."""
    for n in LIVE:
        p = HERE / f"{n}.py"
        try:
            compile(p.read_bytes(), str(p), "exec")
        except (OSError, SyntaxError, ValueError) as e:
            return f"{n}.py: {e}"
    return None


async def reload_code(hass: HomeAssistant) -> list[str]:
    """Load the new code of the live parts and move their state over. Screens stay connected."""
    hub = hass.data[DOMAIN]
    pkg = __package__
    why = await hass.async_add_executor_job(_broken)
    if why:
        _LOGGER.warning("pane: not reloading the code yet (%s); the running code stays", why)
        return []
    old = {k: hass.data.get(key) for k, (key, _skip) in OBJECTS.items()}
    for un in hass.data.pop("pane_unsub", []):            # listeners and sentence triggers of the old code
        try:
            un()
        except Exception:  # noqa: BLE001
            pass
    rv = sys.modules.get(f"{pkg}.recipe_voice")
    if rv is not None:                                    # its intents come back with the new code
        from homeassistant.helpers import intent
        for name in getattr(rv, "HANDLERS", {}):
            intent.async_remove(hass, name)
    st = old.get("timers")
    if st is not None:                                    # timer handlers go with the old code
        for un in list(st.registered.values()):
            try:
                un()
            except Exception:  # noqa: BLE001
                pass
        st.registered.clear()
    mods = [sys.modules.get(f"{pkg}.{n}") for n in LIVE]

    def load() -> None:
        for m in mods:
            if m is not None:
                importlib.reload(m)
    try:
        await hass.async_add_executor_job(load)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("pane: the new code didn't load; keeping what runs (restart to recover)")
        hass.data.pop("pane_code", None)                  # don't try again every minute
        return []
    from . import answers, cast, photos, recipe_phone, recipes, timers

    st2 = await timers.setup(hass, hub)
    _adopt(st2, st, OBJECTS["timers"][1])
    for sid, s in list(hub.screens.items()):
        if getattr(s, "connected", False):
            st2.attach(sid)                               # the screen's device runs timers again, new handler
    rs = await recipes.setup(hass, hub)
    _adopt(rs, old.get("recipes"), OBJECTS["recipes"][1])
    ph_old = old.get("recipe_phone")
    phones = recipe_phone.setup(hass, rs)
    _adopt(phones, ph_old, OBJECTS["recipe_phone"][1])
    ph = await photos.setup(hass, hub)
    _adopt(ph, old.get("photos"), OBJECTS["photos"][1])
    cs = await cast.setup(hass)
    _adopt(cs, old.get("cast"), OBJECTS["cast"][1])
    an = await answers.setup(hass, hub)
    _adopt(an, old.get("answers"), OBJECTS["answers"][1])
    hass.data["pane_code"] = await hass.async_add_executor_job(_sums, _all_py())
    _LOGGER.info("pane: reloaded %s without a restart", ", ".join(LIVE))
    return LIVE


def _adopt(new: Any, old: Any, skip: set[str]) -> None:
    """The new object takes over the old one's state (what both versions have)."""
    if old is None:
        return
    for k, v in vars(old).items():
        if k not in skip and k in vars(new):
            setattr(new, k, v)
