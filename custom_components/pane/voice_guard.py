"""Big voice actions ask first: "turn off all the lights" says what it would do and waits for a yes.

Any voice assistant (HA's own sentences or an AI one using HA's tools) turns things on and off through HA's intents
(HassTurnOn, HassTurnOff, HassToggle, HassLightSet, HassSetPosition). Here those intents are wrapped: once HA has
worked out what a request would touch, a big one (things in BIG_AREAS rooms or more, or BIG_COUNT things or more)
doesn't happen yet. The answer says what it would do ("That would turn off 23 lights in 9 rooms. Should I?") and,
for an AI assistant, how to go ahead (the same request again). It happens when, within a minute:
  - someone says yes ("yes", "do it", "go ahead"; listened for only while something is waiting), or
  - the same request comes again from the same place (an AI assistant asks, hears yes and calls again); not for
    "Ask first" things, where only a spoken yes counts (an AI could call twice without asking).
Small things (the kitchen lights, one lamp) happen at once as before, except things given HA's "Ask first" label
(Settings > Labels; e.g. vacation mode): those always ask, one at a time too.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er, intent

_LOGGER = logging.getLogger(__name__)
GUARDED = ("HassTurnOn", "HassTurnOff", "HassToggle", "HassLightSet", "HassSetPosition")
BIG_AREAS = 3
BIG_COUNT = 10
WAIT = 60
MARK = "_pane_guard"
ASK_LABEL = "ask_first"            # HA label "Ask first": always asks
YES = ["(yes|yeah|yep|sure|ok|okay) [please|do it|go ahead]", "(do it|go ahead|go for it)", "yes, (turn|switch) them [all] (on|off)"]
VERB = {"HassTurnOn": "turn on", "HassTurnOff": "turn off", "HassToggle": "switch", "HassLightSet": "change",
        "HassSetPosition": "move"}
DONE = {"HassTurnOn": "turned on", "HassTurnOff": "turned off", "HassToggle": "switched", "HassLightSet": "changed",
        "HassSetPosition": "moved"}
NOUN = {"input_boolean": ("thing", "things"), "light": ("light", "lights"), "switch": ("switch", "switches"), "fan": ("fan", "fans"),
        "cover": ("blind", "blinds"), "media_player": ("speaker", "speakers")}


def _area_of(hass: HomeAssistant, entity_id: str) -> str | None:
    e = er.async_get(hass).async_get(entity_id)
    if e is None:
        return None
    if e.area_id:
        return e.area_id
    if e.device_id and (d := dr.async_get(hass).async_get(e.device_id)) is not None:
        return d.area_id
    return None


def asks_first(hass: HomeAssistant, entity_id: str) -> bool:
    e = er.async_get(hass).async_get(entity_id)
    return e is not None and ASK_LABEL in (e.labels or ())


def describe(hass: HomeAssistant, intent_type: str, states: list[Any]) -> str:
    domains = {s.domain for s in states}
    n = len(states)
    if n <= 2:                                           # one or two things: say which
        names = " and ".join(s.name for s in states)
        return f"That would {VERB.get(intent_type, 'change')} {names}. Should I?"
    one, many = NOUN.get(next(iter(domains)), ("thing", "things")) if len(domains) == 1 else ("thing", "things")
    areas = {a for a in (_area_of(hass, s.entity_id) for s in states) if a}
    where = f" in {len(areas)} rooms" if len(areas) > 1 else ""
    return f"That would {VERB.get(intent_type, 'change')} {n} {one if n == 1 else many}{where}. Should I?"


class Guard:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.pending: dict[str, dict[str, Any]] = {}      # where it was asked (device, else "any") -> what waits
        self.wrapped: dict[str, Any] = {}                  # intent type -> the handler wrapped
        self.unsub_yes: Any = None

    # ------------------------------------------------------------ wrapping HA's intents
    def wrap(self) -> None:
        handlers = self.hass.data.get(intent.DATA_KEY) or {}
        for name in GUARDED:
            h = handlers.get(name)
            if h is None or not hasattr(h, "async_handle_states"):
                continue
            cur = h.__dict__.get("async_handle_states")
            if cur is not None and getattr(cur, MARK, None) is self:
                continue
            orig = getattr(cur, "__wrapped__", None) or getattr(h, "async_handle_states")
            guard = self

            async def handle_states(intent_obj: Any, match_result: Any, match_constraints: Any,
                                    match_preferences: Any = None, _orig: Any = orig, _name: str = name) -> Any:
                return await guard.check(_name, _orig, intent_obj, match_result, match_constraints, match_preferences)
            handle_states.__wrapped__ = orig            # type: ignore[attr-defined]
            setattr(handle_states, MARK, self)
            h.async_handle_states = handle_states
            self.wrapped[name] = h

    def unwrap(self) -> None:
        for h in self.wrapped.values():
            if "async_handle_states" in h.__dict__:
                del h.__dict__["async_handle_states"]
        self.wrapped.clear()
        self._yes_off()

    # ------------------------------------------------------------ the check
    def big(self, states: list[Any]) -> bool:
        if any(asks_first(self.hass, s.entity_id) for s in states):
            return True
        if len(states) >= BIG_COUNT:
            return True
        areas = {a for a in (_area_of(self.hass, s.entity_id) for s in states) if a}
        return len(areas) >= BIG_AREAS

    async def check(self, name: str, orig: Any, intent_obj: Any, match_result: Any, match_constraints: Any,
                    match_preferences: Any) -> Any:
        states = list(getattr(match_result, "states", None) or [])
        if not self.big(states):
            return await orig(intent_obj, match_result, match_constraints, match_preferences)
        where = getattr(intent_obj, "device_id", None) or "any"
        ids = sorted(s.entity_id for s in states)
        now = time.time()
        p = self.pending.get(where)
        spoken = any(asks_first(self.hass, i) for i in ids)     # "Ask first" things: only a spoken yes, never a call again
        if p and p["intent"] == name and p["ids"] == ids and now < p["until"] and not spoken:
            self.pending.pop(where, None)                  # asked again: that's the yes
            self._yes_maybe_off()
            _LOGGER.info("pane voice guard: %s on %d things, confirmed", name, len(ids))
            return await orig(intent_obj, match_result, match_constraints, match_preferences)
        speech = describe(self.hass, name, states)
        self.pending[where] = {"intent": name, "ids": ids, "until": now + WAIT,
                               "done": "Done. " + speech.removeprefix("That would ").removesuffix(" Should I?")
                               .replace(VERB.get(name, "change"), "I " + DONE.get(name, "changed"), 1),
                               "run": lambda: orig(intent_obj, match_result, match_constraints, match_preferences)}
        self._yes_on()
        _LOGGER.info("pane voice guard: %s on %d things waits for a yes", name, len(ids))
        resp = intent_obj.create_response()
        resp.response_type = intent.IntentResponseType.QUERY_ANSWER
        resp.async_set_speech(speech)
        # what an AI assistant reads in the tool's result (speech_slots go into it)
        resp.async_set_speech_slots({"needs_confirmation": True,
                                     "how_to_confirm": "Nothing was changed. Ask the user exactly this question. Their "
                                                       "spoken yes does it by itself; do not call this tool again."
                                     if spoken else
                                     "Nothing was changed. Ask the user. If they say yes, call this "
                                     "same tool again with the same arguments within a minute; if not, do nothing."})
        return resp

    async def yes(self, device_id: str | None) -> str:
        now = time.time()
        where = device_id if device_id in self.pending else ("any" if "any" in self.pending else device_id)
        p = self.pending.pop(where, None) if where else None
        self._yes_maybe_off()
        if not p or now >= p["until"]:
            return "There's nothing waiting for a yes."
        try:
            resp = await p["run"]()
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("pane voice guard: the confirmed action failed: %s", e)
            return "Sorry, that didn't work."
        return (resp.speech.get("plain") or {}).get("speech") or p["done"]

    # ------------------------------------------------------------ "yes", only while something waits
    def _yes_on(self) -> None:
        if self.unsub_yes is not None:
            return
        try:
            from homeassistant.components.conversation.agent_manager import get_agent_manager
            manager = get_agent_manager(self.hass)
        except Exception:  # noqa: BLE001
            return

        async def run(*args: Any) -> str:
            dev = None
            if args and not isinstance(args[0], str):
                dev = getattr(args[0], "device_id", None)
            elif len(args) > 2:
                dev = args[2]
            return await self.yes(dev)
        un = manager.register_trigger(YES, run)
        self.unsub_yes = un if callable(un) else None
        self.hass.loop.call_later(WAIT + 1, self._yes_maybe_off)

    def _yes_maybe_off(self) -> None:
        now = time.time()
        for k in [k for k, p in self.pending.items() if now >= p["until"]]:
            self.pending.pop(k, None)
        if not self.pending:
            self._yes_off()

    def _yes_off(self) -> None:
        if self.unsub_yes is not None:
            try:
                self.unsub_yes()
            except Exception:  # noqa: BLE001
                pass
            self.unsub_yes = None


def setup(hass: HomeAssistant) -> Guard:
    old = hass.data.get("pane_guard")
    if old is not None:
        old.unwrap()
    g = Guard(hass)
    hass.data["pane_guard"] = g
    from homeassistant.helpers.start import async_at_started
    @callback
    def started(_h: HomeAssistant) -> None:            # HA's intents are all there once it has started
        g.wrap()
    async_at_started(hass, started)
    g.wrap()
    return g
