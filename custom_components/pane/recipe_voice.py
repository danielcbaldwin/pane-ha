"""Voice for recipes: intents that act on the screen whose device asked, and sentence triggers for them so HA's own
agent answers at once, locally, without an LLM.

Each intent is also an ordinary HA intent (intent.async_handle), so anything that speaks intents can use it."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import intent
from homeassistant.helpers.start import async_at_started

from . import recipe_math as rm
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# intent -> English sentences (hassil templates; {name} and {servings} are wildcards)
SENTENCES: dict[str, list[str]] = {
    "PaneRecipeNext": ["[go to [the]] next step", "what's next", "what is next", "[ok|okay] next step please", "step done"],
    "PaneRecipePrevious": ["(previous|last) step", "go back [a step|one step]", "back [one] step", "[go to [the]] step before"],
    "PaneRecipeRepeat": ["(repeat|read) [me] [the] step [again]", "what's the step", "what (was|is) the step [again]",
                         "say [the] step again"],
    "PaneRecipeIngredients": ["read [me] the ingredients", "what are the ingredients", "what (do|did) (i|we) need",
                              "list the ingredients"],
    "PaneRecipeScale": ["(double|twice) the recipe", "double it", "make (a|the) double (batch|recipe)",
                        "(halve|half) the recipe", "halve it", "make (a|the) half (batch|recipe)"],
    "PaneRecipeServings": ["make it [for] {servings} (servings|portions|people)", "make {servings} (servings|portions)",
                           "(scale|change) [it|the recipe] to {servings} [servings|portions|people]",
                           "make it for {servings}"],
    "PaneRecipeOpen": ["open [the] {name} recipe", "open [the] recipe for {name}", "(show|find) [me] [the] {name} recipe",
                       "(make|cook) [the] {name} again", "let's (make|cook) [the] {name} again",
                       "let's (make|cook) [the] {name} recipe"],
    "PaneRecipeTimer": ["start the [step|recipe] timer", "start [the] timer for (this|the) step", "start that timer"],
    "PaneRecipeHowMuch": ["how (much|many) {ingredient}", "how (much|many) {ingredient} (do|did|should) (i|we) (need|use|add|put in)",
                          "how (much|many) {ingredient} [again]", "how (much|many) {ingredient} (goes|go) in",
                          "how (much|many) {ingredient} is it", "(do|did) (i|we) need {ingredient}",
                          "what amount of {ingredient}", "remind me how (much|many) {ingredient}"],
    "PaneRecipeListen": ["[start|turn on|use|go] (hands free|hands-free|handsfree) [mode|cooking]",
                         "(listen|keep listening) (while|as) (i|we) cook", "(start|keep) listening [to me] [for the recipe]",
                         "cook (hands free|hands-free|handsfree)"],
    "PaneRecipeQuiet": ["(stop|done|finish|quit) listening", "you can stop listening", "(that's|that is) all [thanks|thank you]",
                        "stop cooking mode", "(we're|we are) done (cooking|listening)"],
}
# hands-free cooking: what a screen hears without the wake word only counts when it's one of these (never HA's own
# commands, so "turn off the lights" said across the kitchen does nothing)
HANDS_FREE = ["PaneRecipeNext", "PaneRecipePrevious", "PaneRecipeRepeat", "PaneRecipeIngredients", "PaneRecipeScale",
              "PaneRecipeServings", "PaneRecipeTimer", "PaneRecipeHowMuch", "PaneRecipeQuiet"]
NO_RECIPE = "There's no recipe open."


class _Handler(intent.IntentHandler):
    def __init__(self, rs: Any, intent_type: str, fn: Callable[[Any, str, dict, intent.Intent], str]) -> None:
        self.rs = rs
        self.intent_type = intent_type
        self.fn = fn
        self.description = f"Pane recipes: {intent_type[len('PaneRecipe'):].lower()}"

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        sid = self.rs.screen_for_device(intent_obj.device_id)
        slots = {k: (v.get("value") if isinstance(v, dict) else v) for k, v in (intent_obj.slots or {}).items()}
        say = self.fn(self.rs, sid, slots, intent_obj) if sid else "I don't know which screen to use."
        resp = intent_obj.create_response()
        resp.async_set_speech(say)
        return resp


def _next(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    if v["step"] >= v["count"] - 1:
        return "That was the last step. Enjoy!"
    rs.do(sid, "step", 1)
    return rs.say_step(sid)


def _previous(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    if v["step"] == 0:
        return "This is the first step. " + rs.say_step(sid)
    rs.do(sid, "step", -1)
    return rs.say_step(sid)


def _repeat(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    return rs.say_step(sid) if rs.view(sid) else NO_RECIPE


def _ingredients(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    lines = [i["text"] for i in v["ingredients"]]
    if not lines:
        return "This recipe doesn't list any ingredients."
    head = f"For {v['servings']} servings you need: " if v["scaled"] else "You need: "
    return rm.speakable(head + "; ".join(lines) + ".")


def _scale(rs: Any, sid: str, _s: dict, i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    half = any(w in (i.text_input or "").lower() for w in ("half", "halve"))
    rs.do(sid, "scale", 0.5 if half else 2)
    return f"Okay, {'halved' if half else 'doubled'}: now {rs.view(sid)['servings']} servings."


def _servings(rs: Any, sid: str, s: dict, _i: Any) -> str:
    if not rs.view(sid):
        return NO_RECIPE
    n = rm.spoken_number(s.get("servings"))
    if not n or n < 1 or n > 99:
        return "How many servings? Say a number, like “make it 6 servings”."
    rs.do(sid, "servings", n)
    return f"Okay, {n} serving{'s' if n != 1 else ''}."


def _open(rs: Any, sid: str, s: dict, _i: Any) -> str:
    name = str(s.get("name") or "").strip()
    said = rs.do(sid, "open", name) if name else None
    if said is None:
        return f"I don't have a recipe called {name}." if name else "Which recipe?"
    return said


def _timer(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    secs = v["steps"][v["step"]]["timer"] if v["count"] else 0
    if not secs:
        return "This step doesn't have a time."
    st = rs.hass.data.get("pane_timers")
    dev = st.attach(sid) if st is not None else None
    from .timers import _manager
    mgr = _manager(rs.hass)
    if dev is None or mgr is None:
        return "Timers aren't ready on this screen."
    mgr.start_timer(dev, secs // 3600, secs % 3600 // 60, secs % 60, rs.hass.config.language, name=v["timerName"] or None)
    return f"Timer started: {rm.duration_text(secs)}."


def _how_much(rs: Any, sid: str, s: dict, _i: Any) -> str:
    v = rs.view(sid)
    if not v:
        return NO_RECIPE
    asked = str(s.get("ingredient") or "").strip()
    raw = rs.open[sid]["recipe"].get("ingredients", [])
    found = rm.ingredient_for(asked, raw)
    if not found:
        return f"This recipe doesn't use {asked}." if asked else "Which ingredient?"
    rs.highlight(sid, found)
    return rm.speakable("; ".join(v["ingredients"][n]["text"] for n in found) + ".")


def _listen(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    """Hands-free by voice: the screen's Hands-free button, pressed (cooking commands without the wake word while the recipe's open)."""
    if not rs.view(sid):
        return NO_RECIPE
    rs.push(sid, show=True)                          # cooking mode in front: hands-free only listens while it's up
    rs.hub.command({"cmd": "run", "action": {"voice": "cook"}}, sid)
    return "Hands-free is on. Say next step, repeat, or how much of something. Say stop listening when you're done."


def _quiet(rs: Any, sid: str, _s: dict, _i: Any) -> str:
    rs.hub.command({"cmd": "recipe", "listen": False}, sid)
    return "Okay, I'll stop listening. Say the wake word if you need me."


HANDLERS = {"PaneRecipeNext": _next, "PaneRecipePrevious": _previous, "PaneRecipeRepeat": _repeat,
            "PaneRecipeIngredients": _ingredients, "PaneRecipeScale": _scale, "PaneRecipeServings": _servings,
            "PaneRecipeOpen": _open, "PaneRecipeTimer": _timer, "PaneRecipeHowMuch": _how_much, "PaneRecipeListen": _listen,
            "PaneRecipeQuiet": _quiet}

_MATCHER: Any = None


def _matcher() -> Any:
    """The hands-free sentences, for hassil (HA's own sentence matcher) alone: no conversation agent involved."""
    global _MATCHER
    if _MATCHER is None:
        from hassil import Intents
        _MATCHER = Intents.from_dict({
            "language": "en",
            "intents": {n: {"data": [{"sentences": SENTENCES[n]}]} for n in HANDS_FREE},
            "lists": {k: {"wildcard": True} for k in ("name", "servings", "ingredient")}})
    return _MATCHER


async def hear(hass: HomeAssistant, rs: Any, sid: str, text: str) -> dict:
    """Something said near a cooking screen without the wake word: acted on only when it's a cooking command."""
    from hassil import recognize
    t = re.sub(r"[^\w\s'’]", " ", (text or "").lower()).replace("’", "'")
    t = re.sub(r"^(?:(?:ok|okay|alright|all right|um|uh|so|and|now|hey|please)\s+)+", "", " ".join(t.split()))
    t = re.sub(r"\s+(?:please|thanks|thank you)$", "", t)
    if not t or not rs.view(sid):
        return {"matched": False}
    r = recognize(t, _matcher())
    if r is None:
        return {"matched": False}
    slots = {k: {"value": (e.value.strip() if isinstance(e.value, str) else e.value), "text": e.text}
             for k, e in (r.entities or {}).items()}
    dev = rs.device_for_screen(sid)
    try:
        resp = await intent.async_handle(hass, DOMAIN, r.intent.name, slots, text_input=t, language="en", device_id=dev)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("pane recipes: hands-free %s failed", r.intent.name)
        return {"matched": False}
    return {"matched": True, "intent": r.intent.name, "speech": (resp.speech.get("plain") or {}).get("speech") or ""}


@callback
def setup(hass: HomeAssistant, rs: Any) -> None:
    for name, fn in HANDLERS.items():
        intent.async_register(hass, _Handler(rs, name, fn))

    @callback
    def triggers(_h: HomeAssistant) -> None:
        if hass.config.language.split("-")[0] != "en":
            _LOGGER.info("pane recipes: voice sentences are English only (HA is %s)", hass.config.language)
        try:
            from homeassistant.components.conversation.agent_manager import get_agent_manager
            manager = get_agent_manager(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("pane recipes: no conversation agent to add recipe sentences to")
            return
        for name, sentences in SENTENCES.items():
            un = manager.register_trigger(sentences, _trigger(hass, name))
            if callable(un):
                hass.data.setdefault("pane_unsub", []).append(un)
    async_at_started(hass, triggers)


def _trigger(hass: HomeAssistant, intent_type: str) -> Callable[..., Any]:
    async def run(*args: Any) -> str | None:
        # (user_input, result) in current HA; (sentence, result, device_id) in older ones
        if args and isinstance(args[0], str):
            text, result, device_id = args[0], args[1], (args[2] if len(args) > 2 else None)
            context, language = None, None
        else:
            ui, result = args[0], args[1]
            text, device_id = ui.text, ui.device_id
            context, language = ui.context, ui.language
        slots = {k: {"value": (e.value.strip() if isinstance(e.value, str) else e.value), "text": e.text}
                 for k, e in (getattr(result, "entities", None) or {}).items()}
        try:
            resp = await intent.async_handle(hass, DOMAIN, intent_type, slots, text_input=text, context=context,
                                             language=language or hass.config.language, device_id=device_id)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("pane recipes: %s failed", intent_type)
            return "Sorry, that didn't work."
        return (resp.speech.get("plain") or {}).get("speech") or ""
    return run
