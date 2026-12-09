"""Finding recipes on the web for a screen: the voice assistant's find_recipes tool (the "Pane screens" LLM API).

The candidates' pages are read for their schema.org Recipe (the same parser as importing a link): title, picture,
rating and how many rated it, time, servings, ingredients. Pages without one are dropped, so a made-up or dead link
never reaches the screen. Best rated first (the rating, weighed by how many people gave it).

Where the candidates come from: Brave Search when there's a key in /config/pane/brave.key (free tier;
https://brave.com/search/api/) and DuckDuckGo's plain results page; plus any links the assistant gives itself. Sites
that turn automatic readers away (401/402/403/429) are respected: left out for a day. Also the pane.find_recipes service {query, screen}.

The screen gets ui('recipeFind') = {query, items: [{url, title, site, rating, count, time, serves, image, ingredients,
steps, description}], at}; saving one is the pane.recipe_import service (it opens on the screen too).
"""

from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from homeassistant.core import HomeAssistant

from . import recipe_math as rm

_LOGGER = logging.getLogger(__name__)
MAX_CANDIDATES = 18
BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
SHOW = 6


def _minutes(iso: Any) -> int | None:
    m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?", str(iso or "").strip())
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def _num(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _text(v: Any) -> str:
    if isinstance(v, dict):
        v = v.get("text") or v.get("name") or ""
    if isinstance(v, list):
        v = v[0] if v else ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(v or ""))).strip().lstrip("=")


def summary(ld: dict, url: str) -> dict[str, Any]:
    """A search result's card from a page's schema.org Recipe."""
    ag = ld.get("aggregateRating") or {}
    if isinstance(ag, list):
        ag = ag[0] if ag else {}
    rating = _num(ag.get("ratingValue"))
    best = _num(ag.get("bestRating")) or 5
    if rating is not None and best and best != 5:
        rating = rating * 5 / best
    count = _num(ag.get("ratingCount") or ag.get("reviewCount"))
    total = _minutes(ld.get("totalTime")) or ((_minutes(ld.get("prepTime")) or 0) + (_minutes(ld.get("cookTime")) or 0)) or None
    steps = ld.get("recipeInstructions") or []
    if isinstance(steps, str):
        steps = [s for s in re.split(r"\n+|(?<=\.)\s+(?=[A-Z])", steps) if s.strip()]
    n_steps = 0
    for s in steps:
        if isinstance(s, dict) and s.get("@type") == "HowToSection":
            n_steps += len(s.get("itemListElement") or [])
        else:
            n_steps += 1
    serves = ld.get("recipeYield")
    if isinstance(serves, list):
        serves = serves[0] if serves else None
    return {
        "url": url, "title": _text(ld.get("name"))[:90], "site": (urlparse(url).hostname or "").removeprefix("www."),
        "rating": round(rating, 1) if rating is not None and 0 < rating <= 5 else None,
        "count": int(count) if count else 0, "time": total, "serves": _text(serves)[:30],
        "ingredients": [_tidy(_text(i))[:90] for i in (ld.get("recipeIngredient") or [])][:14],
        "steps": n_steps, "description": _text(ld.get("description"))[:240],
    }


def score(r: dict[str, Any]) -> float:
    """Best rated first, a rating from many people counting for more (unrated ones last)."""
    if not r.get("rating"):
        return 0.0
    return r["rating"] * (1 - 1 / math.sqrt(1 + r.get("count", 0))) + 0.01 * min(r.get("count", 0), 10000) ** 0.25


REFUSED: dict[str, float] = {}       # site -> until when it's left out (it refused us)
REFUSED_FOR = 86_400


def _site(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")


async def _none() -> list[str]:
    return []


def _tidy(text: str) -> str:
    """Ingredient words as some sites' markup leaves them: "((boneless))" -> "(boneless)", "( , full fat" -> "(full fat"."""
    t = re.sub(r"\(\(([^()]*)\)\)", r"(\1)", text)
    t = re.sub(r"\(\s*[,;]?\s*", "(", t)
    t = re.sub(r"\s+([,)])", r"\1", t)
    return re.sub(r"\(\s*\)", "", t).strip()


class RecipeSearch:
    def __init__(self, hass: HomeAssistant, answers: Any) -> None:
        self.hass = hass
        self._answers = answers

    @property
    def answers(self) -> Any:
        """The running Answers (its picture cache is what HA serves), whichever reload made this."""
        return self.hass.data.get("pane_answers") or self._answers

    def _key(self) -> str | None:
        p = Path(self.hass.config.path("pane", "brave.key"))
        try:
            return p.read_text().strip() or None
        except OSError:
            return None

    async def search(self, query: str) -> list[str]:
        """Recipe pages for a few words: Brave Search with a key; without one DuckDuckGo's plain results (no key) and
        Allrecipes' own search (rated recipes, nearly always)."""
        key = await self.hass.async_add_executor_job(self._key)
        brave, ddg = await asyncio.gather(self._brave(query, key) if key else _none(), self._duckduckgo(query))
        now = time.time()
        out: list[str] = []
        for u in [*brave[:10], *ddg[:8], *brave[10:], *ddg[8:]]:
            if u not in out and REFUSED.get(_site(u), 0) < now:
                out.append(u)
        return out

    async def _page(self, url: str) -> str:
        try:
            body, _ct, cs = await self.hass.data["pane_recipes"].fetch(url, "text/html", 2_000_000, ua=BROWSER)
            return body.decode(cs, errors="replace")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("pane recipes: search %s: %s", url[:60], e)
            return ""

    async def _duckduckgo(self, query: str) -> list[str]:
        page = await self._page("https://html.duckduckgo.com/html/?q=" + quote(query + " recipe"))
        out = []
        for href in re.findall(r'class="result__a" href="([^"]+)"', page):
            href = html.unescape(href)
            u = parse_qs(urlparse(href).query).get("uddg", [href])[0] if "duckduckgo.com/l/" in href else href
            host = urlparse(u).hostname or ""
            if urlparse(u).scheme in ("http", "https") and "duckduckgo.com" not in host and "bing.com" not in host:
                out.append(u)
        return out

    async def _brave(self, query: str, key: str) -> list[str]:
        url = f"https://api.search.brave.com/res/v1/web/search?q={quote(query + ' recipe')}&count=20"
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        try:
            async with async_get_clientsession(self.hass).get(url, headers={"X-Subscription-Token": key, "Accept": "application/json"},
                                                               timeout=15) as r:
                if r.status != 200:
                    _LOGGER.warning("pane recipes: web search answered %s", r.status)
                    return []
                data = await r.json()
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("pane recipes: web search: %s", e)
            return []
        return [x.get("url") for x in (data.get("web") or {}).get("results") or [] if x.get("url")]

    async def preview(self, url: str) -> dict[str, Any] | None:
        rs = self.hass.data.get("pane_recipes")
        if rs is None:
            return None
        try:
            body, _ct, charset = await rs.fetch(url, "text/html,application/xhtml+xml", 4 * 1024 * 1024)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status", None) in (401, 402, 403, 429):     # the site turns automatic readers away: respect
                REFUSED[_site(url)] = time.time() + REFUSED_FOR           # it, and give its places to others for a day
            return None
        page = body.decode(charset, errors="replace")
        ld = rm.find_jsonld_recipe(page)
        if not ld or not ld.get("recipeIngredient"):
            return None
        r = summary(ld, url)
        if not r["title"]:
            return None
        img = rm.page_image(page, ld, url)
        r["image"] = ""
        if img:
            got = await self.answers.image(img)
            if got:
                r["image"] = got["src"]
        return r

    async def find(self, query: str, urls: list[str] | None = None) -> list[dict[str, Any]]:
        cands: list[str] = []
        for u in [*(urls or []), *(await self.search(query))]:
            if isinstance(u, str) and urlparse(u).scheme in ("http", "https") and u not in cands:
                cands.append(u)
        got = await asyncio.gather(*(self.preview(u) for u in cands[:MAX_CANDIDATES]))
        seen: set[str] = set()
        sites: dict[str, int] = {}
        out = []
        for r in sorted((r for r in got if r), key=score, reverse=True):
            k = r["title"].lower()
            if k in seen or sites.get(r["site"], 0) >= 2:      # no repeats; two a site at most
                continue
            if not r.get("rating") and len(out) >= 4:          # unrated ones only fill a short list
                continue
            seen.add(k)
            sites[r["site"]] = sites.get(r["site"], 0) + 1
            out.append(r)
        return out[:SHOW]

    async def show(self, sid: str, query: str, items: list[dict[str, Any]]) -> None:
        self.answers.hub.command({"cmd": "run", "action": {"set": {"recipeFind": {
            "query": query.lstrip("=")[:80], "items": items, "at": int(time.time())}, "recipeFindSel": None, "answer": None}}}, sid)    # the newest thing asked for in front
