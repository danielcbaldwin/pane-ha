"""Rich answers: the voice assistant puts a card on the screen that asked (pictures, formatted text, a web page's gist).

An LLM API, "Pane screens", that a conversation agent can use alongside Assist (Settings > Voice assistants > the agent
> Control Home Assistant: tick "Pane screens"). Its tools:

- show_on_screen {title, text, image_urls?, image_search?, page_url?}: a card on the screen the question came from.
  text is light markdown (# headings, - bullets, 1. steps, plain paragraphs; **bold** is shown plain). Pictures come
  from image_urls or a Wikimedia Commons search; HA downloads them (the tablets never fetch from other sites) and
  serves them at /api/pane/answer/<key>. A page_url adds a QR code to open it on a phone.
- read_web_page {url}: the page's title, description, main picture and text, for the model to sum up.

The screen gets {"cmd": "run", "action": {"set": {"answer": card}}}: the layout shows ui('answer') and clears it.
Text the model wrote never runs as an expression on the screen (a leading "=" is taken off).
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from io import BytesIO
from typing import Any
from urllib.parse import quote, urlparse

import voluptuous as vol
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
API_ID = "pane_screens"
UA = "PaneHomeScreens/1.0 (Home Assistant integration; wall-tablet answers)"
MAX_IMAGES = 4
SHARP, SHARP_MIN = 800, 600       # Commons pictures at least this wide; a shown one at least this on its short side
                                  # (any can be tapped up to full screen), unless there are none that sharp
MAX_BYTES = 6_000_000
KEEP = 3600                        # seconds an answer's pictures stay
MAX_TEXT = 2400
LINE_COLORS = ["#f2b134", "#5aa6ff", "#7ed38c"]
HISTORY_MAX_HOURS = 24 * 14
PROMPT = (
    "You can show things on the wall screen the person is talking to (a tablet or a Nest Hub in their home) with "
    "show_on_screen. Use it whenever a picture, a list, steps, a comparison or a web page helps: what something looks "
    "like, a recipe's ingredients, how-to steps, sports scores, a definition, a person or place. Speak only a short "
    "answer then (one or two sentences) and let the screen hold the detail; never read the card out. Text is light "
    "markdown: '# heading', '- bullet', '1. step', short paragraphs; keep it under about 120 words. For pictures, give "
    "image_search (a few plain words: 'Eiffel Tower', 'red fox', 'Brussels sprouts') unless you have exact image URLs. "
    "To answer from a web page, call read_web_page first, then show_on_screen with page_url so they can open it on "
    "their phone. If show_on_screen says there's no screen, just answer in words. "
    "For how something in the house changed over time (\"graph the freezer temperature today\", \"how did the power "
    "use go this week\"), call get_history and show it as a ```line chart; you can also draw a line chart of numbers "
    "you know (prices, a trend over years). "
    "For recipes (\"find me a lasagna recipe\", \"something with chicken and leeks\"), call find_recipes: it shows the "
    "best rated ones with pictures and ratings on the screen, where they can save one to their recipes or cook it. "
    "Give it a short query and, in urls, up to 6 links to real recipe pages you're confident exist (well-known recipe "
    "sites); then say in one sentence how many there are and which is best rated. "
    "After the first question, the screen keeps listening without the wake word, so a TV, a radio or people talking to "
    "each other can come through as the next message. If a message doesn't sound meant for you (a stray line of "
    "dialogue, a remark to someone else, something unrelated to the conversation), reply with just \u2026 and nothing "
    "else, and call no tools: the screen then stays quiet."
)


def _clean(s: Any, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s.lstrip("=")[:n]


ICON = re.compile(r"^(mdi:[a-z0-9-]{2,40})\s+")
NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def _cells(line: str) -> list[str]:
    return [_clean(c, 60) for c in line.strip().strip("|").split("|")]


def _num(s: str) -> float | None:
    m = NUM.search(s or "")
    try:
        return float(m.group(0).replace(",", "")) if m else None
    except ValueError:
        return None


def blocks(text: str) -> list[dict[str, Any]]:
    """Markdown -> blocks the screen draws: {k: h|p|li|num|quote|table|bars|stats|img, ...}.
    - # heading, - bullet (- mdi:leaf text: with an icon), 1. step, > quote, plain paragraphs (**bold** shown plain)
    - | a | b | tables (the first row is the heading; at most 8 rows of 5)
    - ```bars (one "label: number" per line, optional "unit: km"): a bar chart, the bars to scale
    - ```stats (one "mdi:icon | value | label" per line, up to 4): big numbers in tiles
    - ![caption](https://...): a picture in the text (fetched by HA, see Answers.show)"""
    out: list[dict[str, Any]] = []
    para: list[str] = []
    table: list[list[str]] = []
    fence: tuple[str, list[str]] | None = None

    def flush() -> None:
        if para:
            out.append({"k": "p", "t": _clean(" ".join(para), 600)})
            para.clear()
        if table:
            head, rows = table[0], [r for r in table[1:] if not all(re.fullmatch(r":?-{2,}:?", c) for c in r)]
            n = min(5, len(head))
            out.append({"k": "table", "head": head[:n], "rows": [(r + [""] * n)[:n] for r in rows[:8]], "n": n})
            table.clear()

    def fenced(kind: str, lines: list[str]) -> None:
        if kind == "bars":
            unit, items = "", []
            for ln in lines:
                if ":" not in ln:
                    continue
                k, v = (x.strip() for x in ln.split(":", 1))
                if k.lower() == "unit":
                    unit = _clean(v, 12)
                elif (x := _num(v)) is not None:
                    items.append({"l": _clean(k, 40), "v": x, "t": _clean(v, 20)})
            items = items[:10]
            top = max((abs(x["v"]) for x in items), default=0) or 1
            for x in items:
                x["pct"] = round(abs(x["v"]) / top, 3)
                if unit and unit not in x["t"]:
                    x["t"] = f"{x['t']} {unit}"
            if items:
                out.append({"k": "bars", "items": items})
        elif kind == "line":
            # one series: "label: number" lines; several: a "series: A, B" line, then "label: 1, 2" (12-10: "it can't
            # do a line graph")
            unit, names, xs, rows = "", [], [], []
            for ln in lines:
                # the value after the LAST ": " ("8:00 PM: 41"), or after "|" / a tab / a comma
                m = (re.match(r"^\s*(unit|series)\s*:\s*(.*)$", ln, re.I)
                     or re.match(r"^(.*\S)\s*(?::\s*|\||\t)\s*([^:|\t]*\d[^:|\t]*)$", ln)
                     or re.match(r"^([^:,]*\S)\s*,\s*(-?[\d.]+\D{0,3})$", ln))
                if not m:
                    continue
                k, v = m.group(1).strip(), m.group(2).strip()
                if k.lower() == "unit":
                    unit = _clean(v, 12)
                elif k.lower() == "series":
                    names = [_clean(x, 30) for x in v.split(",") if x.strip()][:3]
                else:
                    vals = [_num(x) for x in v.split(",")] if names or "," in v and not _num(v) else [_num(v)]
                    if any(x is not None for x in vals):
                        xs.append(_clean(k, 16))
                        rows.append(vals)
            xs, rows = xs[:40], rows[:40]
            n = max((len(r) for r in rows), default=0)
            series = []
            for j in range(min(n, 3)):
                pts = [[i, r[j]] for i, r in enumerate(rows) if j < len(r) and r[j] is not None]
                if len(pts) >= 2:
                    series.append({"label": names[j] if j < len(names) else "", "color": LINE_COLORS[j], "pts": pts})
            if series:
                every = max(1, -(-len(xs) // 7))       # at most about 7 labels along the bottom
                out.append({"k": "line", "series": series, "unit": unit, "start": 0, "end": max(1, len(xs) - 1),
                            "xlabels": [[i, x] for i, x in enumerate(xs) if i % every == 0 or i == len(xs) - 1],
                            "names": xs, "legend": len(series) > 1})
        elif kind == "stats":
            items = []
            for ln in lines:
                c = [x.strip() for x in ln.split("|")]
                if len(c) >= 2:
                    ic = c[0] if re.fullmatch(r"mdi:[a-z0-9-]{2,40}", c[0]) else ""
                    rest = c[1:] if ic else c
                    items.append({"i": ic, "v": _clean(rest[0], 16), "l": _clean(rest[1] if len(rest) > 1 else "", 40)})
            if items:
                out.append({"k": "stats", "items": items[:4]})
        else:                                           # any other fence: its lines as a paragraph
            out.append({"k": "p", "t": _clean(" ".join(lines), 600)})

    for raw in str(text or "")[:MAX_TEXT].splitlines():
        if fence is not None:
            if raw.strip().startswith("```"):
                fenced(*fence)
                fence = None
            else:
                fence[1].append(re.sub(r"\*\*|__|`", "", raw).strip())
            continue
        if raw.strip().startswith("```"):
            flush()
            fence = (raw.strip()[3:].strip().lower(), [])
            continue
        line = re.sub(r"\*\*|__|`", "", raw).strip()
        if line.startswith("|") and line.count("|") >= 2:
            if para:
                flush()
            table.append(_cells(line))
            continue
        if table:
            flush()
        if not line:
            flush()
            continue
        if m := re.fullmatch(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", line):
            flush()
            out.append({"k": "img", "url": m.group(2), "t": _clean(m.group(1), 120)})
        elif m := re.match(r"#{1,6}\s+(.*)", line):
            flush()
            out.append({"k": "h", "t": _clean(m.group(1), 120)})
        elif m := re.match(r"[-*•]\s+(.*)", line):
            flush()
            t = m.group(1)
            ic = ICON.match(t)
            out.append({"k": "li", "t": _clean(ICON.sub("", t), 300), "i": ic.group(1) if ic else ""})
        elif m := re.match(r"(\d{1,2})[.)]\s+(.*)", line):
            flush()
            out.append({"k": "num", "n": m.group(1), "t": _clean(m.group(2), 300)})
        elif m := re.match(r">\s*(.*)", line):
            flush()
            out.append({"k": "quote", "t": _clean(m.group(1), 300)})
        else:
            para.append(line)
    if fence is not None:
        fenced(*fence)
    flush()
    return [b for b in out if b.get("t") or b["k"] in ("table", "bars", "line", "stats", "img")][:24]


class Answers:
    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.images: dict[str, tuple[bytes, str, float]] = {}      # key -> (bytes, content type, when)
        self.finder: Any = None              # recipe_search.RecipeSearch (not named `recipes`: 0.4.21's reload copied that over)

    def screen_for(self, device_id: str | None) -> str | None:
        if not device_id:
            return None
        for s in self.hub.screens.values():
            dev = self.hub.device(s)
            if dev is not None and dev.id == device_id and getattr(s, "connected", False):
                return s.id
        vl = self.hass.data.get("pane_voice")             # a voice device linked to a screen asks for that screen
        sid = vl.screen_for_device(device_id) if vl is not None else None
        return sid if sid and getattr(self.hub.screens.get(sid), "connected", False) else None

    async def fetch(self, url: str, limit: int = MAX_BYTES) -> tuple[bytes, str] | None:
        """A public web address's whole body, or None. Recipe import's fetch: every redirect stop must be a public
        address (never the home network, whatever a page asks for)."""
        rs = self.hass.data.get("pane_recipes")
        if rs is None or urlparse(url).scheme not in ("http", "https"):
            return None
        try:
            body, ctype, _cs = await rs.fetch(url, "*/*", limit + 1, ua=UA)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("pane answers: %s: %s", url[:80], e)
            return None
        if len(body) > limit:
            return None
        return body, ctype

    async def search_images(self, query: str, n: int) -> list[str]:
        """Wikimedia Commons: pictures for a few words (free, no account)."""
        url = ("https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search&gsrnamespace=6"
               f"&gsrlimit={n * 3}&gsrsearch={quote(query + ' filetype:bitmap')}&prop=imageinfo&iiprop=url|mime|size"
               "&iiurlwidth=1280")
        got = await self.fetch(url, 2_000_000)
        if not got:
            return []
        import json
        try:
            pages = (json.loads(got[0]).get("query") or {}).get("pages") or {}
        except ValueError:
            return []
        out = []
        for p in sorted(pages.values(), key=lambda p: p.get("index", 99)):
            ii = (p.get("imageinfo") or [{}])[0]
            # geograph.org.uk: photos of places, named after them ("Fox Corner, Community Wildlife Area"): a search
            # for a fox found a field (12-08)
            if "geograph" in (p.get("title") or "").lower():
                continue
            if ii.get("mime") in ("image/jpeg", "image/png", "image/webp") and (ii.get("width") or 0) >= SHARP:
                out.append(ii.get("thumburl") or ii.get("url"))
            if len(out) >= n:
                break
        return out

    async def image(self, url: str) -> dict[str, Any] | None:
        got = await self.fetch(url)
        if not got or not got[1].startswith("image/"):
            return None
        data, ctype = got

        def size() -> tuple[int, int] | None:
            try:
                from PIL import Image
                with Image.open(BytesIO(data)) as im:
                    return im.size
            except Exception:  # noqa: BLE001
                return None
        wh = await self.hass.async_add_executor_job(size)
        if not wh or min(wh) < 200:
            return None
        key = hashlib.sha1(data).hexdigest()[:20]
        now = time.time()
        self.images = {k: v for k, v in self.images.items() if now - v[2] < KEEP}
        self.images[key] = (data, ctype.split(";")[0], now)
        return {"src": f"/api/pane/answer/{key}", "w": wh[0], "h": wh[1], "from": urlparse(url).hostname or ""}

    async def show(self, device_id: str | None, args: dict[str, Any]) -> dict[str, Any]:
        sid = self.screen_for(device_id)
        if sid is None:
            return {"shown": False, "reason": "no screen: this question didn't come from a Pane screen"}
        urls = [u for u in (args.get("image_urls") or []) if isinstance(u, str)][:MAX_IMAGES]
        if not urls and args.get("image_search"):
            urls = await self.search_images(_clean(args["image_search"], 80), MAX_IMAGES)
        imgs = []
        for u in urls + (await self.search_images(_clean(args["image_search"], 80), MAX_IMAGES)
                         if args.get("image_search") and args.get("image_urls") else []):
            if (i := await self.image(u)) is not None:
                imgs.append(i)
            if sum(min(x["w"], x["h"]) >= SHARP_MIN for x in imgs) >= 3:
                break
        # any picture can be tapped up to full screen: small ones look blurred there, so only sharp ones when
        # there are enough of them, the sharpest first
        sharp = [x for x in imgs if min(x["w"], x["h"]) >= SHARP_MIN]
        imgs = (sharp or sorted(imgs, key=lambda x: -x["w"] * x["h"])[:1])[:3]
        bl = blocks(args.get("text", ""))
        for b in [b for b in bl if b["k"] == "img"][:3]:              # pictures in the text: fetched here too
            got = await self.image(b.pop("url"))
            if got:
                b.update(got)
        bl = [b for b in bl if b["k"] != "img" or b.get("src")]
        rich = any(b["k"] in ("table", "bars", "line", "stats", "img") for b in bl)
        page = args.get("page_url") if isinstance(args.get("page_url"), str) and urlparse(args["page_url"]).scheme in ("http", "https") else None
        card = {"title": _clean(args.get("title"), 120), "blocks": bl, "rich": rich, "images": imgs,
                "page": page, "site": (urlparse(page).hostname or "").removeprefix("www.") if page else "", "at": int(time.time())}
        # the newest thing asked for in front: an answer over a recipe list from earlier replaces it
        self.hub.command({"cmd": "run", "action": {"set": {"answer": card, "recipeFind": None, "recipeFindSel": None}}}, sid)
        return {"shown": True, "pictures": len(imgs), "note": "it's on the screen now; speak just a short answer"}

    async def read_page(self, url: str) -> dict[str, Any]:
        got = await self.fetch(url, 3_000_000)
        if not got or "html" not in got[1]:
            return {"error": "couldn't read that page"}
        doc = got[0].decode("utf-8", "replace")

        def meta(*names: str) -> str:
            for n in names:
                m = re.search(rf'<meta[^>]+(?:property|name)=["\']{re.escape(n)}["\'][^>]*content=["\']([^"\']*)', doc, re.I) \
                    or re.search(rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']{re.escape(n)}["\']', doc, re.I)
                if m:
                    return html.unescape(m.group(1)).strip()
            return ""
        title = meta("og:title", "twitter:title") or html.unescape((re.search(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S) or [None, ""])[1]).strip()
        body = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", doc)
        paras = [html.unescape(re.sub(r"<[^>]+>", "", p)).strip() for p in re.findall(r"(?is)<(?:p|li|h[1-3])[^>]*>(.*?)</(?:p|li|h[1-3])>", body)]
        text = "\n".join(p for p in paras if len(p) > 30)[:6000]
        return {"title": _clean(title, 200), "description": _clean(meta("og:description", "description"), 400),
                "image": meta("og:image", "twitter:image"), "url": url, "text": text}


def _result(d: dict) -> Any:
    """Newer HA wants a ToolResult; older ones a plain dict."""
    r = getattr(llm, "ToolResult", None)
    return r(data=d, error=bool(d.get("error"))) if r else d


class ShowTool(llm.Tool):
    name = "show_on_screen"
    description = ("Show a card on the screen the person is talking to: a title, markdown text, pictures "
                   "(image_search words, or image_urls), and optionally page_url for a QR code to open on a phone. "
                   "The text can have # headings, - bullets (start one with an icon: '- mdi:leaf Grows fast'), "
                   "1. steps, > quotes, | tables | with a heading row | (8 rows, 5 columns at most), "
                   "![caption](https://picture-url) pictures, a bar chart as a ```bars block of 'label: number' lines "
                   "(plus 'unit: km'), a line chart as a ```line block of 'label: number' lines in order (plus "
                   "'unit: °F'; for up to 3 lines: a 'series: Inside, Outside' line, then 'label: 64, 41' lines; up to "
                   "40 points), and big numbers as a ```stats block of 'mdi:icon | value | label' lines "
                   "(up to 4). Use them when they make the answer clearer to a glance across the kitchen.")
    parameters = vol.Schema({
        vol.Required("title"): str,
        vol.Optional("text"): str,
        vol.Optional("image_search"): str,
        vol.Optional("image_urls"): [str],
        vol.Optional("page_url"): str,
    })
    integration = DOMAIN

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        return _result(await _answers(hass).show(llm_context.device_id, tool_input.tool_args))


class ReadTool(llm.Tool):
    name = "read_web_page"
    description = "Read a web page: its title, description, main picture and text, to answer from or show."
    parameters = vol.Schema({vol.Required("url"): str})
    integration = DOMAIN

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        return _result(await _answers(hass).read_page(str(tool_input.tool_args.get("url", ""))))


class FindRecipesTool(llm.Tool):
    name = "find_recipes"
    description = ("Find recipes on the web and show the best rated on the screen (picture, rating, time), where the "
                   "person can save one to their recipes or start cooking it. query: a few words; urls: optional "
                   "recipe page links you know of.")
    parameters = vol.Schema({vol.Required("query"): str, vol.Optional("urls"): [str]})
    integration = DOMAIN

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        a = _answers(hass)
        q = _clean(tool_input.tool_args.get("query"), 80)
        found = await a.finder.find(q, tool_input.tool_args.get("urls"))
        sid = a.screen_for(llm_context.device_id)
        if sid and found:
            await a.finder.show(sid, q, found)
        brief = [{k: r.get(k) for k in ("title", "site", "rating", "count", "time")} for r in found]
        if not found:
            return _result({"found": 0, "note": "no recipe pages could be read; suggest different words or sites"})
        return _result({"found": len(found), "shown": bool(sid), "recipes": brief})


class HistoryTool(llm.Tool):
    name = "get_history"
    description = ("A sensor's readings over the last hours (temperature, power, humidity, a freezer, a battery...): "
                   "evenly spaced averages with time labels, ready to show as a ```line chart with show_on_screen. "
                   "entity_id: its id, or its name as Assist knows it ('Home Temperature', 'Freezer') (a weather "
                   "entity gives its temperature, or the "
                   "attribute you name, e.g. humidity); hours: 1-336 (default 24); points: 6-40 (default 24).")
    parameters = vol.Schema({vol.Required("entity_id"): str, vol.Optional("hours"): vol.Coerce(float),
                             vol.Optional("points"): vol.Coerce(int), vol.Optional("attribute"): str})
    integration = DOMAIN

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        out = await history_points(hass, str(args.get("entity_id", "")), args.get("hours") or 24,
                                   args.get("points") or 24, args.get("attribute"))
        _LOGGER.info("pane answers: get_history %s: %s", args.get("entity_id"), out.get("error") or f"{len(out['points'])} points")
        return _result(out)


async def history_points(hass: HomeAssistant, entity_id: str, hours: float, points: int,
                         attribute: str | None = None) -> dict:
    """Averages of a numeric entity's states (or an attribute: a weather entity's temperature) over [hours], in
    [points] even slots (the state at a slot's start counts until it changed). Only entities exposed to Assist."""
    from datetime import timedelta

    from homeassistant.components.homeassistant.exposed_entities import async_should_expose
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.util import dt as dt_util

    entity_id, near = _find_exposed(hass, entity_id, async_should_expose)
    st = hass.states.get(entity_id) if entity_id else None
    if st is None:
        # the model sees names, not ids, and guessed (12-10: "weather.home_daily" for weather.tomorrow_io_home_daily)
        return {"error": "no such entity the assistant may see", "closest": near,
                "hint": "call again with one of these entity_ids"}
    if not attribute and entity_id.startswith("weather."):
        attribute = "temperature"
    unit = st.attributes.get("unit_of_measurement", "")
    if attribute:
        if attribute not in st.attributes:
            return {"error": f"{entity_id} has no {attribute}; it has: {', '.join(sorted(st.attributes))[:300]}"}
        unit = st.attributes.get(f"{attribute}_unit", "") or (unit if attribute == "temperature" else "")
    hours = min(max(float(hours), 1.0), HISTORY_MAX_HOURS)
    points = min(max(int(points), 6), 40)
    end = dt_util.utcnow()
    start = end - timedelta(hours=hours)
    # with an attribute, every update (a weather entity's temperature changes while its state stays "clear-night")
    got = await get_instance(hass).async_add_executor_job(
        lambda: history.get_significant_states(hass, start, end, [entity_id], include_start_time_state=True,
                                               significant_changes_only=False, minimal_response=False,
                                               no_attributes=not attribute))
    changes = []
    for s in got.get(entity_id, []):
        when = max(s.last_updated if attribute else s.last_changed, start).timestamp()
        try:
            changes.append((when, float(s.attributes.get(attribute) if attribute else s.state)))
        except (TypeError, ValueError):
            changes.append((when, None))
    if not any(v is not None for _, v in changes):
        return {"error": f"{entity_id} has no numbers in that time (state now: {st.state})"}
    t0, t1 = start.timestamp(), end.timestamp()
    slot = (t1 - t0) / points
    out = []
    for i in range(points):
        a, b = t0 + i * slot, t0 + (i + 1) * slot
        tot = dur = 0.0
        for k, (t, v) in enumerate(changes):
            u = changes[k + 1][0] if k + 1 < len(changes) else t1
            lo, hi = max(a, t), min(b, u)
            if hi > lo and v is not None:
                tot += v * (hi - lo); dur += hi - lo
        when = dt_util.as_local(dt_util.utc_from_timestamp(a + slot / 2))
        fmt = "%-I %p" if hours <= 30 else "%a %-I %p" if hours <= 24 * 4 else "%a %-d"
        out.append([when.strftime(fmt), round(tot / dur, 2) if dur else None])
    return {"entity": st.attributes.get("friendly_name", entity_id), "unit": unit,
            "now": st.attributes.get(attribute) if attribute else st.state, "hours": hours, "points": out,
            "hint": "show as a ```line block: one 'label: value' line per point (skip nulls), plus 'unit: ...'"}


def _find_exposed(hass: HomeAssistant, want: str, exposed: Any) -> tuple[str | None, list[dict]]:
    """An exposed entity by id, name or alias; else None and the closest few (id, name) by shared words."""
    from homeassistant.helpers import entity_registry as er

    want = (want or "").strip()
    reg = er.async_get(hass)
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()
    w = norm(want)
    best: list[tuple[float, str, str]] = []
    for st in hass.states.async_all():
        eid = st.entity_id
        if not exposed(hass, "conversation", eid):
            continue
        ent = reg.async_get(eid)
        names = {norm(st.attributes.get("friendly_name")), norm(eid.split(".", 1)[1]), norm(eid)}
        names |= {norm(a) for a in (ent.aliases if ent else ()) or ()}
        if eid == want or w in names:
            return eid, []
        ws = set(w.split())
        score = max((len(ws & set(n.split())) / max(1, len(ws | set(n.split()))) for n in names if n), default=0)
        if score > 0:
            best.append((score, eid, st.attributes.get("friendly_name", eid)))
    best.sort(reverse=True)
    return None, [{"entity_id": e, "name": n} for _, e, n in best[:6]]


class PaneAPI(llm.API):
    """(llm.API is a slotted dataclass: hass, id, name are its fields.)"""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(api=self, api_prompt=PROMPT, llm_context=llm_context, tools=[ShowTool(), ReadTool(), FindRecipesTool(), HistoryTool()])


class AnswerImageView(HomeAssistantView):
    url = "/api/pane/answer/{key}"
    name = "api:pane:answer"
    requires_auth = True
    cors_allowed = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, key: str) -> web.StreamResponse:
        got = _answers(self.hass).images.get(key) if re.fullmatch(r"[0-9a-f]{20}", key) else None
        if got is None:
            return web.Response(status=404)
        return web.Response(body=got[0], content_type=got[1], headers={"Cache-Control": "private, max-age=3600"})


def _answers(hass: HomeAssistant) -> Answers:
    return hass.data["pane_answers"]


async def setup(hass: HomeAssistant, hub: Any) -> Answers:
    a = Answers(hass, hub)
    import importlib
    from . import recipe_search
    from . import reload as code
    if hass.data.get("pane_answers") is not None:     # a code reload: bring recipe_search's and reload's new code too
        await hass.async_add_executor_job(importlib.reload, recipe_search)   # (an older reload.py doesn't know them;
        await hass.async_add_executor_job(importlib.reload, code)            # __init__ calls code.check by name)
    a.finder = recipe_search.RecipeSearch(hass, a)
    from . import voice_link                          # a screen's voice device (if it has one)
    if hass.data.get("pane_voice") is not None:
        await hass.async_add_executor_job(importlib.reload, voice_link)
    await voice_link.setup(hass, hub)
    from . import voice_guard                         # big voice actions ask first
    if hass.data.get("pane_guard") is not None:
        await hass.async_add_executor_job(importlib.reload, voice_guard)
    voice_guard.setup(hass)
    hass.data["pane_answers"] = a
    if not hass.data.get("pane_view_answer"):
        hass.http.register_view(AnswerImageView(hass))
        hass.data["pane_view_answer"] = True
    async def find_recipes(call: Any) -> dict:
        q = _clean(call.data["query"], 80)
        found = await a.finder.find(q, call.data.get("urls"))
        rs = hass.data.get("pane_recipes")
        sid = None
        if rs is not None:
            sid = rs.screen(call.data["screen"]) if call.data.get("screen") else rs.default_screen()
        if sid and found:
            await a.finder.show(sid, q, found)
        return {"found": len(found), "shown": bool(sid and found),
                "recipes": [{"title": r["title"], "site": r["site"], "rating": r["rating"], "count": r["count"],
                             "image": bool(r.get("image"))} for r in found]}

    import voluptuous as vol
    from homeassistant.core import SupportsResponse
    hass.services.async_register(DOMAIN, "find_recipes", find_recipes, vol.Schema({
        vol.Required("query"): str, vol.Optional("screen"): str, vol.Optional("urls"): [str]}),
        supports_response=SupportsResponse.OPTIONAL)
    try:
        hass.data.setdefault("pane_unsub", []).append(llm.async_register_api(hass, PaneAPI(hass=hass, id=API_ID, name="Pane screens")))
    except Exception:  # noqa: BLE001
        _LOGGER.exception("pane answers: couldn't offer the Pane screens tools to voice assistants")
    return a
