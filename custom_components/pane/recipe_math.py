"""Recipe numbers, without Home Assistant: scaling quantities, kitchen fractions (1 ½ cups), ingredient lines, a plain
parser for ingredient text, and schema.org Recipe (JSON-LD) in and out. Deterministic, so the same recipe always reads
the same; recipes.py does the rest."""

from __future__ import annotations

import html
import json
import re
from fractions import Fraction
from typing import Any

# --------------------------------------------------------------------------- units
UNITS = {
    "cup": ("cup", "cups", "c", "c."),
    "tbsp": ("tbsp", "tbsp.", "tbs", "tbl", "tablespoon", "tablespoons", "t", "tbsps"),
    "tsp": ("tsp", "tsp.", "teaspoon", "teaspoons", "tsps"),
    "oz": ("oz", "oz.", "ounce", "ounces"),
    "fl oz": ("fl oz", "fl. oz", "fl. oz.", "fluid ounce", "fluid ounces", "floz"),
    "lb": ("lb", "lb.", "lbs", "lbs.", "pound", "pounds"),
    "pint": ("pint", "pints", "pt"),
    "quart": ("quart", "quarts", "qt"),
    "g": ("g", "gram", "grams", "gr", "g."),
    "kg": ("kg", "kilogram", "kilograms", "kgs"),
    "ml": ("ml", "milliliter", "milliliters", "millilitre", "millilitres", "ml."),
    "l": ("l", "liter", "liters", "litre", "litres"),
    "pinch": ("pinch", "pinches"),
    "dash": ("dash", "dashes"),
    "clove": ("clove", "cloves"),
    "can": ("can", "cans", "tin", "tins"),
    "slice": ("slice", "slices"),
    "stick": ("stick", "sticks"),
    "bunch": ("bunch", "bunches"),
    "piece": ("piece", "pieces"),
    "packet": ("packet", "packets", "package", "packages", "pkg"),
    "sprig": ("sprig", "sprigs"),
    "handful": ("handful", "handfuls"),
    "inch": ("inch", "inches", "in"),
}
_UNIT_OF = {alias: u for u, aliases in UNITS.items() for alias in aliases}
# "T" (tablespoon) and "t" (teaspoon) differ only by case
_CASED = {"T": "tbsp", "t": "tsp", "Tbsp": "tbsp", "TBSP": "tbsp", "Tsp": "tsp"}
PLURAL = {"cup": "cups", "pinch": "pinches", "dash": "dashes", "clove": "cloves", "can": "cans", "slice": "slices",
          "stick": "sticks", "bunch": "bunches", "piece": "pieces", "packet": "packets", "sprig": "sprigs",
          "handful": "handfuls", "pint": "pints", "quart": "quarts", "inch": "inches"}
TSP_IN = {"tsp": 1, "tbsp": 3, "cup": 48}       # US volume, in teaspoons
OZ_IN = {"oz": 1, "lb": 16}


def unit_of(text: Any) -> str:
    """A unit as written ("Tablespoons", "T", "g") -> its short name ("tbsp", "g"); unknown ones as written, lowercased."""
    if not isinstance(text, str):
        return ""
    t = text.strip()
    if t in _CASED:
        return _CASED[t]
    k = t.lower()
    return _UNIT_OF.get(k, _UNIT_OF.get(k.rstrip("."), k))


# --------------------------------------------------------------------------- numbers
GLYPH = {Fraction(1, 8): "⅛", Fraction(1, 4): "¼", Fraction(1, 3): "⅓", Fraction(3, 8): "⅜", Fraction(1, 2): "½",
         Fraction(5, 8): "⅝", Fraction(2, 3): "⅔", Fraction(3, 4): "¾", Fraction(7, 8): "⅞"}
_GLYPH_VALUE = {v: k for k, v in GLYPH.items()} | {"⅕": Fraction(1, 5), "⅙": Fraction(1, 6), "⅖": Fraction(2, 5)}


def nearest(x: float, steps: tuple[Fraction, ...]) -> Fraction:
    """x rounded to the nearest whole number plus one of [steps] (fractions of one, 0 included)."""
    whole = int(x)
    best = min((Fraction(whole) + s for s in (*steps, Fraction(1))), key=lambda f: abs(float(f) - x))
    return best


def frac_text(f: Fraction) -> str:
    """2 -> "2", 3/2 -> "1 ½", 1/3 -> "⅓"."""
    whole, part = divmod(f, 1)
    if part == 0:
        return str(int(whole))
    g = GLYPH.get(part, f"{part.numerator}/{part.denominator}")
    return g if whole == 0 else f"{int(whole)} {g}"


EIGHTHS = (Fraction(0), Fraction(1, 8), Fraction(1, 4), Fraction(1, 3), Fraction(3, 8), Fraction(1, 2),
           Fraction(5, 8), Fraction(2, 3), Fraction(3, 4), Fraction(7, 8))
QUARTERS = (Fraction(0), Fraction(1, 4), Fraction(1, 3), Fraction(1, 2), Fraction(2, 3), Fraction(3, 4))
HALVES = (Fraction(0), Fraction(1, 2))
TSP_STEPS = (Fraction(0), Fraction(1, 8), Fraction(1, 4), Fraction(1, 2), Fraction(3, 4))


def _num_text(x: float) -> str:
    """A metric amount: whole numbers, one decimal under 10 (1.5 kg)."""
    if x >= 10 or abs(x - round(x)) < 0.05:
        return str(int(round(x)))
    return f"{x:.1f}"


def amount(qty: float | None, unit: str, factor: float = 1.0) -> tuple[str, str]:
    """(quantity text, unit text) for qty of unit, scaled by factor. Scaled US volumes and weights move to the unit
    that reads best (12 tsp -> ¼ cup, 20 oz -> 1 ¼ lb); unscaled ones keep the unit the recipe used."""
    if qty is None:
        return "", unit
    x = float(qty) * factor
    if x <= 0:
        return "", unit
    u = unit
    if u in TSP_IN:
        if factor != 1:
            tsp = x * TSP_IN[u]
            u = "cup" if tsp >= 12 else "tbsp" if tsp >= 3 else "tsp"
            x = tsp / TSP_IN[u]
        steps = EIGHTHS if u == "cup" else HALVES if u == "tbsp" else TSP_STEPS
        f = nearest(x, steps) or Fraction(1, 8)
        if factor != 1 and u == "cup" and f < 1 and f.denominator == 8:     # ⅜ cup: nobody has that cup, 6 tbsp
            u, x = "tbsp", x * 16
            f = nearest(x, HALVES)
    elif u in OZ_IN:
        if factor != 1:
            oz = x * OZ_IN[u]
            u = "lb" if oz >= 16 else "oz"
            x = oz / OZ_IN[u]
        f = nearest(x, QUARTERS if x < 4 else HALVES) or Fraction(1, 4)
    elif u in ("g", "ml"):
        return str(max(1, int(round(x / 5) * 5 if x >= 50 else round(x)))), u
    elif u in ("kg", "l"):
        return _num_text(x), u
    elif u in ("pinch", "dash"):
        f = nearest(x, HALVES) or Fraction(1, 2)
    else:                                       # counts (eggs, cloves, cans) and anything else
        f = nearest(x, QUARTERS if x < 3 else HALVES if x < 10 else (Fraction(0),)) or Fraction(1, 4)
    return frac_text(f), plural(u, float(f))


def plural(unit: str, n: float) -> str:
    return PLURAL.get(unit, unit) if n > 1 else unit


def line(ing: dict, factor: float = 1.0) -> str:
    """One ingredient as read: "1 ½ cups flour, sifted"."""
    q, u = amount(ing.get("qty"), ing.get("unit") or "", factor)
    item = (ing.get("item") or "").strip()
    if q and not u:
        item = counted(item, _value(q))
    head = " ".join(x for x in (q, u if q or u in ("pinch", "dash") else "", item) if x)
    if not q and u and u not in ("pinch", "dash") and u not in item:
        head = f"{item} ({u})" if item else u
    note = (ing.get("note") or "").strip()
    return f"{head}, {note}" if note and head else head or note


_IRREGULAR = {"leaf": "leaves", "loaf": "loaves", "potato": "potatoes", "tomato": "tomatoes", "knife": "knives",
              "half": "halves", "mouse": "mice", "berry": "berries", "cherry": "cherries", "anchovy": "anchovies"}
_SINGULAR = {v: k for k, v in _IRREGULAR.items()}
UNCOUNTED = {"bread", "rice", "flour", "sugar", "salt", "pepper", "garlic", "butter", "milk", "water", "oil", "cheese",
             "meat", "beef", "pork", "lamb", "chicken", "fish", "mince", "spinach", "parsley", "cilantro", "coriander",
             "basil", "thyme", "mint", "dill", "lettuce", "cream", "yogurt", "yoghurt", "honey", "jam", "chocolate",
             "cocoa", "pasta", "couscous", "oats", "dough", "ginger", "celery", "broccoli", "cabbage", "corn", "fruit",
             "bacon", "ham", "tuna", "salmon", "stock", "broth", "juice", "zest", "vinegar", "sauce", "paste", "powder",
             "spice", "seasoning", "baking", "soda", "yeast", "gelatin", "vanilla", "nutmeg", "cinnamon", "paprika"}


def _value(q: str) -> float:
    """"1 ½" -> 1.5 (a quantity as shown)."""
    return sum(float(_GLYPH_VALUE.get(p, 0)) if p in _GLYPH_VALUE else float(p) for p in q.split())


def counted(item: str, n: float) -> str:
    """Things you count agree with their number: 1 egg, 2 eggs, ½ onion (the last word only; unsure words as they are)."""
    if not item:
        return item
    head, _, last = item.rpartition(" ")
    low = last.lower()
    if not low.isalpha() or len(low) < 3 or low in UNCOUNTED:
        return item
    if n > 1 and any(w.lower().endswith("s") and len(w) > 3 for w in head.split()):
        return item                              # "slices white bread", "cans tomato": already counted
    if n > 1:
        if low in _IRREGULAR:
            new = _IRREGULAR[low]
        elif low.endswith(("s", "sh", "ch", "x")) or low in _SINGULAR:
            return item
        elif low.endswith("y") and low[-2] not in "aeiou":
            new = low[:-1] + "ies"
        else:
            new = low + "s"
    else:
        if low in _SINGULAR:
            new = _SINGULAR[low]
        elif low.endswith("ies") and len(low) > 4:
            new = low[:-3] + "y"
        elif low.endswith(("ches", "shes", "xes")):
            new = low[:-2]
        elif low.endswith("s") and not low.endswith(("ss", "us", "is", "ous")):
            new = low[:-1]
        else:
            return item
    new = new.capitalize() if last[0].isupper() else new
    return f"{head} {new}" if head else new


# --------------------------------------------------------------------------- parsing ingredient text
_NUM = r"(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?\s*[½⅓⅔¼¾⅛⅜⅝⅞⅕⅙⅖]|\d+(?:[.,]\d+)?|[½⅓⅔¼¾⅛⅜⅝⅞⅕⅙⅖])"
_QTY_RE = re.compile(rf"^\s*({_NUM})(?:\s*(?:-|–|to)\s*{_NUM})?\s*", re.UNICODE)


def number(text: str) -> float | None:
    """"1 1/2", "1½", "0,5", "¾" -> a number."""
    t = text.strip().replace(",", ".")
    try:
        if " " in t and "/" in t:
            w, f = t.split(None, 1)
            return float(int(w) + Fraction(f))
        if "/" in t:
            return float(Fraction(t))
        m = re.match(r"^(\d+(?:\.\d+)?)?\s*([½⅓⅔¼¾⅛⅜⅝⅞⅕⅙⅖])$", t)
        if m:
            return float((Fraction(m.group(1)) if m.group(1) else 0) + _GLYPH_VALUE[m.group(2)])
        return float(t)
    except (ValueError, ZeroDivisionError, KeyError):
        return None


def parse_line(text: str) -> dict:
    """A printed ingredient line -> {qty, unit, item, note, original}, without converting anything ("200 g flour"
    stays grams). For recipes the AI couldn't read."""
    original = " ".join(str(text).split())
    rest = original
    qty = None
    m = _QTY_RE.match(rest)
    if m:
        qty = number(m.group(1))
        rest = rest[m.end():]
    unit = ""
    m = re.match(r"^(fl\.?\s*oz\.?|[A-Za-z]+\.?)\s+", rest)
    if m and (m.group(1) in _CASED or m.group(1).lower() in _UNIT_OF or m.group(1).lower().rstrip(".") in _UNIT_OF):
        unit = unit_of(m.group(1))
        rest = rest[m.end():]
    if rest.lower().startswith("of "):
        rest = rest[3:]
    item, _, note = rest.partition(",")
    return {"qty": qty, "unit": unit, "item": item.strip(), "note": note.strip(), "original": original}


# --------------------------------------------------------------------------- times
def duration_text(secs: int) -> str:
    """25 min, 1 h 30 min, 45 sec."""
    secs = int(secs)
    if secs < 60:
        return f"{secs} sec"
    h, m = divmod(round(secs / 60), 60)
    if h and m:
        return f"{h} h {m} min"
    return f"{h} h" if h else f"{m} min"


def iso_duration(secs: int | None) -> str | None:
    if not secs:
        return None
    h, rest = divmod(int(secs), 3600)
    m, s = divmod(rest, 60)
    return "PT" + (f"{h}H" if h else "") + (f"{m}M" if m else "") + (f"{s}S" if s else "")


def parse_iso_duration(text: Any) -> int | None:
    m = re.match(r"^P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", str(text or "").strip(), re.I)
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


# --------------------------------------------------------------------------- cleaning what the AI returns
def _num_or_none(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    if isinstance(v, str):
        n = number(v)
        return n if n and n > 0 else None
    return None


def _text(v: Any, limit: int = 2000) -> str:
    return " ".join(str(v).split())[:limit] if v not in (None, "") else ""


def clean(raw: Any) -> dict:
    """The AI's answer (or a JSON-LD recipe already shaped like ours) -> a recipe:
    {title, servings, ingredients [{qty, unit, item, note, original}], steps [{text, timer_seconds}], source}.
    Raises ValueError when there's no recipe in it."""
    if isinstance(raw, str):
        try:
            raw = json.loads(_json_part(raw))
        except ValueError as e:
            raise ValueError("no recipe in the answer") from e
    if not isinstance(raw, dict):
        raise ValueError("no recipe in the answer")
    ings = []
    for i in raw.get("ingredients") or []:
        if isinstance(i, str):
            i = parse_line(i)
        if not isinstance(i, dict):
            continue
        item = _text(i.get("item"), 200)
        if not item and not i.get("original"):
            continue
        ings.append({"qty": _num_or_none(i.get("qty")), "unit": unit_of(i.get("unit") or ""), "item": item,
                     "note": _text(i.get("note"), 200), "original": _text(i.get("original"), 200)})
    steps = []
    for s in raw.get("steps") or []:
        if isinstance(s, str):
            s = {"text": s}
        if not isinstance(s, dict) or not _text(s.get("text")):
            continue
        t = s.get("timer_seconds")
        t = int(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t <= 86_400 else None
        steps.append({"text": _text(s.get("text")), "timer_seconds": t})
    if not ings and not steps:
        raise ValueError("no recipe in the answer")
    servings = _num_or_none(raw.get("servings"))
    return {"title": _text(raw.get("title"), 120) or "A recipe",
            "servings": max(1, min(100, int(round(servings)))) if servings else 4,
            "ingredients": ings, "steps": steps, "source": _text(raw.get("source"), 300)}


def _json_part(text: str) -> str:
    """The JSON object in a reply that may have words or ``` fences around it."""
    a, b = text.find("{"), text.rfind("}")
    return text[a:b + 1] if a >= 0 and b > a else text


# --------------------------------------------------------------------------- schema.org Recipe
def to_jsonld(r: dict) -> dict:
    """A saved recipe as schema.org Recipe JSON-LD (what Mealie and most recipe apps import)."""
    out: dict[str, Any] = {
        "@context": "https://schema.org", "@type": "Recipe", "name": r.get("title", ""),
        "recipeYield": f"{r.get('servings', 4)} servings",
        "recipeIngredient": [line(i) for i in r.get("ingredients", [])],
        "recipeInstructions": [{"@type": "HowToStep", "position": n + 1, "text": s["text"]}
                               for n, s in enumerate(r.get("steps", []))],
    }
    if r.get("source"):
        out["description"] = r["source"]
    if r.get("url"):
        out["url"] = r["url"]
    if r.get("created"):
        out["dateCreated"] = r["created"]
    total = sum(s.get("timer_seconds") or 0 for s in r.get("steps", []))
    if total:
        out["cookTime"] = iso_duration(total)
    return out


def page_image(page: str, ld: dict | None, base: str) -> str | None:
    """The dish's picture: the schema.org Recipe's image, else the page's og:image / twitter:image (absolute URL)."""
    from urllib.parse import urljoin

    def pick(v: Any) -> str | None:
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            for x in v:
                got = pick(x)
                if got:
                    return got
        if isinstance(v, dict):
            return pick(v.get("url") or v.get("contentUrl"))
        return None
    url = pick(ld.get("image")) if ld else None
    if not url:
        m = re.search(r"<meta[^>]+(?:property|name)=[\"'](?:og:image(?::secure_url)?|twitter:image)[\"'][^>]*>", page, re.I)
        if m:
            c = re.search(r"content=[\"']([^\"']+)", m.group(0), re.I)
            url = html.unescape(c.group(1)) if c else None
    if not url or url.startswith("data:"):
        return None
    url = urljoin(base, url.strip())
    return url if url.startswith(("http://", "https://")) else None


def find_jsonld_recipe(page: str) -> dict | None:
    """The schema.org Recipe in a web page's <script type="application/ld+json"> blocks, if there is one."""
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            data = json.loads(html.unescape(m.group(1).strip()))
        except ValueError:
            continue
        found = _find_recipe(data)
        if found:
            return found
    return None


def _find_recipe(d: Any) -> dict | None:
    if isinstance(d, list):
        for x in d:
            r = _find_recipe(x)
            if r:
                return r
    elif isinstance(d, dict):
        t = d.get("@type")
        if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
            return d
        for k in ("@graph", "mainEntity", "itemListElement"):
            if k in d:
                r = _find_recipe(d[k])
                if r:
                    return r
    return None


def jsonld_text(r: dict) -> str:
    """The parts of a schema.org Recipe that matter, as plain text for the AI (much less than the whole page)."""
    def steps(x: Any) -> list[str]:
        if isinstance(x, str):
            return [p for p in (html.unescape(re.sub(r"<[^>]+>", " ", x))).split("\n") if p.strip()]
        if isinstance(x, list):
            return [s for y in x for s in steps(y)]
        if isinstance(x, dict):
            if "itemListElement" in x:
                return [f"{x.get('name', '')}:".strip(":")] + steps(x["itemListElement"])
            return steps(x.get("text") or x.get("name") or "")
        return []
    yld = r.get("recipeYield")
    if isinstance(yld, list):
        yld = yld[0] if yld else ""
    parts = [f"Title: {r.get('name', '')}", f"Yield: {yld or ''}"]
    for k in ("prepTime", "cookTime", "totalTime"):
        if r.get(k):
            parts.append(f"{k}: {r[k]}")
    parts.append("Ingredients:")
    parts += [f"- {html.unescape(str(i))}" for i in r.get("recipeIngredient") or []]
    parts.append("Steps:")
    parts += [f"{n + 1}. {s}" for n, s in enumerate(x for x in steps(r.get("recipeInstructions")) if x)]
    return "\n".join(parts)


def jsonld_recipe(r: dict) -> dict:
    """A schema.org Recipe read without the AI (units as the page wrote them)."""
    yld = r.get("recipeYield")
    if isinstance(yld, list):
        yld = yld[0] if yld else None
    m = re.search(r"\d+", str(yld or ""))
    text = jsonld_text(r)
    steps = text.split("Steps:\n", 1)[1].split("\n") if "Steps:\n" in text else []
    return clean({"title": html.unescape(str(r.get("name") or "")), "servings": int(m.group()) if m else 4,
                  "ingredients": [parse_line(html.unescape(str(i))) for i in r.get("recipeIngredient") or []],
                  "steps": [re.sub(r"^\d+\.\s*", "", s) for s in steps if s.strip()]})


def page_text(page: str, limit: int = 30_000) -> str:
    """A web page's readable words (no scripts, styles or tags)."""
    t = re.sub(r"<(script|style|noscript|svg|nav|footer|header)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>|</(p|li|h\d|div|tr)>", "\n", t, flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    t = "\n".join(" ".join(x.split()) for x in t.split("\n"))
    return re.sub(r"\n{2,}", "\n", t).strip()[:limit]


# --------------------------------------------------------------------------- voice helpers
WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
         "eleven": 11, "twelve": 12, "fifteen": 15, "sixteen": 16, "twenty": 20, "a": 1, "a couple": 2, "a dozen": 12}


def spoken_number(text: Any) -> int | None:
    t = str(text or "").strip().lower()
    if t in WORDS:
        return WORDS[t]
    m = re.search(r"\d+", t)
    return int(m.group()) if m else None


def norm(text: str) -> str:
    t = re.sub(r"[^a-z0-9 ]", " ", str(text).lower())
    t = re.sub(r"\b(the|a|an|my|recipe|recipes)\b", " ", t)
    return " ".join(t.split())


def best_match(query: str, titles: dict[str, str]) -> str | None:
    """The id whose title best matches what was said ("bobotie" -> "Cape Malay bobotie"), or None."""
    import difflib
    q = norm(query)
    if not q:
        return None
    best, score = None, 0.0
    for rid, title in titles.items():
        t = norm(title)
        if not t:
            continue
        s = difflib.SequenceMatcher(None, q, t).ratio()
        if q in t or t in q:
            s = max(s, 0.8 + 0.2 * min(len(q), len(t)) / max(len(q), len(t)))
        else:
            words = set(t.split())
            hits = sum(1 for w in q.split() if w in words or difflib.get_close_matches(w, words, 1, 0.8))
            s = max(s, 0.75 * hits / max(1, len(q.split())))
        if s > score:
            best, score = rid, s
    return best if score >= 0.6 else None


# --------------------------------------------------------------------------- speech
_SAY_FRAC = {"½": "a half", "⅓": "a third", "⅔": "two thirds", "¼": "a quarter", "¾": "three quarters", "⅛": "an eighth",
             "⅜": "three eighths", "⅝": "five eighths", "⅞": "seven eighths"}
_SAY_TIME = {"h": "hours", "min": "minutes", "sec": "seconds"}
_SAY_UNIT = {"tbsp": "tablespoons", "tsp": "teaspoons", "oz": "ounces", "fl oz": "fluid ounces", "lb": "pounds",
             "g": "grams", "kg": "kilograms", "ml": "milliliters", "l": "liters"}


def speakable(text: str) -> str:
    """Words a voice reads well: "1 ½ tbsp" -> "1 and a half tablespoons", "350°F" -> "350 degrees"."""
    t = re.sub(r"(\d+)\s*([½⅓⅔¼¾⅛⅜⅝⅞])", lambda m: f"{m.group(1)} and {_SAY_FRAC[m.group(2)]}", text)
    t = re.sub(r"[½⅓⅔¼¾⅛⅜⅝⅞]", lambda m: _SAY_FRAC[m.group(0)], t)
    t = re.sub(r"(\d)\s*°\s*([FC])\b", lambda m: f"{m.group(1)} degrees" + (" Celsius" if m.group(2) == "C" else ""), t)
    t = re.sub(r"\b(fl oz|tbsp|tsp|oz|lb|kg|ml|g|l)\b(?=[\s,.;:)]|$)", lambda m: _SAY_UNIT[m.group(1)], t)
    t = re.sub(r"(\d) (h|min|sec)\b", lambda m: f"{m.group(1)} " + ("hour" if m.group(1) == "1" and m.group(2) == "h" else _SAY_TIME[m.group(2)]), t)
    return t


# ---------------------------------------------------------------------- oven
_HEAT = re.compile(r"\b(pre-?heat|heat|set|turn)\b[^.;]*?\boven\b|\boven\b[^.;]*?\b(pre-?heat(ed)?|heated|to)\b", re.I)
_TEMP = re.compile(r"(\d{3})\s*(?:°|º|degrees?|deg\.?)?\s*(F|C|Fahrenheit|Celsius)?\b(\s*\(?\s*(?:fan|convection))?", re.I)


def oven(text: str) -> dict | None:
    """A step that heats the oven: {"f": 355, "convection": False}. Fahrenheit (the oven's unit), whatever the recipe
    used; a fan/convection figure next to an ordinary one is left aside (Bake at the ordinary one)."""
    t = text or ""
    if not _HEAT.search(t):
        return None
    found = []                                              # (°F, a fan figure)
    for m in _TEMP.finditer(t):
        n, unit = int(m.group(1)), (m.group(2) or "").upper()[:1]
        if not unit:
            if not re.search(r"°|º|deg", m.group(0), re.I):
                continue                                    # a plain number: not a temperature
            unit = "F" if n >= 250 else "C"
        f = n if unit == "F" else round((n * 9 / 5 + 32) / 5) * 5
        if 170 <= f <= 550:
            found.append((f, bool(m.group(3))))
    if not found:
        return None
    plain = [x for x in found if not x[1]]
    if plain:
        return {"f": plain[0][0], "convection": len(found) == 1 and bool(re.search(r"\bconvection\b", t, re.I))}
    return {"f": found[0][0], "convection": True}


# ---------------------------------------------------------------------- which ingredient
_SKIP = {"the", "a", "an", "of", "some", "much", "many", "more", "again", "do", "we", "i", "need", "for", "this", "that",
         "it", "in", "goes", "go", "is", "use", "and", "or", "to", "fresh", "large", "small", "medium", "cup", "cups"}


def _sing(w: str) -> str:
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("oes", "ches", "shes", "sses", "xes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _words(t: str) -> list[str]:
    return [_sing(w) for w in re.findall(r"[a-zA-Z]+", t or "")]


def _item(i: dict) -> str:
    """The ingredient's name alone: "all-purpose flour" from "all-purpose flour, plus extra for dusting"."""
    t = re.sub(r"\(.*?\)", "", i.get("item") or i.get("original") or "")
    return t.split(",")[0].strip()


def _noun(i: dict) -> str:
    w = _words(_item(i))
    return w[-1] if w else ""


def ingredient_for(asked: str, ingredients: list[dict]) -> list[int]:
    """The ingredients someone asked about ("how much flour", "the brown sugar"): the best matches, all of them when
    a word fits several (sugar: "brown sugar" and "icing sugar")."""
    want = [w for w in _words(asked) if w not in _SKIP]
    if not want:
        return []
    scores = []
    for n, i in enumerate(ingredients):
        have = set(_words(_item(i)))
        s = len(have & set(want)) + (1 if _noun(i) in want else 0)
        scores.append((s, n))
    best = max((s for s, _ in scores), default=0)
    return [n for s, n in scores if s == best and best > 0]


def mentioned(step: str, ingredients: list[dict]) -> list[int]:
    """Ingredients a step names without saying how much ("sift the flour and sugar"); not "sift 2 cups flour"."""
    toks = re.findall(r"[a-zA-Z]+|\d[\d/.,]*|[½¼¾⅓⅔⅛]", step or "")
    words = [_sing(t) for t in toks]
    out = []
    for n, i in enumerate(ingredients):
        k = _noun(i)
        if not k or k in _SKIP or k not in words:
            continue
        at = words.index(k)
        if any(re.match(r"\d|[½¼¾⅓⅔⅛]", t) for t in toks[max(0, at - 4):at]):
            continue                                    # the step says how much itself
        out.append(n)
    return out
