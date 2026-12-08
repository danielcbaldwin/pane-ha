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
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
API_ID = "pane_screens"
UA = "PaneHomeScreens/1.0 (Home Assistant integration; wall-tablet answers)"
MAX_IMAGES = 4
MAX_BYTES = 6_000_000
KEEP = 3600                        # seconds an answer's pictures stay
MAX_TEXT = 1800
PROMPT = (
    "You can show things on the wall screen the person is talking to (a tablet or a Nest Hub in their home) with "
    "show_on_screen. Use it whenever a picture, a list, steps, a comparison or a web page helps: what something looks "
    "like, a recipe's ingredients, how-to steps, sports scores, a definition, a person or place. Speak only a short "
    "answer then (one or two sentences) and let the screen hold the detail; never read the card out. Text is light "
    "markdown: '# heading', '- bullet', '1. step', short paragraphs; keep it under about 120 words. For pictures, give "
    "image_search (a few plain words: 'Eiffel Tower', 'red fox', 'Brussels sprouts') unless you have exact image URLs. "
    "To answer from a web page, call read_web_page first, then show_on_screen with page_url so they can open it on "
    "their phone. If show_on_screen says there's no screen, just answer in words."
)


def _clean(s: Any, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s.lstrip("=")[:n]


def blocks(text: str) -> list[dict[str, str]]:
    """Light markdown -> [{k: h|p|li|num, t, n?}]."""
    out: list[dict[str, str]] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append({"k": "p", "t": _clean(" ".join(para), 600)})
            para.clear()
    for raw in str(text or "")[:MAX_TEXT].splitlines():
        line = re.sub(r"\*\*|__|`", "", raw).strip()
        if not line:
            flush()
            continue
        if m := re.match(r"#{1,6}\s+(.*)", line):
            flush()
            out.append({"k": "h", "t": _clean(m.group(1), 120)})
        elif m := re.match(r"[-*•]\s+(.*)", line):
            flush()
            out.append({"k": "li", "t": _clean(m.group(1), 300)})
        elif m := re.match(r"(\d{1,2})[.)]\s+(.*)", line):
            flush()
            out.append({"k": "num", "n": m.group(1), "t": _clean(m.group(2), 300)})
        else:
            para.append(line)
    flush()
    return [b for b in out if b["t"]][:24]


class Answers:
    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.images: dict[str, tuple[bytes, str, float]] = {}      # key -> (bytes, content type, when)

    def screen_for(self, device_id: str | None) -> str | None:
        if not device_id:
            return None
        for s in self.hub.screens.values():
            dev = self.hub.device(s)
            if dev is not None and dev.id == device_id and getattr(s, "connected", False):
                return s.id
        return None

    async def fetch(self, url: str, limit: int = MAX_BYTES) -> tuple[bytes, str] | None:
        if urlparse(url).scheme not in ("http", "https"):
            return None
        try:
            async with async_get_clientsession(self.hass).get(url, headers={"User-Agent": UA}, timeout=15,
                                                               allow_redirects=True) as r:
                if r.status != 200:
                    return None
                body = await r.content.read(limit + 1)
                if len(body) > limit:
                    return None
                return body, r.headers.get("Content-Type", "")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("pane answers: %s: %s", url[:80], e)
            return None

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
            if ii.get("mime") in ("image/jpeg", "image/png", "image/webp") and (ii.get("width") or 0) >= 400:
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
        for u in urls:
            if (i := await self.image(u)) is not None:
                imgs.append(i)
            if len(imgs) >= 3:
                break
        page = args.get("page_url") if isinstance(args.get("page_url"), str) and urlparse(args["page_url"]).scheme in ("http", "https") else None
        card = {"title": _clean(args.get("title"), 120), "blocks": blocks(args.get("text", "")), "images": imgs,
                "page": page, "site": (urlparse(page).hostname or "").removeprefix("www.") if page else "", "at": int(time.time())}
        self.hub.command({"cmd": "run", "action": {"set": {"answer": card}}}, sid)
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
    description = ("Show a card on the screen the person is talking to: a title, light-markdown text, pictures "
                   "(image_search words, or image_urls), and optionally page_url for a QR code to open on a phone.")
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


class PaneAPI(llm.API):
    """(llm.API is a slotted dataclass: hass, id, name are its fields.)"""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(api=self, api_prompt=PROMPT, llm_context=llm_context, tools=[ShowTool(), ReadTool()])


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
    hass.data["pane_answers"] = a
    if not hass.data.get("pane_view_answer"):
        hass.http.register_view(AnswerImageView(hass))
        hass.data["pane_view_answer"] = True
    try:
        hass.data.setdefault("pane_unsub", []).append(llm.async_register_api(hass, PaneAPI(hass=hass, id=API_ID, name="Pane screens")))
    except Exception:  # noqa: BLE001
        _LOGGER.exception("pane answers: couldn't offer the Pane screens tools to voice assistants")
    return a
