"""Looking after the saved recipes: HA's "Recipes" page (www/recipes.js, in the sidebar, for everyone signed in).

A list with pictures; open one to change its name, servings, ingredients (one a line) and steps (one a paragraph),
or delete it. The screens' lists and any open copy follow at once.

  pane/recipes/list                          -> [{id, title, image, servings, source, ingredients, steps}]
  pane/recipes/get     {recipe}                  -> {id, title, servings, source, url, image, ingredients: [lines], steps: [texts]}
  pane/recipes/update  {recipe, title, servings, ingredients: [lines], steps: [texts]} -> the recipe as saved
  pane/recipes/delete  {recipe}
"""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant.components import panel_custom, websocket_api
from homeassistant.core import HomeAssistant, callback

from . import recipe_math as rm

PANEL = "pane-recipes"
_TIME = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:-|to)?\s*(?:\d+\s*)?(hours?|hrs?|minutes?|mins?)\b", re.I)


def _timer(text: str) -> int | None:
    """A step's timer from its words ("bake for 25 minutes"): the first time it names."""
    m = _TIME.search(text)
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    secs = int(n * (3600 if m.group(2).lower().startswith("h") else 60))
    return secs if 0 < secs <= 86_400 else None


def edited(old: dict, title: str, servings: int, lines: list[str], steps: list[str]) -> dict:
    """The recipe with what was typed: ingredient lines read again (an unchanged line keeps what it had), steps' timers
    kept where the words didn't change, else found in them."""
    was_ing = {rm.line(i): i for i in old.get("ingredients", [])}
    was_step = {s.get("text", ""): s for s in old.get("steps", [])}
    ings = []
    for ln in (x.strip() for x in lines):
        if ln:
            ings.append(was_ing.get(ln) or rm.parse_line(ln))
    sts = []
    for t in (" ".join(x.split()) for x in steps):
        if t:
            prev = was_step.get(t)
            sts.append({"text": t, "timer_seconds": prev.get("timer_seconds") if prev else _timer(t)})
    new = rm.clean({**old, "title": title.strip() or old.get("title", "Recipe"), "servings": servings,
                    "ingredients": ings, "steps": sts})
    return {**old, **new}


def _rs(hass: HomeAssistant) -> Any:
    return hass.data["pane_recipes"]


def setup(hass: HomeAssistant) -> None:
    for cmd in (ws_list, ws_get, ws_update, ws_delete):
        websocket_api.async_register_command(hass, cmd)


async def register_panel(hass: HomeAssistant, version: str) -> None:
    try:
        await panel_custom.async_register_panel(hass, frontend_url_path=PANEL, webcomponent_name="pane-recipes",
                                                sidebar_title="Recipes", sidebar_icon="mdi:chef-hat",
                                                module_url=f"/pane/recipes.js?v={version}", require_admin=False)
    except ValueError:      # already there
        pass


@websocket_api.websocket_command({vol.Required("type"): "pane/recipes/list"})
@callback
def ws_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    from .recipes import image_src
    rs = _rs(hass)
    out = [{"id": rid, "title": r.get("title", ""), "image": image_src(r), "servings": r.get("servings", 4),
            "source": r.get("source", ""), "ingredients": len(r.get("ingredients", [])), "steps": len(r.get("steps", [])),
            "created": r.get("created", "")} for rid, r in rs.saved.items()]
    out.sort(key=lambda r: r["title"].lower())
    connection.send_result(msg["id"], out)


@websocket_api.websocket_command({vol.Required("type"): "pane/recipes/get", vol.Required("recipe"): str})
@callback
def ws_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    from .recipes import image_src
    r = _rs(hass).saved.get(msg["recipe"])
    if r is None:
        connection.send_error(msg["id"], "not_found", "That recipe isn't there any more.")
        return
    connection.send_result(msg["id"], {"id": msg["recipe"], "title": r.get("title", ""), "servings": r.get("servings", 4),
                                       "source": r.get("source", ""), "url": r.get("url", ""), "image": image_src(r),
                                       "ingredients": [rm.line(i) for i in r.get("ingredients", [])],
                                       "steps": [s.get("text", "") for s in r.get("steps", [])]})


@websocket_api.websocket_command({vol.Required("type"): "pane/recipes/update", vol.Required("recipe"): str,
                                  vol.Required("title"): vol.All(str, vol.Length(max=120)),
                                  vol.Required("servings"): vol.All(vol.Coerce(int), vol.Range(min=1, max=99)),
                                  vol.Required("ingredients"): vol.All([vol.All(str, vol.Length(max=300))], vol.Length(max=200)),
                                  vol.Required("steps"): vol.All([vol.All(str, vol.Length(max=3000))], vol.Length(max=100))})
@callback
def ws_update(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    rs = _rs(hass)
    old = rs.saved.get(msg["recipe"])
    if old is None:
        connection.send_error(msg["id"], "not_found", "That recipe isn't there any more.")
        return
    try:
        new = edited(old, msg["title"], msg["servings"], msg["ingredients"], msg["steps"])
    except ValueError:
        connection.send_error(msg["id"], "empty", "A recipe needs at least one ingredient or step.")
        return
    rs.saved[msg["recipe"]] = new
    for sid, o in rs.open.items():                 # a screen cooking it gets the new words
        if o.get("id") == msg["recipe"]:
            o["recipe"] = dict(new)
            n = len(new.get("steps", []))
            o["step"] = max(0, min(n - 1, int(o.get("step", 0))))
            rs.push(sid)
    rs.save()
    rs.push_lists()
    connection.send_result(msg["id"], {"id": msg["recipe"], "title": new["title"]})


@websocket_api.websocket_command({vol.Required("type"): "pane/recipes/delete", vol.Required("recipe"): str})
@callback
def ws_delete(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    rs = _rs(hass)
    if msg["recipe"] not in rs.saved:
        connection.send_error(msg["id"], "not_found", "That recipe isn't there any more.")
        return
    rs.do("", "delete", msg["recipe"])
    connection.send_result(msg["id"])
