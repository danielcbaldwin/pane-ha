"""The photo frame: photos from Immich, picked the way a Google Nest Hub picks them, shown on screens whose layout has a
page with "photos": true (the engine's Photos asks for the next one: pane/photo/next).

The Immich connection is HA's own Immich integration (its config entry's address and key): the key never leaves HA,
and screens get each picture through /api/pane/photo/<id> (an HA login, and only ids this handed out).

What it shows (the Nest's sources):
- people ("live albums"): photos with the people named in the settings, `often` ones most, then `sometimes`, then any
  other named person (`others`)
- favourites: no quality filtering (as on the Nest), but they need a person in them, faces not cut off (12-09)
- recent highlights: the last couple of months' photos that have someone from the lists in them
- memories: Immich's "on this day" photos from earlier years, a few in a row now and then ("5 years ago today"),
  only ones with people from the lists (the household first); a day of museums and views alone isn't shown
Curation (as the Nest's "personal photo curation"): no videos, screenshots, tiny pictures, archived or hidden photos,
near-duplicates or bursts, and nothing shown in the last 30 days (memories: the last day). `never` people never show,
nor photos hidden from the frame (pane/photo/do "hide"; the photo stays in Immich).
Two tall photos show side by side, matched by the same person or being taken close together. Captions: where and
when. The screen goes to a dim clock when its room is dark (its light sensor, as a Nest Hub); quiet hours
(`night`, off unless set) do the same by the clock, for a screen without a light sensor.

Settings (service pane.photo_settings; kept in HA's storage, never in the layout or the app):
  often, sometimes, never: people's names as Immich has them; others: other named people too; every: seconds per
  photo; captions; night: [] (none, the default) or e.g. ["22:00", "06:00"].
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import voluptuous as vol
from aiohttp import ClientError, web

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {"often": [], "sometimes": [], "never": [], "others": True, "every": 60, "captions": True,
                            "night": []}
WEIGHTS = {"often": 3, "sometimes": 2, "others": 1}
AGAIN_AFTER = 30 * 86400        # a photo isn't shown again for this long
MEMORY_AGAIN = AGAIN_AFTER      # a memory's photo isn't back the next day either (they repeated daily, 12-09)
BURST = 90                      # seconds: the buckets moments are kept in
NEAR_SAME = 3 * 60              # taken this close to a photo shown in the last month: near the same picture, not shown
EVENT_AGAIN = 3 * 86400         # the rest of its moment (SIMILAR either side) waits this long
SIMILAR = 15 * 60               # photos taken this close together are one moment: one of them shows, then none of
                                # the rest for AGAIN_AFTER (was 90 s: near-identical shots minutes apart repeated, 12-09)
RECENT_DAYS = 60
MEMORY_EVERY = 8                # a run of memories after this many other photos...
MEMORY_LOOK = 12                # memory photos whose details are fetched per pick (they come without people)
SCREEN, HALF = 1280 / 800, 637 / 800  # a photo's space on the frame: alone, or one of a pair
# what makes a photo for the frame (as the Nest favours): its people are the subject (a face at least this tall, as a
# share of the picture) and, among the candidates, the ones Immich's picture search finds most like these come first
FACE_MIN = 0.07
QUERIES = ["smiling people looking at the camera", "a happy child smiling at the camera",
           "a close-up family photo, faces looking at the camera"]
BEST_SHARE = 0.4                # of a ranked pool, the best this share is used (first; then further down)
DEEPEST = 9                     # a person's ranked photos are gone through 300 at a time, this many steps deeper
MAX_ZOOM = 1.25                 # crop in no further (previews are 1440 px)
# sharp enough: how crisp the main face is (the variance of a Laplacian over it, at a set size). Measured on this
# frame's own photos: good portraits 470-830, the soft ones people noticed ~160; under this they're left out
SHARP_MIN = 250               # face sharpness: good portraits ~470-830, soft ones ~160-250 (12-08: 206 looked poor)
MEMORY_RUN = 3                  # ...this long
PRE_MAX = 3600                  # a picked-ahead answer older than this is picked again
REFRESH = 6 * 3600              # people, favourites and recent photos are read again this often
FACE_LIGHT = (65, 215)          # face brightness (mean luma): backlit faces were 34-40, good ones 90-185 (12-08)
SHAKY = (1 / 15, 320, 500)    # hand-held in dim light: 1/15 s or slower at ISO 320+ is soft and grainy on the wall unless
                              # the face measures really crisp (12-08: Del Mar 1/10 s ISO 320, and a 1/13 s ISO 800
                              # close-up looked poor; a 1/11 s ISO 400 one measuring 593 was fine)
MIN_SIDE = 1080               # short side: smaller ones are blown up past their own size (12-08: a 960x1280 copy)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SCREENSHOT = re.compile(r"screen ?shot|screen_?recording|^IMG_\d+\.PNG$|collage|animation|_effects|-effects", re.I)


class ImmichError(Exception):
    """Immich isn't set up, or didn't answer."""


# photos stored sideways with no rotation in their EXIF (an old camera held turned, 12-09), found by a local look
# at their pixels: asset id -> degrees clockwise that stand it up. The frame shows them turned (pane.photo_turn).
TURNS: dict[str, int] = {}


RESERVE_MAX = 20000
_SLIM_EXIF = ("make", "model", "exposureTime", "iso", "orientation", "exifImageWidth", "exifImageHeight", "city", "state",
              "country", "dateTimeOriginal")


def _slim(a: dict) -> dict:
    """What the checks need of a photo kept for later (a search result carries much more)."""
    out = {k: a[k] for k in ("id", "type", "visibility", "isTrashed", "isArchived", "isOffline", "originalFileName",
                             "originalMimeType", "localDateTime", "fileCreatedAt", "width", "height", "duplicateId",
                             "isFavorite") if k in a}
    out["exifInfo"] = {k: v for k, v in (a.get("exifInfo") or {}).items() if k in _SLIM_EXIF}
    return out


def _dims(a: dict) -> tuple[int, int]:
    """Width and height as shown (EXIF rotation and any turn applied), 0s when unknown."""
    w, h = a.get("width") or 0, a.get("height") or 0
    if not (w and h):
        ex = a.get("exifInfo") or {}
        w, h = ex.get("exifImageWidth") or 0, ex.get("exifImageHeight") or 0
        if str(ex.get("orientation") or "") in ("5", "6", "7", "8"):
            w, h = h, w
    if TURNS.get(a.get("id", "")) in (90, 270):
        w, h = h, w
    return int(w), int(h)


def turn_face(f: dict, deg: int) -> None:
    """A face box (in its picture's pixels) as it lands when the picture is turned [deg] clockwise."""
    W, H = f.get("imageWidth") or 0, f.get("imageHeight") or 0
    x1, y1, x2, y2 = f["boundingBoxX1"], f["boundingBoxY1"], f["boundingBoxX2"], f["boundingBoxY2"]
    if deg == 90:
        f.update(boundingBoxX1=H - y2, boundingBoxX2=H - y1, boundingBoxY1=x1, boundingBoxY2=x2, imageWidth=H, imageHeight=W)
    elif deg == 270:
        f.update(boundingBoxX1=y1, boundingBoxX2=y2, boundingBoxY1=W - x2, boundingBoxY2=W - x1, imageWidth=H, imageHeight=W)
    elif deg == 180:
        f.update(boundingBoxX1=W - x2, boundingBoxX2=W - x1, boundingBoxY1=H - y2, boundingBoxY2=H - y1)


def turned(data: bytes, deg: int) -> bytes:
    """A JPEG turned [deg] clockwise."""
    from io import BytesIO

    from PIL import Image
    with Image.open(BytesIO(data)) as im:
        out = BytesIO()
        im.convert("RGB").rotate(-deg, expand=True).save(out, "JPEG", quality=90)
    return out.getvalue()


def _taken(a: dict) -> float:
    for k in ("localDateTime", "fileCreatedAt"):
        v = a.get(k)
        if v:
            d = dt_util.parse_datetime(v)
            if d:
                return d.timestamp()
    return 0.0


def _local(a: dict) -> datetime | None:
    """When it was taken, on the clock where it was taken (Immich's localDateTime)."""
    v = a.get("localDateTime") or a.get("fileCreatedAt")
    d = dt_util.parse_datetime(v) if v else None
    return d.replace(tzinfo=None) if d else None


def _screen_shaped(a: dict) -> bool:
    """A phone screen's shape and size (9:16 or taller, the short side 1600 px or less), as screenshots are."""
    w, h = _dims(a)
    if not w or not h:
        return False
    lo, hi = min(w, h), max(w, h)
    return hi / lo >= 1.7 and lo <= 1600


def _same_moment(a: dict, b: dict) -> bool:
    """Two copies of one shot: the same file, a duplicate group, the same name (HEIC + JPG), or taken within a burst."""
    if a.get("id") == b.get("id") or (a.get("duplicateId") and a.get("duplicateId") == b.get("duplicateId")):
        return True
    na, nb = (a.get("originalFileName") or "").rsplit(".", 1)[0], (b.get("originalFileName") or "").rsplit(".", 1)[0]
    if na and na == nb:
        return True
    ta, tb = _taken(a), _taken(b)
    return bool(ta and tb and abs(ta - tb) < SIMILAR)


def sharpness(data: bytes, box: tuple[float, float, float, float]) -> float | None:
    """How crisp a face is: the Laplacian's variance over it (a little margin), scaled to 160 px tall."""
    try:
        from io import BytesIO

        from PIL import Image, ImageFilter, ImageStat
        with Image.open(BytesIO(data)) as im:
            g = im.convert("L")
        W, H = g.size
        x1, y1, x2, y2 = box
        cx, cy, w, h = (x1 + x2) / 2 * W, (y1 + y2) / 2 * H, (x2 - x1) * W * 1.2, (y2 - y1) * H * 1.2
        c = g.crop((int(max(0, cx - w / 2)), int(max(0, cy - h / 2)), int(min(W, cx + w / 2)), int(min(H, cy + h / 2))))
        if c.size[1] < 8:
            return None
        c = c.resize((max(1, int(c.size[0] * 160 / c.size[1])), 160), Image.BILINEAR)
        lap = c.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128))
        return float(ImageStat.Stat(lap).var[0])
    except Exception:  # noqa: BLE001
        return None


def _seconds(v: Any) -> float | None:
    """An exposure time as Immich gives it ("1/13", "0.5", 2) in seconds."""
    try:
        t = str(v).strip()
        if "/" in t:
            n, d = t.split("/", 1)
            return float(n) / float(d)
        return float(t) if t else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def shaky(a: dict, score: float | None) -> bool:
    """Taken hand-held in dim light (slow shutter, high ISO) and not measured really crisp."""
    ex = a.get("exifInfo") or {}
    t, iso = _seconds(ex.get("exposureTime")), ex.get("iso")
    if t is None or not isinstance(iso, (int, float)):
        return False
    return t >= SHAKY[0] - 1e-9 and iso >= SHAKY[1] and (score is None or score < SHAKY[2])


def face_light(data: bytes, box: tuple[float, float, float, float]) -> float | None:
    """How bright a face is: its mean luma (0-255) inside the face box."""
    try:
        from io import BytesIO

        from PIL import Image, ImageStat
        with Image.open(BytesIO(data)) as im:
            g = im.convert("L")
        W, H = g.size
        x1, y1, x2, y2 = box
        c = g.crop((int(x1 * W), int(y1 * H), max(int(x1 * W) + 1, int(x2 * W)), max(int(y1 * H) + 1, int(y2 * H))))
        return float(ImageStat.Stat(c).mean[0])
    except Exception:  # noqa: BLE001
        return None


def bordered(data: bytes) -> bool:
    """A made-up picture, not a photo: a collage (pictures side by side or stacked, with light bands between them) or
    a picture inside a white frame. A full-width (or full-height) band of plain light inside the picture, or plain
    light along an edge."""
    try:
        from io import BytesIO

        from PIL import Image
        with Image.open(BytesIO(data)) as im:
            g = im.convert("L")
        g.thumbnail((240, 240))
        W, H = g.size
        px = g.load()

        def plain(vals: list[int]) -> bool:
            m = sum(vals) / len(vals)
            return m > 200 and max(vals) - min(vals) < 40 and sum((v - m) ** 2 for v in vals) / len(vals) < 40

        rows = [plain([px[x, y] for x in range(W)]) for y in range(H)]
        cols = [plain([px[x, y] for y in range(H)]) for x in range(W)]
        def inner(flags: list[bool], n: int) -> bool:
            """A thin band of plain light with picture on both sides (a blown-out sky reaches the edge: not one)."""
            i = 0
            while i < n:
                if not flags[i]:
                    i += 1
                    continue
                j = i
                while j < n and flags[j]:
                    j += 1
                if i > n * 0.1 and j < n * 0.9 and (j - i) <= n * 0.08:
                    return True
                i = j
            return False
        edge = lambda flags, n: sum(flags[:max(2, n // 30)]) >= max(2, n // 30) or sum(flags[-max(2, n // 30):]) >= max(2, n // 30)  # noqa: E731
        return inner(rows, H) or inner(cols, W) or (edge(rows, H) and edge(cols, W))
    except Exception:  # noqa: BLE001
        return False


def _tall(a: dict) -> bool:
    w, h = _dims(a)
    return bool(w and h and h > w * 1.1)


class Photos:
    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.store: Store = Store(hass, 1, "pane.photos")
        self.settings: dict[str, Any] = dict(DEFAULTS)
        self.shown: dict[str, float] = {}           # asset id -> when it was last shown
        self.dups: dict[str, float] = {}            # Immich duplicate group -> when one of it was last shown
        self.moments: dict[str, float] = {}         # a burst's 90 s slot (taken time) -> when one of it was last shown
        self.hidden: set[str] = set()
        self.turns: dict[str, int] = TURNS          # asset id -> degrees clockwise to stand it up
        self.lonely: dict[str, float] = {}         # tall photos with no faces skipped for want of a partner -> when
        self.previews: dict[str, bytes] = {}       # asset id -> its preview, fetched for the sharpness look
        # each screen's next answer, picked ahead with its pictures already here (12-09: a cast Nest Hub, which starts
        # fresh each time, sat black while a photo was picked and fetched): screen -> (when, answer)
        self.pre: dict[str, tuple[float, dict]] = {}
        self.pre_tasks: dict[str, asyncio.Task] = {}
        self.ready_bytes: dict[str, bytes] = {}    # asset id -> preview, for a picked-ahead answer
        self.dull: set[str] = set()                 # looked at closely and not for the frame (faces too small...)
        self.issued: dict[str, float] = {}          # asset ids screens may fetch -> when handed out
        self.people: dict[str, list[str]] = {}      # name -> person ids (Immich can have two groups for one person)
        self.favs: list[dict] = []
        self.recent: list[dict] = []
        self.read_at = 0.0
        self.memories: list[dict] = []              # today's: [{"years", "assets": [...]}]
        self.memories_for = ""
        self.buffers: dict[str, list[dict]] = {}    # person id -> random photos of them not yet tried
        # how deep into a person's ranked photos the frame has gone (each step: 300 more), and the ones already put
        # in their buffer: the best 40% of the top 300 ran out in a day across the screens and repeats followed (12-09)
        self.depth: dict[str, int] = {}
        self.tried: dict[str, set[str]] = {}
        self.wrapped: set[str] = set()
        # people's photos passed over only for having been shown (or one like them) lately: when nothing fresh is
        # left, the frame shows from these the one whose last showing (its own or its moment's) was longest ago (12-10)
        self.reserve: dict[str, dict] = {}
        self.why: dict[str, int] = {}               # this pick's people turned down, by reason (logged when none)              # people gone all the way down once (since the last refresh)
        self.screens: dict[str, dict[str, Any]] = {}  # screen id -> {"since_memory", "memory"}
        self.lock = asyncio.Lock()

    async def load(self) -> None:
        data = await self.store.async_load() or {}
        self.settings = {**DEFAULTS, **data.get("settings", {})}
        self.shown = data.get("shown", {})
        self.dups = data.get("dups", {})
        self.moments = data.get("moments", {})
        self.hidden = set(data.get("hidden", []))
        TURNS.clear()
        TURNS.update({k: int(v) for k, v in (data.get("turns") or {}).items()})

    @callback
    def save(self) -> None:
        def data() -> dict:
            now = time.time()
            shown = {k: v for k, v in self.shown.items() if now - v < AGAIN_AFTER + 86400}
            if len(shown) > 30000:
                shown = dict(sorted(shown.items(), key=lambda kv: kv[1])[-30000:])
            self.shown = shown
            self.dups = {k: v for k, v in self.dups.items() if now - v < AGAIN_AFTER + 86400}
            self.moments = {k: v for k, v in self.moments.items() if now - v < AGAIN_AFTER + 86400}
            return {"settings": self.settings, "shown": self.shown, "dups": self.dups, "moments": self.moments,
                    "hidden": sorted(self.hidden), "turns": dict(self.turns)}
        self.store.async_delay_save(data, 10)

    # ------------------------------------------------------------------ Immich
    def _entry(self) -> Any:
        for e in self.hass.config_entries.async_entries("immich"):
            if e.state is ConfigEntryState.LOADED:
                return e
        return None

    async def api(self, method: str, path: str, body: Any = None, raw: bool = False) -> Any:
        e = self._entry()
        if e is None:
            raise ImmichError("Immich isn't set up in Home Assistant")
        d = e.data
        base = f"{'https' if d.get('ssl') else 'http'}://{d['host']}:{d.get('port') or (443 if d.get('ssl') else 80)}"
        session = async_get_clientsession(self.hass, verify_ssl=bool(d.get("verify_ssl", True)))
        try:
            async with session.request(method, base + "/api" + path, json=body, timeout=20,
                                       headers={"x-api-key": d["api_key"], "Accept": "application/json"}) as r:
                if r.status >= 400:
                    raise ImmichError(f"Immich answered {r.status} for {path.split('?')[0]}")
                if raw:
                    return await r.read(), r.headers.get("Content-Type", "image/jpeg")
                if r.status == 204:
                    return None
                return await r.json()
        except (ClientError, asyncio.TimeoutError) as err:
            raise ImmichError(f"Immich didn't answer ({type(err).__name__})") from err

    async def _search(self, body: dict, pages: int) -> list[dict]:
        out: list[dict] = []
        page: Any = 1
        for _ in range(pages):
            r = await self.api("POST", "/search/metadata", {**body, "page": page, "size": 1000, "type": "IMAGE",
                                                             "withExif": True, "withPeople": True})
            a = (r or {}).get("assets") or {}
            out += a.get("items") or []
            page = a.get("nextPage")
            if not page:
                break
        return out

    async def _ranked(self, body: dict, pages: int = 2, start: int = 1, q: str | None = None) -> list[dict] | None:
        """Immich's picture search (CLIP) for the photos most like a good people shot, best first (pages [start]..
        [start]+[pages]-1 of 100); None if Immich can't (no machine learning)."""
        out: list[dict] = []
        q = q or random.choice(QUERIES)
        try:
            for page in range(start, start + pages):
                r = await self.api("POST", "/search/smart", {"query": q, "type": "IMAGE", "page": page, "size": 100,
                                                             "withExif": True, **body})
                a = (r or {}).get("assets") or {}
                out += a.get("items") or []
                if not a.get("nextPage"):
                    break
        except ImmichError as e:
            _LOGGER.debug("pane photos: picture search: %s", e)
            return None
        return out

    @staticmethod
    def _best(ranked: list[dict], keep_min: int) -> list[dict]:
        return ranked[:max(keep_min, int(len(ranked) * BEST_SHARE))]

    async def refresh(self, force: bool = False) -> None:
        """People's names, the favourites and the recent photos (every few hours); today's memories (daily)."""
        now = time.time()
        if force or now - self.read_at > REFRESH or not self.people:
            people: dict[str, list[str]] = {}
            page = 1
            while page and page < 20:
                r = await self.api("GET", f"/people?withHidden=false&size=500&page={page}")
                for p in r.get("people") or []:
                    if (p.get("name") or "").strip():
                        people.setdefault(p["name"].strip(), []).append(p["id"])
                page = page + 1 if r.get("hasNextPage") else None
            self.people = people
            self.favs = await self._search({"isFavorite": True}, 5)
            after = (dt_util.utcnow() - timedelta(days=RECENT_DAYS)).isoformat()
            self.recent = [a for a in await self._search({"takenAfter": after}, 3) if self._wanted(a)]
            ranked = await self._ranked({"takenAfter": after}, 3)
            if ranked:                              # the good ones of the lately taken, best first
                order = {a.get("id"): k for k, a in enumerate(self._best(ranked, 20))}
                self.recent = sorted((a for a in self.recent if a.get("id") in order), key=lambda a: order[a["id"]])
            self.dull.clear()
            self.wrapped.clear()
            self.buffers.clear()
            self.depth.clear()
            self.tried.clear()
            self.read_at = now
            _LOGGER.debug("pane photos: %d named people, %d favourites, %d recent", len(people), len(self.favs),
                          len(self.recent))
        today = dt_util.now().date().isoformat()
        if self.memories_for != today:
            r = await self.api("GET", "/memories?for=" + dt_util.now().replace(hour=12, minute=0, second=0,
                                                                                  microsecond=0).isoformat())
            mems = []
            for m in r or []:
                if m.get("type") != "on_this_day":
                    continue
                year = (m.get("data") or {}).get("year")
                assets = [a for a in m.get("assets") or [] if a.get("type", "IMAGE") == "IMAGE"]
                if year and assets:
                    random.shuffle(assets)
                    ts = [t for t in (_taken(a) for a in assets) if t]
                    if ts:                          # that day's photos, the good people shots first
                        ranked = await self._ranked({"takenAfter": datetime.fromtimestamp(min(ts) - 3600, timezone.utc).isoformat(),
                                                     "takenBefore": datetime.fromtimestamp(max(ts) + 3600, timezone.utc).isoformat()})
                        if ranked:
                            order = {a.get("id"): k for k, a in enumerate(self._best(ranked, 3))}
                            assets = sorted((a for a in assets if a.get("id") in order), key=lambda a: order[a["id"]]) or assets
                    mems.append({"years": dt_util.now().year - int(year), "assets": assets})
            random.shuffle(mems)
            self.memories, self.memories_for = mems, today

    # ------------------------------------------------------------------ rules
    def _ids(self, names: list[str]) -> set[str]:
        out: set[str] = set()
        for n in names:
            out.update(self.people.get(n.strip(), []))
        return out

    def _tiers(self) -> dict[str, list[str]]:
        s = self.settings
        often, sometimes, never = self._ids(s["often"]), self._ids(s["sometimes"]), self._ids(s["never"])
        others = set() if not s.get("others") else {i for ids in self.people.values() for i in ids} - often - sometimes - never
        return {"often": sorted(often), "sometimes": sorted(sometimes - often), "others": sorted(others)}

    def _wanted(self, a: dict) -> bool:
        """Someone from the lists is in it."""
        want = {i for ids in self._tiers().values() for i in ids}
        return any(p.get("id") in want for p in a.get("people") or [])

    def ok(self, a: dict, sid: str, kind: str, again: bool = True, similar: bool | None = None) -> bool:
        """[again]: not shown lately (AGAIN_AFTER); [similar] (default: as again): no duplicate of, or photo from the
        same moment as, one shown lately."""
        similar = again if similar is None else similar
        if a.get("type", "IMAGE") != "IMAGE" or a.get("isTrashed") or a.get("isOffline") or a.get("isArchived"):
            return False
        if a.get("visibility") not in (None, "timeline"):
            return False
        aid = a.get("id", "")
        if not aid or aid in self.hidden or aid in self.dull:
            return False
        now = time.time()
        if again and now - self.shown.get(aid, 0) < (MEMORY_AGAIN if kind == "memory" else AGAIN_AFTER):
            return False
        never = self._ids(self.settings["never"])
        if any(p.get("id") in never for p in a.get("people") or []):
            return False
        # no duplicate of, or photo from the same moment as, one shown lately: favourites too (12-09)
        dup = a.get("duplicateId")
        if similar and dup and now - self.dups.get(dup, 0) < AGAIN_AFTER:
            return False
        t = _taken(a)
        if t and similar:                           # one photo of a moment
            # the same few minutes (a burst, a retake: near the same picture) not for a month; the same hour-ish event
            # (SIMILAR either side) only for a few days. A month on the whole event blocked ~70% of each person's best
            # photos and people ran out by mid-afternoon (12-10)
            b = int(t // BURST); r = SIMILAR // BURST + 1; close = NEAR_SAME // BURST + 1
            for d in range(-r, r + 1):
                if now - self.moments.get(str(b + d), 0) < (AGAIN_AFTER if abs(d) <= close else EVENT_AGAIN):
                    return False
        if kind == "favorite":                      # the Nest leaves favourites' quality alone
            return True
        ex = a.get("exifInfo") or {}
        name = a.get("originalFileName") or ""
        if SCREENSHOT.search(name) or ("png" in (a.get("originalMimeType") or "").lower() and not ex.get("make")):
            return False
        if _screen_shaped(a) and not ex.get("make") and not ex.get("model"):
            return False                            # a phone screen's shape and no camera: a screenshot sent on
        w, h = _dims(a)
        if w and h and min(w, h) < MIN_SIDE:
            return False
        return True

    async def _accept(self, a: dict, sid: str, kind: str, again: bool = True, similar: bool | None = None) -> bool:
        """The close look before showing a photo: its people's faces (fetched if the search left them out) and the
        rules again with them. Favourites are as the family chose them."""
        if not a.get("_faces"):
            await self._faces_of(a)
        if kind == "favorite":
            # favourites skip the quality checks (the family chose them), but the frame is for people: one with
            # nobody in it (a grave with flowers, a view) isn't shown, nor one whose faces the crop cuts off (12-09)
            if self.ok(a, sid, kind, again, similar) and self.all_faces(a) and not self.cut_off(a):
                return True
            self.dull.add(a["id"])
            return False
        r = ("ok" if not self.ok(a, sid, kind, again, similar) else "small face" if not self._big_face(a)
             else "cut off" if self.cut_off(a) else "" if await self._sharp(a) else "not sharp/lit/collage")
        if not r:
            return True
        self.why[r] = self.why.get(r, 0) + 1
        self.dull.add(a["id"])
        return False

    async def _sharp(self, a: dict) -> bool:
        """The main face is in focus (not soft, shaken or blown up from a small old picture) and lit (not a dark
        backlit face or a washed-out one); and a photo, not a collage or a picture in a white frame."""
        faces = self._faces(a)
        box = max(faces, key=lambda f: (f[2] - f[0]) * (f[3] - f[1])) if faces else None
        try:
            data = await self.preview(a["id"])
        except ImmichError:
            return True
        self.previews[a["id"]] = data                   # shown next: no second download
        while len(self.previews) > 6:
            self.previews.pop(next(iter(self.previews)))
        if await self.hass.async_add_executor_job(bordered, data):
            _LOGGER.debug("pane photos: %s is a collage or framed picture", a.get("originalFileName"))
            return False
        if box is None:
            return True
        score = await self.hass.async_add_executor_job(sharpness, data, box)
        if score is not None and score < SHARP_MIN:
            _LOGGER.debug("pane photos: %s is soft (%.0f)", a.get("originalFileName"), score)
            return False
        if shaky(a, score):
            _LOGGER.debug("pane photos: %s was taken hand-held in dim light", a.get("originalFileName"))
            return False
        light = await self.hass.async_add_executor_job(face_light, data, box)
        if light is not None and not FACE_LIGHT[0] <= light <= FACE_LIGHT[1]:
            _LOGGER.debug("pane photos: %s has a %s face (%.0f)", a.get("originalFileName"),
                          "dark" if light < FACE_LIGHT[0] else "washed-out", light)
            return False
        return True

    def _big_face(self, a: dict) -> bool:
        """Someone from the lists is the subject: their face is a real part of the picture, not small in the back."""
        want = {i for ids in self._tiers().values() for i in ids}
        for p in a.get("people") or []:
            if p.get("id") not in want:
                continue
            for f in p.get("faces") or []:
                ih = f.get("imageHeight") or 0
                if ih and (f["boundingBoxY2"] - f["boundingBoxY1"]) / ih >= FACE_MIN:
                    return True
        return False

    async def _faces_of(self, a: dict) -> None:
        """Who's in it (picture-search results come without) and where their faces are: Immich keeps the boxes apart
        (GET /faces?id=), so they're put with each person here."""
        try:
            if not a.get("people"):
                d = await self.api("GET", f"/assets/{a['id']}")
                a["people"] = (d or {}).get("people") or []
                for k in ("exifInfo", "isFavorite", "duplicateId"):
                    if k in (d or {}) and k not in a:
                        a[k] = d[k]
            faces = await self.api("GET", f"/faces?id={a['id']}") or []
        except ImmichError as e:
            _LOGGER.debug("pane photos: faces of a photo: %s", e)
            return
        by: dict[str, list] = {}
        for f in faces:
            pid = (f.get("person") or {}).get("id")
            if pid:
                by.setdefault(pid, []).append(f)
        deg = self.turns.get(a["id"])
        for p in a.get("people") or []:
            p["faces"] = by.get(p.get("id"), [])
            for f in p["faces"] if deg else []:
                turn_face(f, deg)
        a["_faces"] = True

    async def preview(self, aid: str) -> bytes:
        """Immich's screen-size picture of it, stood up if it's stored sideways."""
        data, _ = await self.api("GET", f"/assets/{aid}/thumbnail?size=preview", raw=True)
        deg = self.turns.get(aid)
        if deg and data:
            data = await self.hass.async_add_executor_job(turned, data, deg)
        return data

    async def _full(self, a: dict) -> dict:
        """Memories come without people and EXIF: fill them in (once) before judging the photo."""
        if "exifInfo" not in a or not a.get("people"):
            try:
                d = await self.api("GET", f"/assets/{a['id']}")
                for k in ("exifInfo", "people", "isFavorite", "duplicateId"):
                    if k in (d or {}):
                        a[k] = d[k]
            except ImmichError as e:
                _LOGGER.debug("pane photos: details of a memory photo: %s", e)
            a.setdefault("exifInfo", {})
            a.setdefault("people", [])
        return a

    async def _memory_photo(self, sid: str, assets: list[dict], skip: dict | None = None, tall: bool | None = None) -> dict | None:
        """The best photo of a memory: one with people from the lists (a museum or a view on its own isn't a memory
        worth showing), the household before grandparents before others. Details are fetched for a few at a time."""
        best, best_score, looked = None, 0, 0
        for a in assets:
            if (skip is not None and a.get("id") == skip.get("id")) or not self.ok(a, sid, "memory") or (tall is not None and _tall(a) != tall):
                continue
            if "exifInfo" not in a or not a.get("people"):
                if looked >= MEMORY_LOOK:
                    continue
                looked += 1
            await self._full(a)
            score = self._score(a) if self.ok(a, sid, "memory") else 0
            if score > best_score:
                best, best_score = a, score
                if score >= WEIGHTS["often"]:
                    break
        return best

    def _score(self, a: dict) -> int:
        """How much the people in a photo are wanted: the best tier in it (0: nobody from the lists)."""
        tiers = self._tiers()
        ids = {p.get("id") for p in a.get("people") or []}
        return max((WEIGHTS[k] for k, v in tiers.items() if ids & set(v)), default=0)

    async def _person_photo(self, pid: str, sid: str, tall: bool | None = None, near: float | None = None,
                            skip: str | None = None) -> dict | None:
        buf = self.buffers.setdefault(pid, [])
        tried = self.tried.setdefault(pid, set())
        for _ in range(4):
            # what's left fits [tall]/[skip] (else it waits for another pick): when nothing does, more from further down
            if not any(a.get("id") != skip and (tall is None or _tall(a) == tall) for a in buf):
                d = self.depth.get(pid, 0)
                if d > DEEPEST:
                    # gone all the way down: from the top again (what's been shown or turned down stays out). A dead
                    # end here left only favourites and recents, ~16 photos round and round (12-10, ten screens)
                    if tried and pid not in self.wrapped:
                        self.wrapped.add(pid)
                        tried.clear()
                        self.depth[pid] = d = 0
                        _LOGGER.info("pane photos: through all of a person's photos: from the top again")
                    else:
                        return None
                # their best people shots first, then further down the ranking, 300 at a time
                # step 0: the best of the top 300; 1: the rest of them; 2 on: the next 300 each time
                ranked = await self._ranked({"personIds": [pid]}, 3, start=1 if d <= 1 else 3 * (d - 1) + 1, q=QUERIES[0])
                if ranked is not None:
                    cand = self._best(ranked, 30) if d == 0 else ranked
                    if not ranked:
                        self.depth[pid] = DEEPEST + 1           # nothing further down
                else:                                           # no picture search: random ones
                    cand = await self.api("POST", "/search/random", {"personIds": [pid], "type": "IMAGE", "size": 60,
                                                                      "withExif": True, "withPeople": True}) or []
                cand = [a for a in cand if a.get("id") not in tried]
                random.shuffle(cand)
                buf.extend(cand)
                tried.update(a.get("id") for a in cand)
                self.depth[pid] = self.depth.get(pid, 0) + 1
                if not cand:
                    continue
            n = len(buf)
            keep = []
            for a in buf:
                if self.ok(a, sid, "people"):
                    keep.append(a)
                elif self.ok(a, sid, "people", again=False, similar=False):
                    self.reserve[a["id"]] = _slim(a)                    # shown lately, or like one: kept for later
            buf[:] = keep
            while len(self.reserve) > RESERVE_MAX:
                self.reserve.pop(next(iter(self.reserve)))
            if n - len(buf):
                self.why["shown lately or like one"] = self.why.get("shown lately or like one", 0) + n - len(buf)
            pick = [a for a in buf if a.get("id") != skip and (tall is None or _tall(a) == tall)]
            if near is not None and pick:
                pick.sort(key=lambda a: abs(_taken(a) - near))
            if pick:
                buf.remove(pick[0])
                return pick[0]
        return None

    def _kind(self, sid: str, used_up: set[str]) -> str:
        """Which source next. [used_up]: ones with nothing left to show this time (tried, found nothing)."""
        st = self.screens.setdefault(sid, {"since_memory": MEMORY_EVERY, "memory": None})
        if "memory" not in used_up and (st.get("memory") or (self.memories and st["since_memory"] >= MEMORY_EVERY)):
            return "memory"
        kinds = [("people", 45), ("favorite", 35 if self.favs else 0), ("recent", 20 if self.recent else 0)]
        kinds = [(k, w) for k, w in kinds if w and k not in used_up] or [("people", 1)]
        return random.choices([k for k, _ in kinds], [w for _, w in kinds])[0]

    async def _choose(self, sid: str) -> tuple[str, dict, dict | None] | None:
        """(kind, the photo, the memory it's from)."""
        st = self.screens.setdefault(sid, {"since_memory": MEMORY_EVERY, "memory": None})
        used_up: set[str] = set()
        tried: set[int] = set()                     # memories with nobody wanted in what was looked at this time
        for _ in range(20):
            kind = self._kind(sid, used_up)
            if kind == "memory":
                run = st.get("memory")
                if run is None:                     # the next memory with something left to show
                    mems = [m for m in self.memories if id(m) not in tried and any(self.ok(a, sid, "memory") for a in m["assets"])]
                    if not mems:
                        st["since_memory"] = 0
                        used_up.add("memory")
                        continue
                    run = st["memory"] = {"m": mems[0], "left": MEMORY_RUN}
                    self.memories.remove(mems[0])
                    self.memories.append(mems[0])   # to the back of the queue
                a = await self._memory_photo(sid, run["m"]["assets"])
                while a is not None and not await self._accept(a, sid, kind):
                    a = await self._memory_photo(sid, run["m"]["assets"])
                run["left"] -= 1
                if a is None and run["m"] in self.memories and all("exifInfo" in x for x in run["m"]["assets"]) \
                        and not any(self._score(x) for x in run["m"]["assets"]):
                    self.memories.remove(run["m"])  # nobody we want in any of it: not a memory for this frame
                if a is None and run["left"] == MEMORY_RUN - 1:
                    tried.add(id(run["m"]))           # nothing in this one: straight on to the next memory
                    st["memory"] = None
                    continue
                if run["left"] <= 0 or a is None:
                    st["memory"], st["since_memory"] = None, 0
                if a is not None:
                    return kind, a, run["m"]
                continue
            st["since_memory"] += 1
            if kind == "favorite":
                pick = [a for a in random.sample(self.favs, min(60, len(self.favs))) if self.ok(a, sid, kind)]
                for a in pick[:8]:
                    if await self._accept(a, sid, kind):
                        return kind, a, None
                if not pick:
                    used_up.add(kind)
            elif kind == "recent":
                pick = [a for a in random.sample(self.recent, min(60, len(self.recent))) if self.ok(a, sid, kind)]
                for a in pick[:8]:
                    if await self._accept(a, sid, kind):
                        return kind, a, None
                if not pick:
                    used_up.add(kind)
            else:
                tiers = {k: v for k, v in self._tiers().items() if v}
                if not tiers:
                    continue
                tier = random.choices(list(tiers), [WEIGHTS[k] for k in tiers])[0]
                pid = random.choice(tiers[tier])
                for _ in range(6):
                    a = await self._person_photo(pid, sid)
                    if a is None:
                        break
                    if await self._accept(a, sid, kind):
                        return kind, a, None
        return None

    async def _oldest(self, sid: str) -> tuple[str, dict, dict | None] | None:
        """When everything fresh is used up (a busy day across several screens): rather than an empty frame, a photo
        shown before. First one shown longest ago that's still no duplicate of, or from the same moment as, anything
        shown lately; only if there's none of those, the one shown longest ago at all (12-09: repeats only when
        there's nothing else)."""
        seen: set[str] = set()
        pool = []
        pools = [("favorite", self.favs), ("recent", self.recent), *[("people", b) for b in self.buffers.values()],
                 ("people", list(self.reserve.values())), *[("memory", m["assets"]) for m in self.memories]]
        for kind, xs in pools:
            for a in xs:
                aid = a.get("id")
                if aid in seen or time.time() - self.lonely.get(aid, 0) < 86400:
                    continue
                if self.ok(a, sid, kind, again=False, similar=False):
                    seen.add(aid); pool.append((self._last_like(a), kind, a))
        # the one longest since it, or one like it, was on a screen: with thousands kept back, that's days ago, not the
        # same few favourites every half hour (12-10)
        pool.sort(key=lambda x: x[0])
        for last, kind, a in pool[:12]:
            if await self._accept(a, sid, kind, again=False, similar=False):
                _LOGGER.info("pane photos: nothing fresh; showing one again (it or one like it shown %.1f days ago; "
                             "%d to choose from)", (time.time() - last) / 86400, len(pool))
                return kind, a, None
            self.reserve.pop(a["id"], None)         # turned down (soft, small face...): not for the frame
        return None

    def _last_like(self, a: dict) -> float:
        """When it, its duplicate or a photo from its moment (SIMILAR either side) was last shown."""
        last = max(self.shown.get(a.get("id", ""), 0), self.dups.get(a.get("duplicateId") or "", 0))
        t = _taken(a)
        if t:
            b = int(t // BURST); r = SIMILAR // BURST + 1
            last = max([last] + [self.moments.get(str(b + d), 0) for d in range(-r, r + 1)])
        return last

    async def _partner(self, sid: str, kind: str, a: dict, mem: dict | None) -> dict | None:
        """Another tall photo to go beside a tall one: the same memory, or the same person close in time; never a
        second copy of the same moment (a burst, a duplicate, the same shot saved twice)."""
        b = await self._partner_of(sid, kind, a, mem)
        if b is None or _same_moment(a, b) or not await self._accept(b, sid, "memory" if mem is not None else kind):
            return None
        return b

    async def _partner_of(self, sid: str, kind: str, a: dict, mem: dict | None) -> dict | None:
        t = _taken(a)
        if mem is not None:
            b = await self._memory_photo(sid, [x for x in mem["assets"] if not _same_moment(a, x)], skip=a, tall=True)
            if b is not None:
                return b                            # else: the same person, another time (below)
        pool = self.favs if kind == "favorite" else self.recent if kind == "recent" else []
        near = sorted((b for b in pool if b.get("id") != a.get("id") and not _same_moment(a, b) and _tall(b) and self.ok(b, sid, kind)), key=lambda b: abs(_taken(b) - t))
        if near and abs(_taken(near[0]) - t) < 3 * 86400:
            return near[0]
        want = {i for ids in self._tiers().values() for i in ids}
        if near:
            return near[0]
        # someone in it, at another time; else anyone the frame is for: a tall photo alone is the last resort
        mine = [p.get("id") for p in a.get("people") or [] if p.get("id") in want]
        others = [i for i in want if i not in mine]
        random.shuffle(others)
        # someone else only from what's already fetched: a search for a tall one went 4 steps deeper into their photos
        # each time and used people up within hours (12-10)
        for pid in mine[:2]:
            b = await self._person_photo(pid, sid, tall=True, near=t, skip=a.get("id"))
            if b is not None and not _same_moment(a, b):
                return b
        for pid in others:
            if not any(_tall(x) and x.get("id") != a.get("id") for x in self.buffers.get(pid) or []):
                continue
            b = await self._person_photo(pid, sid, tall=True, skip=a.get("id"))
            if b is not None and not _same_moment(a, b):
                return b
        return None

    # ------------------------------------------------------------------ answers
    def _night(self) -> bool:
        n = self.settings.get("night") or []
        if len(n) != 2:
            return False
        try:
            a, b = (datetime.strptime(x, "%H:%M").time() for x in n)
        except ValueError:
            return False
        now = dt_util.now().time()
        return (a <= now or now < b) if a > b else (a <= now < b)

    def caption(self, a: dict, mem: dict | None) -> str:
        if not self.settings.get("captions", True):
            return ""
        ex = a.get("exifInfo") or {}
        country = ex.get("country") or ""
        place = ex.get("city") or ex.get("state") or ""
        if place and country and country not in ("United States of America", "United States", "USA"):
            place = f"{place}, {country}" if ex.get("city") else country
        d = _local(a)
        if mem is not None:
            when = "1 year ago today" if mem["years"] == 1 else f"{mem['years']} years ago today"
        else:
            when = d.strftime("%B %Y") if d else ""
        return " · ".join(x for x in (when, place) if x)

    def item(self, a: dict, slot: float = SCREEN) -> dict:
        w, h = _dims(a)
        self.issued[a["id"]] = time.time()
        return {"id": a["id"], "src": f"/api/pane/photo/{a['id']}" + (f"?turn={TURNS[a['id']]}" if a["id"] in TURNS else ""), "w": w, "h": h, "fav": bool(a.get("isFavorite")),
                **self._focus(a, slot)}

    def cut_off(self, a: dict) -> bool:
        """Its person would show low on the screen or at its edge however it's cropped (see badly_placed)."""
        slot = HALF if _tall(a) else SCREEN
        faces = self._faces(a)
        return badly_placed(on_screen(a, self._focus(a, slot), slot, faces), slot == HALF)

    @staticmethod
    def all_faces(a: dict) -> list[tuple[float, float, float, float]]:
        return [(f["boundingBoxX1"] / f["imageWidth"], f["boundingBoxY1"] / f["imageHeight"],
                 f["boundingBoxX2"] / f["imageWidth"], f["boundingBoxY2"] / f["imageHeight"])
                for p in a.get("people") or [] for f in p.get("faces") or []
                if (f.get("imageWidth") or 0) > 0 and (f.get("imageHeight") or 0) > 0]

    def _faces(self, a: dict) -> list[tuple[float, float, float, float]]:
        """The faces of the people wanted (else anyone's), as 0-1 boxes across the picture."""
        want = {i for ids in self._tiers().values() for i in ids}
        boxes: dict[bool, list] = {True: [], False: []}
        for p in a.get("people") or []:
            for f in p.get("faces") or []:
                iw, ih = f.get("imageWidth") or 0, f.get("imageHeight") or 0
                if iw > 0 and ih > 0:
                    boxes[p.get("id") in want].append((f["boundingBoxX1"] / iw, f["boundingBoxY1"] / ih,
                                                       f["boundingBoxX2"] / iw, f["boundingBoxY2"] / ih))
        return boxes[True] or boxes[False]

    def _focus(self, a: dict, slot: float) -> dict:
        """Where to crop a photo to fill its space (slot: width/height) so its people stay in view, a little zoomed
        in when they're small. Always a fill, never a small picture with bars: a tall photo alone is cropped around
        its people (the biggest face when they don't all fit), or its upper part, where heads usually are."""
        w, h = _dims(a)
        faces = self._faces(a)
        if not w or not h:
            return {}
        ar = w / h
        wf, hf = (slot / ar, 1.0) if ar > slot else (1.0, ar / slot)     # how much of the picture a plain cover shows
        if not faces:
            return {"fx": 0.5, "fy": 0.33 if ar < 1 else 0.4}
        x1, y1 = min(b[0] for b in faces), min(b[1] for b in faces)
        x2, y2 = max(b[2] for b in faces), max(b[3] for b in faces)
        bw, bh = x2 - x1, y2 - y1
        if bw * 1.2 > wf or bh * 1.4 > hf:                               # they don't all fit in a fill
            if ar < 1 and slot > 1:                                       # a tall one alone: keep the biggest face
                b = max(faces, key=lambda f: (f[2] - f[0]) * (f[3] - f[1]))
                return {"fx": round((b[0] + b[2]) / 2, 3), "fy": round((b[1] + b[3]) / 2 + (b[3] - b[1]) * 0.25, 3)}
            return {"fx": round((x1 + x2) / 2, 3), "fy": round(y1 + bh * 0.4, 3)}
        zoom = max(1.0, min(wf / (bw * 2.2), hf / (bh * 2.6), MAX_ZOOM))
        # faces a little above the middle: room for shoulders, none wasted above the heads
        return {"fx": round((x1 + x2) / 2, 3), "fy": round((y1 + y2) / 2 + bh * 0.25, 3), "zoom": round(zoom, 2)}

    def mark(self, sid: str, a: dict) -> None:
        now = time.time()
        self.shown[a["id"]] = now
        if a.get("duplicateId"):
            self.dups[a["duplicateId"]] = now
        t = _taken(a)
        if t:
            self.moments[str(int(t // BURST))] = now

    async def next(self, sid: str) -> dict:
        """The screen's next answer: the one picked ahead for it (instant), then the one after is picked ahead."""
        task = self.pre_tasks.get(sid)
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)          # a screen starting up while its first pick is still on the way
            except Exception:                       # noqa: BLE001 - picked again below
                pass
        pre = self.pre.pop(sid, None)
        if pre is not None and time.time() - pre[0] < PRE_MAX and not self._night():
            out = pre[1]
        else:
            out = await self._pick(sid)
        self._ahead(sid)
        return out

    def _ahead(self, sid: str) -> None:
        """Pick [sid]'s next answer now, and fetch its pictures, in the background."""
        t = self.pre_tasks.get(sid)
        if t is not None and not t.done():
            return

        async def run() -> None:
            out = await self._pick(sid)
            if not out.get("items"):
                return                              # night or nothing: asked for again next time
            for it in out["items"]:
                aid = it.get("id")
                if aid and aid not in self.ready_bytes:
                    data = self.previews.pop(aid, None)
                    if data is None:
                        try:
                            data = await self.preview(aid)
                        except ImmichError:
                            data = None
                    if data:
                        self.ready_bytes[aid] = data
            while len(self.ready_bytes) > 24:      # screens that went away: their pictures don't pile up
                self.ready_bytes.pop(next(iter(self.ready_bytes)))
            self.pre[sid] = (time.time(), out)

        self.pre_tasks[sid] = self.hass.async_create_background_task(run(), f"pane photo ahead {sid}")

    async def _pick(self, sid: str) -> dict:
        every = int(self.settings.get("every") or 60)
        if self._night():
            return {"night": True, "every": every}
        async with self.lock:
            try:
                await self.refresh()
                for _ in range(4):
                    self.why = {}
                    got = await self._choose(sid)
                    if got is None or got[0] != "people":
                        _LOGGER.info("pane photos: no people photo this time: %s; depth %s, buffers %s", self.why or "none tried",
                                     {k[:4]: v for k, v in self.depth.items()}, {k[:4]: len(v) for k, v in self.buffers.items()})
                    got = got or await self._oldest(sid)
                    if got is None:
                        return {"none": True, "every": every, "message": "No photos to show yet."}
                    kind, a, mem = got
                    items = [a]
                    if _tall(a):
                        b = await self._partner(sid, kind, a, mem)
                        if b is not None:
                            items.append(b)
                    for x in items:                     # face boxes, to crop around the people
                        if not x.get("_faces"):
                            await self._faces_of(x)
                    # a tall photo with no faces alone fills the screen with its top half (a favourite of a man
                    # looking down showed only his hair, 12-08): only beside another, where nearly all of it shows
                    if len(items) == 2 or not _tall(a) or self.all_faces(a):
                        break
                    self.shown[a["id"]] = time.time() - AGAIN_AFTER + 86400     # not alone again today
                    self.lonely[a["id"]] = time.time()                           # (nor as the fallback's pick)
                for x in items:
                    self.mark(sid, x)
            except ImmichError as e:
                _LOGGER.warning("pane photos: %s", e)
                return {"none": True, "every": min(every, 120), "message": "The photos can't be reached right now."}
        self.save()
        if len(self.issued) > 2000:
            self.issued = dict(sorted(self.issued.items(), key=lambda kv: kv[1])[-1000:])
        slot = HALF if len(items) == 2 else SCREEN
        # each photo's own caption (a partner can be from another time and place); one caption for the screen only
        # when they share it, else none there (the layout shows each on its photo)
        in_mem = {x.get("id") for x in (mem or {}).get("assets", [])}
        caps = [self.caption(x, mem if x.get("id") in in_mem or x is a else None) for x in items]
        out = [{**self.item(x, slot), "caption": c} for x, c in zip(items, caps)]
        return {"items": out, "pair": len(items) == 2, "tall": len(items) == 1 and _tall(a),
                "caption": caps[0] if len(set(caps)) == 1 else "", "kind": kind, "every": every}

    async def do(self, op: str, ids: list[str], value: bool) -> None:
        ids = [i for i in ids if UUID.match(i) and i in self.issued]
        if not ids:
            return
        if op == "hide":
            self.hidden.update(ids)
            self.save()
            return
        await self.api("PUT", "/assets", {"ids": ids, "isFavorite": bool(value)})
        for pool in (self.favs, self.recent, *self.buffers.values(), *[m["assets"] for m in self.memories]):
            for a in pool:
                if a.get("id") in ids:
                    a["isFavorite"] = bool(value)
        self.hub.command({"cmd": "photo", "fav": {i: bool(value) for i in ids}})

    def set_settings(self, new: dict) -> dict:
        self.settings = {**self.settings, **{k: v for k, v in new.items() if k in DEFAULTS}}
        self.save()
        self.hub.command({"cmd": "photo", "every": int(self.settings.get("every") or 60), "next": True})
        return self.settings


def on_screen(a: dict, it: dict, slot: float, faces: list | None = None) -> list[tuple[float, float, float, float]]:
    """Where a photo's faces land in its space (0-1 boxes), cropped as the frame crops it (Render.kt's cover with
    focus and zoom: the visible part is centred on the focus where it can be, never past the picture's edges)."""
    w, h = _dims(a)
    if not w or not h:
        return []
    ar = w / h
    zoom = max(1.0, float(it.get("zoom") or 1))
    ww, wh = ((slot / ar, 1.0) if ar > slot else (1.0, ar / slot))
    ww, wh = ww / zoom, wh / zoom
    x0 = min(max(float(it.get("fx", 0.5)) - ww / 2, 0.0), 1 - ww)
    y0 = min(max(float(it.get("fy", 0.5)) - wh / 2, 0.0), 1 - wh)
    out = []
    for x1, y1, x2, y2 in (Photos.all_faces(a) if faces is None else faces):
        out.append(((x1 - x0) / ww, (y1 - y0) / wh, (x2 - x0) / ww, (y2 - y0) / wh))   # may run past the edges
    return out


FACE_TOP, HALF_TOP, BIG_TOP, BIG = 0.5, 0.6, 0.6, 0.35  # a face's top on screen no lower than this (one of a pair
FACE_OFF = 1.05                 # of tall photos, or a face over 35% of the height: lower), nor its bottom running
                                # this far past the screen's, nor more than half of it past a side (cut off)


def well_placed(f: tuple[float, float, float, float], half: bool = False) -> bool:
    x1, y1, x2, y2 = f
    top = BIG_TOP if y2 - y1 > BIG else HALF_TOP if half else FACE_TOP
    off = max(0.0, -x1) + max(0.0, x2 - 1)            # past a side: cut off only when most of it is gone
    return y1 < top and y2 <= FACE_OFF and off <= (x2 - x1) / 2


def badly_placed(faces: list[tuple[float, float, float, float]], half: bool = False) -> bool:
    """None of its people's faces, cropped as it will show, sits well (not low under the clock, not cut off): they're
    at the very edge of the photo, so no crop can bring them into view and it isn't shown."""
    return bool(faces) and not any(well_placed(f, half) for f in faces)


# ---------------------------------------------------------------------- the pictures
class PhotoView(HomeAssistantView):
    """A photo the frame handed out, at screen size (Immich's preview), for a signed-in screen."""

    url = "/api/pane/photo/{asset_id}"
    name = "api:pane:photo"
    requires_auth = True
    cors_allowed = True       # a Nest Hub runs Pane inside HA's cast receiver (another origin)

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, asset_id: str) -> web.StreamResponse:
        ph = _photos(self.hass)                 # the live one (the code can be reloaded without a restart)
        if not UUID.match(asset_id) or asset_id not in ph.issued:
            return web.Response(status=404)
        try:
            data = ph.ready_bytes.pop(asset_id, None) or ph.previews.pop(asset_id, None)
            ctype = "image/jpeg"
            if data is None:
                data = await ph.preview(asset_id)
        except ImmichError as e:
            _LOGGER.warning("pane photos: %s", e)
            return web.Response(status=502)
        return web.Response(body=data, content_type=ctype.split(";")[0],
                            headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------------- set up
def _photos(hass: HomeAssistant) -> Photos:
    return hass.data["pane_photos"]


async def setup(hass: HomeAssistant, hub: Any) -> Photos:
    ph = Photos(hass, hub)
    await ph.load()
    hass.data["pane_photos"] = ph
    if not hass.data.get("pane_view_photo"):   # once per HA start (views can't be replaced)
        hass.http.register_view(PhotoView(hass))
        hass.data["pane_view_photo"] = True
    for cmd in (ws_next, ws_do):
        websocket_api.async_register_command(hass, cmd)

    async def photo_settings(call: ServiceCall) -> dict:
        new = dict(call.data)
        if "night_start" in new or "night_end" in new:
            n = ph.settings.get("night") or ["22:00", "06:00"]
            start, end = new.pop("night_start", n[0]), new.pop("night_end", n[1])
            new["night"] = [] if not start or not end else [str(start)[:5], str(end)[:5]]
        settings = ph.set_settings(new)
        await ph.refresh(force=True)
        known = set(ph.people)
        unknown = [n for k in ("often", "sometimes", "never") for n in settings[k] if n not in known]
        return {**settings, "unknown_names": unknown}

    async def photo_hide(call: ServiceCall) -> dict:
        """Photos kept off the frame by id (they stay in Immich), e.g. ones found in a review (12-09: screens)."""
        ids = [i for i in call.data["ids"] if UUID.match(i)]
        if call.data.get("unhide"):
            ph.hidden.difference_update(ids)
        else:
            ph.hidden.update(ids)
            for sid in list(ph.pre):                # a picked-ahead answer with one of them: picked again
                if any(it.get("id") in ids for it in ph.pre[sid][1].get("items") or []):
                    ph.pre.pop(sid, None)
        ph.save()
        return {"hidden": len(ph.hidden)}

    async def photo_turn(call: ServiceCall) -> dict:
        """Photos stored sideways (an old camera held turned, its EXIF saying upright): degrees clockwise that stand
        each up (0: as stored). Found by a look at the pixels on the HA host; nothing leaves the house (12-09)."""
        for aid, deg in call.data["turns"].items():
            if not UUID.match(aid):
                continue
            if int(deg) % 360:
                ph.turns[aid] = int(deg) % 360
            else:
                ph.turns.pop(aid, None)
            ph.dull.discard(aid)                    # judged again, the right way up
            ph.previews.pop(aid, None)
            ph.ready_bytes.pop(aid, None)
            for sid in list(ph.pre):
                if any(it.get("id") == aid for it in ph.pre[sid][1].get("items") or []):
                    ph.pre.pop(sid, None)
        ph.save()
        return {"turned": len(ph.turns)}

    hass.services.async_register(DOMAIN, "photo_turn", photo_turn, vol.Schema({
        vol.Required("turns"): {str: vol.All(vol.Coerce(int), vol.In([0, 90, 180, 270]))}}), supports_response=SupportsResponse.OPTIONAL)

    hass.services.async_register(DOMAIN, "photo_hide", photo_hide, vol.Schema({
        vol.Required("ids"): vol.All(vol.Coerce(list), [str]), vol.Optional("unhide", default=False): bool}),
        supports_response=SupportsResponse.OPTIONAL)

    names = vol.All(vol.Coerce(list), [str])
    hass.services.async_register(DOMAIN, "photo_settings", photo_settings, vol.Schema({
        vol.Optional("often"): names, vol.Optional("sometimes"): names, vol.Optional("never"): names,
        vol.Optional("others"): bool, vol.Optional("every"): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
        vol.Optional("captions"): bool, vol.Optional("night_start"): vol.Any(str, None),
        vol.Optional("night_end"): vol.Any(str, None)}), supports_response=SupportsResponse.OPTIONAL)
    return ph


def _screen_ok(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> bool:
    s = hass.data[DOMAIN].screens.get(msg["screen_id"])
    if s is None or not s.connected:
        connection.send_error(msg["id"], "unknown_screen", "This screen isn't linked")
        return False
    return True


@websocket_api.websocket_command({vol.Required("type"): "pane/photo/next", vol.Required("screen_id"): str})
@websocket_api.async_response
async def ws_next(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not _screen_ok(hass, connection, msg):
        return
    connection.send_result(msg["id"], await _photos(hass).next(msg["screen_id"]))


@websocket_api.websocket_command({vol.Required("type"): "pane/photo/do", vol.Required("screen_id"): str,
                                  vol.Required("op"): vol.In(["favorite", "hide"]), vol.Required("ids"): [str],
                                  vol.Optional("value", default=True): bool})
@websocket_api.async_response
async def ws_do(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not _screen_ok(hass, connection, msg):
        return
    try:
        await _photos(hass).do(msg["op"], msg["ids"], msg["value"])
    except ImmichError as e:
        connection.send_error(msg["id"], "immich", str(e))
        return
    connection.send_result(msg["id"])
