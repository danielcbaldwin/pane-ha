"""Voice for recipes: intents that act on the screen whose device asked, and sentence triggers for them so HA's own
agent answers at once, locally, without an LLM.

Each intent is also an ordinary HA intent (intent.async_handle), so anything that speaks intents can use it."""

from __future__ import annotations

import logging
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
}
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


HANDLERS = {"PaneRecipeNext": _next, "PaneRecipePrevious": _previous, "PaneRecipeRepeat": _repeat,
            "PaneRecipeIngredients": _ingredients, "PaneRecipeScale": _scale, "PaneRecipeServings": _servings,
            "PaneRecipeOpen": _open, "PaneRecipeTimer": _timer}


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
            manager.register_trigger(sentences, _trigger(hass, name))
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
