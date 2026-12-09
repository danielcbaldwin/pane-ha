"""Recipes on screens: scan a recipe with the tablet's camera (or import one from a link), cook from it step by step,
keep the good ones. No recipe app: HA reads the photos with an AI Task entity, keeps the recipes, scales them and
drives the screen; the layout only draws.

- Scan: the screen sends each photo (pane/recipe/page, base64 in chunks, from a connected screen only), then
  pane/recipe/read. The photos go to <media>/pane-recipes/ just long enough for ai_task.generate_data to read them as
  attachments, then they're deleted.
- Cooking: each screen has one open recipe (servings, step). The screen's buttons (pane/recipe/do) and voice (intents
  below, for the screen whose device asked) change it; every change goes to the screen as
  {"cmd": "recipe", "recipe": {...view...} | None, "recipes": [...saved...], "scan": {"state", "message"}}.
- Scaling is done here, from the structured quantities (recipe_math), so "double" always reads the same.
- Saved recipes live in .storage/pane.recipes, shaped close to schema.org Recipe (pane.recipe_export gives JSON-LD).
- Voice: intents PaneRecipeNext/Previous/Repeat/Ingredients/Scale/Servings/Open/Timer, with sentence triggers so the
  default agent answers them locally ("next step", "read the ingredients", "make it 6 servings", "open the bobotie
  recipe"). A pipeline with an LLM agent needs "Prefer handling commands locally" for the triggers to run first.
- pane.recipe_import (url, screen): fetch a page, read its schema.org Recipe (else its text) with the same AI task.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import voluptuous as vol

from aiohttp import web

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from yarl import URL

from . import recipe_math as rm
from .const import DOMAIN, RECIPE_AI_TASK, RECIPE_SCREEN

_LOGGER = logging.getLogger(__name__)
MEDIA_SUB = "pane-recipes"
IMG_SUB = "pane-recipe-images"
MAX_PAGES = 8
MAX_PAGE_BYTES = 12 * 1024 * 1024
SIGNAL = "pane_recipes"

# what each screen sees when something goes wrong: plain words, never codes
SAY_UNREADABLE = "I couldn't find a recipe in that. Hold the page closer, in good light, and try again."
SAY_FAILED = "Reading the recipe didn't work this time. Please try again in a minute."
SAY_NO_READER = "The recipe reader isn't set up yet."
SAY_LINK = "I couldn't open that recipe link."
SAYINGS = (SAY_UNREADABLE, SAY_FAILED, SAY_NO_READER, SAY_LINK)

INSTRUCTIONS = """Read the recipe and return it as structured data. Several photos are pages of one recipe, in order.
Write everything in English, in short plain words a child could follow.

The family cooks in an American kitchen from European and South African recipes, so convert amounts to US kitchen units:
- Liquids (ml, l, SA cups of 250 ml, dl): cups, tbsp, tsp (15 ml = 1 tbsp, 5 ml = 1 tsp, 250 ml = 1 cup).
- Grams of flour, sugar, butter, rice, oats, cocoa and other dry or soft ingredients: cups or tbsp by their usual weight
  (125 g flour = 1 cup, 200 g sugar = 1 cup, 220 g brown sugar = 1 cup, 113 g butter = 1/2 cup = 1 stick, 15 g butter = 1 tbsp);
  round to amounts a cook would measure (1/4, 1/3, 1/2, 2/3, 3/4 cup).
- Grams of meat, fish, cheese, vegetables, fruit: oz or lb. Centimetres: inches.
- Oven and other temperatures: °F (gas marks too), rounded to 5°F.
- Amounts already in US units stay as they are.

Ingredients: qty is a number (0.5, not "1/2") or null when there is no amount ("salt to taste"); unit is one of cup, tbsp,
tsp, oz, lb, fl oz, pinch, clove, can, slice, or empty for things you count (2 eggs); item is the ingredient in plain words
("all-purpose flour", "eggs"); note is preparation ("finely chopped") or empty; original is the line exactly as printed,
in its own language and units.

Steps: in order, one or two short sentences each, imperative ("Mix the flour and sugar."). Use the converted US amounts
and keep the original in brackets where it matters, e.g. "Bake at 350°F (180°C) for 25 minutes." or "Add 1 cup milk
(250 ml)." timer_seconds: when the step says to bake, cook, simmer, boil, rest, chill or wait for a time, that time in
seconds (the shorter end of a range: "20-25 minutes" is 1200); otherwise null.

servings: how many people it serves (a number; a sensible guess if it isn't printed). title: the dish's name (keep dish
names such as bobotie or melktert as they are). source: the book, website or person it comes from if shown, else empty.
If there is no recipe, return an empty title and empty ingredients and steps."""

_TEXT = {"text": {}}
_NUM = {"number": {"mode": "box", "step": "any"}}
STRUCTURE = {
    "title": {"selector": _TEXT, "required": True, "description": "The dish's name"},
    "servings": {"selector": _NUM, "required": True, "description": "How many people it serves"},
    "ingredients": {"required": True, "description": "Every ingredient, in order", "selector": {"object": {"multiple": True, "fields": {
        "qty": {"selector": _NUM, "label": "Amount (a number, or null)"},
        "unit": {"selector": _TEXT, "required": True, "label": "US unit, or empty"},
        "item": {"selector": _TEXT, "required": True, "label": "Ingredient"},
        "note": {"selector": _TEXT, "required": True, "label": "Preparation, or empty"},
        "original": {"selector": _TEXT, "required": True, "label": "As printed"},
    }}}},
    "steps": {"required": True, "description": "The method, one step each", "selector": {"object": {"multiple": True, "fields": {
        "text": {"selector": _TEXT, "required": True, "label": "What to do"},
        "timer_seconds": {"selector": _NUM, "label": "Seconds to wait, or null"},
    }}}},
    "source": {"selector": _TEXT, "required": True, "description": "Where it's from, or empty"},
}
JSON_SHAPE = ('{"title": str, "servings": number, "ingredients": [{"qty": number|null, "unit": str, "item": str, '
              '"note": str, "original": str}], "steps": [{"text": str, "timer_seconds": number|null}], "source": str}')


def _now() -> str:
    return dt_util.utcnow().isoformat(timespec="seconds")


RECENT_MAX = 8
RECENT_DAYS = 14


class Recipes:
    """Saved recipes, each screen's open recipe, and the photos being read."""

    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.store: Store = Store(hass, 1, "pane.recipes")
        self.saved: dict[str, dict] = {}                 # id -> recipe
        self.open: dict[str, dict] = {}                  # screen id -> {"recipe", "id", "servings", "step"}
        self.recent: list[dict] = []                     # unsaved recipes cooked lately: [{"key", "recipe", "url", "at"}]
        self.chunks: dict[tuple[str, int], list[str]] = {}
        self.pages: dict[str, dict[int, Path]] = {}      # screen id -> page number -> file
        self.reading: dict[str, asyncio.Task] = {}
        self.ai_task = RECIPE_AI_TASK
        media = hass.config.media_dirs or {"local": "/media"}
        self.media_key = "local" if "local" in media else next(iter(media))
        self.dir = Path(media[self.media_key]) / MEDIA_SUB
        self.img_dir = Path(media[self.media_key]) / IMG_SUB       # the dishes' pictures (kept with their recipes)

    async def load(self) -> None:
        data = await self.store.async_load() or {}
        self.saved = data.get("recipes", {})
        self.open = data.get("open", {})
        self.recent = data.get("recent", [])
        self.ai_task = data.get("ai_task") or RECIPE_AI_TASK

        def tidy() -> None:                             # photos left behind by a restart mid-read
            if self.dir.is_dir():
                for f in self.dir.glob("*.jpg"):
                    f.unlink(missing_ok=True)
        await self.hass.async_add_executor_job(tidy)

    @callback
    def save(self) -> None:
        self.store.async_delay_save(lambda: {"recipes": self.saved, "open": self.open, "recent": self.recent,
                                             "ai_task": self.ai_task}, 1)

    # ------------------------------------------------------------------ screens
    def screen(self, who: str | None) -> str | None:
        """A screen's id from its id or name (or its device's name)."""
        if not who:
            return None
        w = who.strip().lower()
        for s in self.hub.screens.values():
            if w in (s.id.lower(), (s.name or "").lower(), s.title.lower(), self.hub.device_name(s).lower()):
                return s.id
        return None

    def default_screen(self) -> str | None:
        """The kitchen screen: one named that, else the one whose name has "kitchen" in it."""
        sid = self.screen(RECIPE_SCREEN)
        if sid:
            return sid
        for s in self.hub.screens.values():
            if any(RECIPE_SCREEN in (x or "").lower() for x in (s.name, s.title, self.hub.device_name(s))):
                return s.id
        return None

    def screen_for_device(self, device_id: str | None) -> str | None:
        """The screen that asked (by its HA device); else the one screen with a recipe open; else the kitchen."""
        if device_id:
            for s in self.hub.screens.values():
                dev = self.hub.device(s)
                if dev is not None and dev.id == device_id:
                    return s.id
            vl = self.hass.data.get("pane_voice")         # a voice device linked to a screen
            sid = vl.screen_for_device(device_id) if vl is not None else None
            if sid:
                return sid
        cooking = [sid for sid in self.open if sid in self.hub.screens]
        if len(cooking) == 1:
            return cooking[0]
        return self.default_screen()

    def connected(self, sid: str) -> bool:
        s = self.hub.screens.get(sid)
        return bool(s and s.connected)

    def listing(self) -> list[dict]:
        rs = sorted(self.saved.values(), key=lambda r: r.get("made") or r.get("created") or "", reverse=True)
        return [{"id": r["id"], "title": r["title"], "servings": r.get("servings", 4), "steps": len(r.get("steps", [])),
                 "ingredients": len(r.get("ingredients", [])), "image": image_src(r),
                 "find": " ".join([r.get("title", ""), r.get("source", ""), *[i.get("item", "") for i in r.get("ingredients", [])]]).lower()}
                for r in rs]

    def view(self, sid: str) -> dict | None:
        o = self.open.get(sid)
        if not o:
            return None
        r = o["recipe"]
        base = max(1, int(r.get("servings") or 4))
        servings = max(1, int(o.get("servings") or base))
        factor = servings / base
        steps = r.get("steps", [])
        step = max(0, min(int(o.get("step", 0)), max(0, len(steps) - 1)))
        return {
            "id": o.get("id") or "", "saved": bool(o.get("id")), "title": r.get("title", ""), "source": r.get("source", ""),
            "image": image_src(r),
            "servings": servings, "base": base, "scaled": factor != 1, "step": step, "count": len(steps),
            "ingredients": [{"text": rm.line(i, factor), "orig": i.get("original", "") if factor == 1 and
                             _differs(i.get("original", ""), rm.line(i)) else ""} for i in r.get("ingredients", [])],
            "steps": [{"text": s["text"], "timer": s.get("timer_seconds") or 0,
                       "timerLabel": f"Start {rm.duration_text(s['timer_seconds'])} timer" if s.get("timer_seconds") else "",
                       "oven": rm.oven(s["text"])}
                      for s in steps],
            "timerName": _short(r.get("title", "")),
        }

    @callback
    def push(self, sid: str, scan: dict | None = None, recipe: bool = True, show: bool = False) -> None:
        """show: bring cooking mode forward (a recipe opened, or voice moved it while the screen showed something else)."""
        cmd: dict[str, Any] = {"cmd": "recipe", "recipes": self.listing()}
        if recipe:
            cmd["recipe"] = self.view(sid)
            if show and cmd["recipe"] is not None:
                cmd["show"] = True
        if scan is not None:
            cmd["scan"] = scan
        self.hub.command(cmd, sid)
        if cmd.get("show"):                         # the recipe in front: an earlier answer or recipe list goes
            self.hub.command({"cmd": "run", "action": {"set": {"answer": None, "recipeFind": None, "recipeFindSel": None}}}, sid)
        self.push_recent(sid)

    @callback
    def push_lists(self) -> None:
        """The saved list changed: every screen gets it (their open recipes stay as they are)."""
        self.hub.command({"cmd": "recipe", "recipes": self.listing()})
        self.push_recent()

    # ------------------------------------------------------------------ recent: cooked, not saved
    def recent_listing(self) -> list[dict]:
        now = time.time()
        return [{"key": e["key"], "title": e["recipe"].get("title", ""), "image": image_src(e["recipe"]),
                 "servings": e["recipe"].get("servings", 4), "steps": len(e["recipe"].get("steps", [])),
                 "ingredients": len(e["recipe"].get("ingredients", [])), "source": e["recipe"].get("source", ""),
                 "days": int((now - e.get("at", now)) // 86_400)} for e in self.recent]

    @callback
    def push_recent(self, sid: str | None = None) -> None:
        """Screens get the recent list as ui('recipeRecent') (a run/set: no app change needed)."""
        self.hub.command({"cmd": "run", "action": {"set": {"recipeRecent": self.recent_listing()}}}, sid)

    @callback
    def remember_recent(self, recipe: dict, url: str | None) -> None:
        """An unsaved recipe was opened: first in the recent list (the same one moves up), at most RECENT_MAX, for
        RECENT_DAYS; one saved since isn't there."""
        now = time.time()
        k = (url or recipe.get("title", "")).lower()
        old = [e for e in self.recent if (e.get("url") or e["recipe"].get("title", "")).lower() == k]
        key = old[0]["key"] if old else uuid.uuid4().hex[:8]
        keep = [e for e in self.recent if e not in old and now - e.get("at", now) < RECENT_DAYS * 86_400]
        self.recent = [{"key": key, "recipe": {k2: v for k2, v in recipe.items() if k2 != "id"}, "url": url or "", "at": now},
                       *keep][:RECENT_MAX]
        for e in old + [e for e in keep if e not in self.recent]:
            self.drop_image(e["recipe"].get("image"))
        self.save()
        self.push_recent()

    @callback
    def forget_recent(self, key: str | None = None, url: str | None = None, title: str | None = None) -> None:
        gone = [e for e in self.recent if (key and e["key"] == key) or (url and e.get("url") == url) or
                (title and not e.get("url") and e["recipe"].get("title") == title)]
        if not gone:
            return
        self.recent = [e for e in self.recent if e not in gone]
        for e in gone:
            self.drop_image(e["recipe"].get("image"))
        self.save()
        self.push_recent()

    @callback
    def open_recipe(self, sid: str, recipe: dict, rid: str | None, url: str | None = None) -> None:
        self.open[sid] = {"recipe": recipe, "id": rid, "servings": recipe.get("servings", 4), "step": 0,
                          **({"url": url} if url else {})}
        if rid and rid in self.saved:
            self.saved[rid]["made"] = _now()
        self.save()
        self.push(sid, show=True)
        if not rid:
            self.remember_recent(recipe, url)           # cooked, not saved: back to it from the recent list

    @callback
    def store_recipe(self, recipe: dict, url: str | None = None) -> str:
        rid = f"{re.sub(r'[^a-z0-9]+', '-', recipe.get('title', 'recipe').lower()).strip('-')[:40] or 'recipe'}-{uuid.uuid4().hex[:4]}"
        self.saved[rid] = {**{k: v for k, v in recipe.items() if k != "id"}, "id": rid, "created": _now(),
                           **({"url": url} if url else {})}
        self.save()
        self.push_lists()
        return rid

    def find(self, what: str) -> str | None:
        """A saved recipe by id or (spoken) name."""
        if what in self.saved:
            return what
        return rm.best_match(what, {k: r.get("title", "") for k, r in self.saved.items()})

    # ------------------------------------------------------------------ what a screen (or voice) does
    @callback
    def do(self, sid: str, op: str, value: Any = None) -> str | None:
        """Change a screen's recipe. Returns what to say (voice), or None when there's nothing to act on."""
        if op == "open" and str(value or "").startswith("recent:"):
            e = next((e for e in self.recent if e["key"] == str(value)[7:]), None)
            if e is None:
                return None
            self.open_recipe(sid, dict(e["recipe"]), None, e.get("url") or None)
            return f"Here's {e['recipe'].get('title', 'the recipe')}."
        if op == "delete" and str(value or "").startswith("recent:"):
            self.forget_recent(key=str(value)[7:])
            return "Removed."
        if op == "open":
            rid = self.find(str(value or ""))
            if rid is None:
                return None
            self.open_recipe(sid, dict(self.saved[rid]), rid)
            return f"Here's {self.saved[rid]['title']}."
        if op == "delete":
            if value in self.saved:
                gone = self.saved.pop(value)
                self.drop_image(gone.get("image"))
                for o in self.open.values():
                    if o.get("id") == value:
                        o["id"] = None
                self.save()
                self.push_lists()
                for s in list(self.open):
                    self.push(s)
            return "Deleted."
        if op == "list":
            self.push(sid)
            return ""
        o = self.open.get(sid)
        if o is None:
            return None
        r = o["recipe"]
        n = len(r.get("steps", []))
        base = max(1, int(r.get("servings") or 4))
        if op == "close":
            del self.open[sid]
        elif op == "save":
            if not o.get("id"):
                o["id"] = self.store_recipe(r, url=o.get("url"))
                o["recipe"] = dict(self.saved[o["id"]])
                self.forget_recent(url=o.get("url"), title=r.get("title"))      # saved now: not "recent" any more
        elif op == "step":
            o["step"] = max(0, min(n - 1, int(o.get("step", 0)) + int(value or 1)))
        elif op == "goto":
            o["step"] = max(0, min(n - 1, int(value or 0)))
        elif op == "servings":
            o["servings"] = max(1, min(99, int(value)))
        elif op == "scale":
            o["servings"] = max(1, min(99, round(int(o.get("servings") or base) * float(value))))
        else:
            return None
        self.save()
        self.push(sid, show=op in ("step", "goto", "servings", "scale"))
        return ""

    # ------------------------------------------------------------------ reading a recipe (photos or a page's text)
    async def ai_read(self, attachments: list[dict] | None = None, text: str | None = None) -> dict:
        """Ask the recipe reader. Raises HomeAssistantError (with words for the screen) when it can't."""
        if self.hass.states.get(self.ai_task) is None:
            raise HomeAssistantError(SAY_NO_READER)
        instructions = INSTRUCTIONS + (f"\n\nThe recipe:\n{text}" if text else "")
        data: dict[str, Any] = {"task_name": "Read a recipe", "entity_id": self.ai_task, "instructions": instructions}
        if attachments:
            data["attachments"] = attachments
        try:
            res = await self.hass.services.async_call("ai_task", "generate_data", {**data, "structure": STRUCTURE},
                                                      blocking=True, return_response=True)
        except Exception as e:  # noqa: BLE001
            # a model or HA that can't do structured answers: ask for JSON words instead
            _LOGGER.warning("pane recipes: structured read failed (%s), asking for JSON text", e)
            try:
                res = await self.hass.services.async_call(
                    "ai_task", "generate_data",
                    {**data, "instructions": instructions + f"\n\nAnswer with only JSON shaped like {JSON_SHAPE}."},
                    blocking=True, return_response=True)
            except Exception as e2:  # noqa: BLE001
                _LOGGER.error("pane recipes: the recipe reader failed: %s", e2)
                raise HomeAssistantError(SAY_FAILED) from e2
        try:
            return rm.clean((res or {}).get("data"))
        except ValueError as e:
            raise HomeAssistantError(SAY_UNREADABLE) from e

    @callback
    def page_chunk(self, sid: str, page: int, chunk: str, done: bool) -> tuple[Path, bytes] | None:
        key = (sid, page)
        parts = self.chunks.setdefault(key, [])
        parts.append(chunk)
        if sum(len(p) for p in parts) > MAX_PAGE_BYTES * 4 // 3 + 16:
            self.chunks.pop(key, None)
            raise ValueError("too big")
        if not done:
            return None
        data = base64.b64decode("".join(self.chunks.pop(key)))
        if not data.startswith(b"\xff\xd8"):
            raise ValueError("not a JPEG")
        name = f"{re.sub(r'[^A-Za-z0-9]', '', sid)[:12] or 'screen'}-{uuid.uuid4().hex[:8]}-{page}.jpg"
        return self.dir / name, data

    async def write_page(self, sid: str, page: int, path: Path, data: bytes) -> None:
        def write() -> None:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        await self.hass.async_add_executor_job(write)
        old = self.pages.setdefault(sid, {}).get(page)
        self.pages[sid][page] = path
        if old and old != path:
            await self.hass.async_add_executor_job(lambda: old.unlink(missing_ok=True))

    async def drop_pages(self, sid: str) -> None:
        files = list(self.pages.pop(sid, {}).values())
        for k in [k for k in self.chunks if k[0] == sid]:
            self.chunks.pop(k, None)
        if files:
            await self.hass.async_add_executor_job(lambda: [f.unlink(missing_ok=True) for f in files])

    async def read_pages(self, key: str, count: int) -> dict:
        """Read the photos sent under key (a screen's id, or a phone's intake), pages 0..count-1, then delete them.
        Raises HomeAssistantError with words for the screen."""
        pages = self.pages.get(key, {})
        files = [pages[i] for i in range(count) if i in pages]
        try:
            if not files:
                raise HomeAssistantError(SAY_FAILED)
            att = [{"media_content_id": f"media-source://media_source/{self.media_key}/{MEDIA_SUB}/{f.name}",
                    "media_content_type": "image/jpeg"} for f in files]
            return await self.ai_read(attachments=att)
        except HomeAssistantError as e:
            raise HomeAssistantError(plain(e)) from e
        except Exception as e:
            _LOGGER.exception("pane recipes: reading photos failed")
            raise HomeAssistantError(SAY_FAILED) from e
        finally:
            await self.drop_pages(key)

    async def read_scan(self, sid: str, count: int) -> None:
        """Read the screen's photos, open the recipe there."""
        try:
            recipe = await self.read_pages(sid, count)
        except HomeAssistantError as e:
            self.push(sid, scan={"state": "failed", "message": str(e)}, recipe=False)
            return
        finally:
            self.reading.pop(sid, None)
        self.open_unsaved(sid, recipe)
        self.push(sid, scan={"state": "done", "message": ""}, show=True)

    @callback
    def open_unsaved(self, sid: str, recipe: dict) -> None:
        """A recipe just read (not kept until someone taps Save) open on the screen; the caller pushes."""
        self.open[sid] = {"recipe": recipe, "id": None, "servings": recipe["servings"], "step": 0}
        self.save()
        self.remember_recent(recipe, None)           # back to it from the recent list, unless it's saved

    async def _public(self, url: str) -> bool:
        """Only pages on the public internet: never an address in the house (the link is anyone's to give)."""
        import ipaddress
        import socket
        from urllib.parse import urlsplit
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        try:
            infos = await self.hass.loop.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                                     type=socket.SOCK_STREAM)
        except OSError:
            return False
        for info in infos:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
            if not ip.is_global:
                return False
        return bool(infos)

    async def fetch(self, url: str, accept: str, cap: int, ua: str | None = None) -> tuple[bytes, str, str]:
        """A public web address's body (redirects followed, every stop checked): (bytes, content type, charset)."""
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        async with asyncio.timeout(25):
            session = async_get_clientsession(self.hass)
            for _hop in range(6):                    # follow redirects ourselves: each stop must be public too
                if not await self._public(url):
                    raise HomeAssistantError(SAY_LINK)
                resp = await session.get(url, headers={"User-Agent": ua or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko)",
                                                       "Accept": accept}, allow_redirects=False)
                if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                    url = str(resp.url.join(URL(resp.headers["Location"])))
                    resp.release()
                    continue
                break
            else:
                raise HomeAssistantError(SAY_LINK)
            async with resp:
                resp.raise_for_status()
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(65536):    # the whole body (read() alone stops early)
                    raw += chunk
                    if len(raw) > cap:
                        break
                return bytes(raw), resp.content_type or "", resp.charset or "utf-8"

    async def import_url(self, url: str) -> dict:
        """A recipe from a web page: its schema.org Recipe if it has one, else its words, read by the AI. The dish's
        picture comes along when the page has one."""
        try:
            body, _ctype, charset = await self.fetch(url, "text/html,application/xhtml+xml", 6 * 1024 * 1024)
            page = body.decode(charset, errors="replace")
        except HomeAssistantError:
            raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("pane recipes: can't fetch a link: %s", e)
            raise HomeAssistantError(SAY_LINK) from e
        ld = rm.find_jsonld_recipe(page)
        text = rm.jsonld_text(ld) if ld else rm.page_text(page)
        try:
            recipe = await self.ai_read(text=text)
        except HomeAssistantError:
            if not ld:
                raise
            recipe = rm.jsonld_recipe(ld)              # the page's own recipe, units as it wrote them
        if not recipe.get("source"):
            recipe["source"] = re.sub(r"^https?://(www\.)?([^/]+).*$", r"\2", url)
        img = rm.page_image(page, ld, url)
        if img:
            key = await self.save_image(img)
            if key:
                recipe["image"] = key
        return recipe

    async def save_image(self, url: str) -> str | None:
        """Download a dish's picture, shrink it to screen size and keep it. Returns its key, or None (no picture is fine)."""
        key = hashlib.sha1(url.encode()).hexdigest()[:20]
        path = self.img_dir / f"{key}.jpg"
        if await self.hass.async_add_executor_job(path.exists):
            return key
        try:
            body, ctype, _cs = await self.fetch(url, "image/avif,image/webp,image/jpeg,image/png,image/*", 12 * 1024 * 1024)
        except Exception as e:  # noqa: BLE001
            _LOGGER.info("pane recipes: no picture from %s: %s", url.split("?")[0], e)
            return None

        def shrink() -> bool:
            import io

            from PIL import Image, ImageOps
            try:
                im = Image.open(io.BytesIO(body))
                im = ImageOps.exif_transpose(im).convert("RGB")
            except Exception:  # noqa: BLE001
                return False
            if min(im.size) < 200:                      # an icon, not a picture of the dish
                return False
            im.thumbnail((1400, 1400))
            self.img_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            im.save(tmp, "JPEG", quality=84, optimize=True)
            os.replace(tmp, path)
            return True
        return key if await self.hass.async_add_executor_job(shrink) else None

    @callback
    def drop_image(self, key: str | None) -> None:
        if not key or any(r.get("image") == key for r in self.saved.values()) or \
                any(o["recipe"].get("image") == key for o in self.open.values()) or \
                any(e["recipe"].get("image") == key for e in self.recent):
            return
        path = self.img_dir / f"{key}.jpg"
        self.hass.async_add_executor_job(lambda: path.unlink(missing_ok=True))

    async def set_image(self, rid: str, url: str | None) -> bool:
        """Give a saved recipe a picture: from [url], else from the page it came from."""
        r = self.saved[rid]
        img = url
        if not img and r.get("url"):
            try:
                body, _ctype, charset = await self.fetch(r["url"], "text/html,application/xhtml+xml", 6 * 1024 * 1024)
                page = body.decode(charset, errors="replace")
                img = rm.page_image(page, rm.find_jsonld_recipe(page), r["url"])
            except Exception as e:  # noqa: BLE001
                _LOGGER.info("pane recipes: can't read %s again: %s", r["url"], e)
        key = await self.save_image(img) if img else None
        if not key:
            return False
        old = r.get("image")
        r["image"] = key
        for o in self.open.values():
            if o.get("id") == rid:
                o["recipe"]["image"] = key
        self.save()
        if old and old != key:
            self.drop_image(old)
        self.push_lists()
        for sid, o in self.open.items():
            if o.get("id") == rid:
                self.push(sid)
        return True

    # ------------------------------------------------------------------ voice
    def say_step(self, sid: str) -> str:
        v = self.view(sid)
        if not v or not v["count"]:
            return "There's no recipe open."
        s = v["steps"][v["step"]]
        extra = f" It takes {rm.duration_text(s['timer'])}: say “start the timer” to time it." if s["timer"] else ""
        # a reminder of how much, for what the step names without amounts ("add the butter": "that's ½ cup butter")
        need = rm.mentioned(s["text"], self.open[sid]["recipe"].get("ingredients", []))[:4]
        if need:
            self.highlight(sid, need)
            extra = " You'll need " + "; ".join(v["ingredients"][n]["text"] for n in need) + "." + extra
        return rm.speakable(f"Step {v['step'] + 1}. {s['text']}{extra}")

    @callback
    def highlight(self, sid: str, idx: list[int]) -> None:
        """Light up ingredients on the screen for a while (the ones just spoken about)."""
        self.hub.command({"cmd": "recipe", "highlight": idx}, sid)

    def device_for_screen(self, sid: str) -> str | None:
        s = self.hub.screens.get(sid)
        dev = self.hub.device(s) if s else None
        return dev.id if dev else None


def image_src(r: dict) -> str:
    """Where a screen loads a recipe's picture ("" when it has none)."""
    return f"/api/pane/recipe_image/{r['image']}" if r.get("image") else ""


class RecipeImageView(HomeAssistantView):
    """A recipe's picture, for a signed-in screen."""

    url = "/api/pane/recipe_image/{key}"
    name = "api:pane:recipe_image"
    requires_auth = True
    cors_allowed = True       # a Nest Hub runs Pane inside HA's cast receiver (another origin)

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, key: str) -> web.StreamResponse:
        if not re.fullmatch(r"[0-9a-f]{20}", key):
            return web.Response(status=404)
        path = _recipes(self.hass).img_dir / f"{key}.jpg"
        if not await self.hass.async_add_executor_job(path.is_file):
            return web.Response(status=404)
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=604800"})


def plain(e: Exception) -> str:
    """What to show for an error: our own plain words, else the general "didn't work"."""
    return str(e) if str(e) in SAYINGS else SAY_FAILED


def _differs(original: str, shown: str) -> bool:
    """Show the printed line under ours only when it says something else (other units)."""
    a, b = rm.norm(original), rm.norm(shown)
    return bool(a) and a != b


def _short(title: str) -> str:
    """The timer's name: the dish, briefly."""
    t = re.sub(r"\(.*?\)", "", title).strip()
    return t[:24].rsplit(" ", 1)[0] if len(t) > 24 else t


def _recipes(hass: HomeAssistant) -> Recipes:
    return hass.data["pane_recipes"]


async def setup(hass: HomeAssistant, hub: Any) -> Recipes:
    rs = Recipes(hass, hub)
    await rs.load()
    hass.data["pane_recipes"] = rs
    if not hass.data.get("pane_view_recipe_image"):   # once per HA start (views can't be replaced)
        hass.http.register_view(RecipeImageView(hass))
        hass.data["pane_view_recipe_image"] = True
    for cmd in (ws_page, ws_read, ws_do, ws_hear):
        websocket_api.async_register_command(hass, cmd)
    _register_services(hass, rs)
    from . import recipe_manage, recipe_voice
    recipe_voice.setup(hass, rs)
    recipe_manage.setup(hass)                      # HA's Recipes page (edit, delete); here so a code reload brings it
    try:
        from homeassistant.loader import async_get_integration
        version = str((await async_get_integration(hass, DOMAIN)).version)
    except Exception:  # noqa: BLE001
        version = str(int(time.time()))
    await recipe_manage.register_panel(hass, version)
    return rs


# ---------------------------------------------------------------------- WebSocket (the screen)
def _check_screen(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> Recipes | None:
    rs = _recipes(hass)
    if not rs.connected(msg["screen_id"]):
        connection.send_error(msg["id"], "unknown_screen", "This screen isn't linked")
        return None
    return rs


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/page", vol.Required("screen_id"): str,
                                  vol.Required("page"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_PAGES - 1)),
                                  vol.Required("chunk"): str, vol.Optional("done", default=True): bool})
@websocket_api.async_response
async def ws_page(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A part of one scanned page (base64 JPEG). The last part (done) saves it."""
    rs = _check_screen(hass, connection, msg)
    if rs is None:
        return
    try:
        got = rs.page_chunk(msg["screen_id"], msg["page"], msg["chunk"], msg["done"])
        if got is not None:
            await rs.write_page(msg["screen_id"], msg["page"], *got)
    except (ValueError, OSError) as e:
        _LOGGER.warning("pane recipes: page from %s refused: %s", msg["screen_id"], e)
        connection.send_error(msg["id"], "bad_page", "That picture couldn't be used")
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/read", vol.Required("screen_id"): str,
                                  vol.Required("pages"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_PAGES))})
@callback
def ws_read(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Read the pages sent: answers at once; the result arrives as a recipe command (or scan "failed")."""
    rs = _check_screen(hass, connection, msg)
    if rs is None:
        return
    sid = msg["screen_id"]
    if sid not in rs.reading:
        rs.push(sid, scan={"state": "reading", "message": ""}, recipe=False)
        rs.reading[sid] = hass.async_create_task(rs.read_scan(sid, msg["pages"]))
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/do", vol.Required("screen_id"): str,
                                  vol.Required("op"): vol.In(["step", "goto", "servings", "scale", "save", "close",
                                                              "open", "delete", "list", "cancel"]),
                                  vol.Optional("value"): vol.Any(str, int, float, None)})
@websocket_api.async_response
async def ws_do(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    rs = _check_screen(hass, connection, msg)
    if rs is None:
        return
    sid = msg["screen_id"]
    if msg["op"] == "cancel":                # left the scan view: the photos sent so far go
        await rs.drop_pages(sid)
    else:
        try:
            rs.do(sid, msg["op"], msg.get("value"))
        except (TypeError, ValueError):
            connection.send_error(msg["id"], "invalid", "Not a number")
            return
    connection.send_result(msg["id"])


# ---------------------------------------------------------------------- services
def _register_services(hass: HomeAssistant, rs: Recipes) -> None:
    async def recipe_import(call: ServiceCall) -> dict:
        sid = rs.screen(call.data["screen"]) if call.data.get("screen") else rs.default_screen()
        url = call.data["url"]
        if not call.data.get("keep", True):           # "cook it now": opened, in the recent list, not saved
            if sid is None:
                raise ServiceValidationError(f"no screen '{call.data.get('screen') or RECIPE_SCREEN}'")
            recipe = await rs.import_url(url)
            rs.open_recipe(sid, recipe, None, url)
            return {"id": None, "title": recipe["title"], "screen": sid}
        recipe = await rs.import_url(url)
        rid = rs.store_recipe(recipe, url=url)       # chosen on purpose: kept
        rs.forget_recent(url=url)
        if sid is not None and call.data.get("open", True):
            rs.open_recipe(sid, dict(rs.saved[rid]), rid)
        return {"id": rid, "title": recipe["title"], "screen": sid}

    async def recipe_open(call: ServiceCall) -> None:
        sid = rs.screen(call.data["screen"]) if call.data.get("screen") else rs.default_screen()
        if sid is None:
            raise ServiceValidationError(f"no screen '{call.data.get('screen') or RECIPE_SCREEN}'")
        if rs.do(sid, "open", call.data["recipe"]) is None:
            raise ServiceValidationError(f"no saved recipe like '{call.data['recipe']}'")

    async def recipe_export(call: ServiceCall) -> dict:
        rid = rs.find(call.data["recipe"])
        if rid is None:
            raise ServiceValidationError(f"no saved recipe like '{call.data['recipe']}'")
        return rm.to_jsonld(rs.saved[rid])

    hass.services.async_register(DOMAIN, "recipe_import", recipe_import,
                                 vol.Schema({vol.Required("url"): vol.Url(), vol.Optional("screen"): str, vol.Optional("open"): bool,
                                             vol.Optional("keep"): bool}),
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "recipe_open", recipe_open,
                                 vol.Schema({vol.Required("recipe"): str, vol.Optional("screen"): str}))
    async def recipe_image(call: ServiceCall) -> dict:
        rid = rs.find(call.data["recipe"])
        if rid is None:
            raise ServiceValidationError(f"no saved recipe like '{call.data['recipe']}'")
        ok = await rs.set_image(rid, call.data.get("url"))
        return {"id": rid, "image": ok}

    hass.services.async_register(DOMAIN, "recipe_image", recipe_image,
                                 vol.Schema({vol.Required("recipe"): str, vol.Optional("url"): vol.Url()}),
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "recipe_export", recipe_export, vol.Schema({vol.Required("recipe"): str}),
                                 supports_response=SupportsResponse.ONLY)


__all__ = ["Recipes", "setup"]


@websocket_api.websocket_command({vol.Required("type"): "pane/recipe/hear", vol.Required("screen_id"): str,
                                  vol.Required("text"): str})
@websocket_api.async_response
async def ws_hear(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Hands-free cooking: what the screen heard without the wake word. Acted on only if it's a cooking command
    ({matched, intent, speech}); anything else is dropped here and goes nowhere."""
    rs = _check_screen(hass, connection, msg)
    if rs is None:
        return
    from .recipe_voice import hear
    connection.send_result(msg["id"], await hear(hass, rs, msg["screen_id"], msg["text"]))
