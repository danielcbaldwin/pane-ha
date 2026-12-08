"""A voice device for a screen, if you want one: a Home Assistant Voice (or any Assist satellite) hears and speaks for it.

Optional, per screen. Without a link a screen hears with its own microphone, as always. With one:
  - the voice device hears the wake word and the question and speaks the answer (its microphones are far better);
  - the screen shows the conversation as it goes, the same card as its own voice (listening, the words heard, the
    answer), and wakes for it;
  - what's asked counts as asked at the screen: "next step" moves its recipe, "show me ..." answers on it, and the
    device's timers show on it (and can be changed there; the device rings for them itself);
  - the screen's own wake word is turned off while linked (so the two never both answer) and back on when unlinked.
    Hands-free cooking still uses the screen's microphone: a voice device listens only after its wake word.

Set with the pane.voice_link service {screen, satellite (assist_satellite entity; empty to unlink)} or the screen's
"Voice device" setting. Kept in .storage/pane.voice_links.

How it sees the conversation: each linked satellite entity's pipeline events also come here (its event callback is
wrapped for the screen; checked every 30 s, so a device that reconnects is picked up again). If this HA has no such
callback, the screen still follows the device's state (listening / thinking / speaking), without the words.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

import voluptuous as vol

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
SAT = "assist_satellite"
MARK = "_pane_link"           # on a wrapped callback: which VoiceLinks wrapped it


def _words(text: str) -> int:
    return len(text.split())


class VoiceLinks:
    def __init__(self, hass: HomeAssistant, hub: Any) -> None:
        self.hass = hass
        self.hub = hub
        self.links: dict[str, str] = {}          # screen id -> assist_satellite entity id
        self.prev_wake: dict[str, str] = {}      # screen id -> its own wake word before the link
        self.store: Store = Store(hass, 1, "pane.voice_links")
        self.unsub: list[Any] = []
        self.runs: dict[str, dict[str, Any]] = {}   # screen id -> {n, heard, answer, tts, sent_at, clear}
        self.watch: Any = lambda: None               # follow the linked devices' states (set by setup)

    # ------------------------------------------------------------ links
    async def load(self) -> None:
        data = await self.store.async_load() or {}
        self.links = dict(data.get("links", {}))
        self.prev_wake = dict(data.get("prev_wake", {}))

    @callback
    def save(self) -> None:
        self.store.async_delay_save(lambda: {"links": self.links, "prev_wake": self.prev_wake}, 1)

    def satellites(self) -> dict[str, str]:
        """entity id -> the name people know it by, for every Assist satellite HA has."""
        out = {}
        for st in self.hass.states.async_all(SAT):
            out[st.entity_id] = st.attributes.get("friendly_name") or st.entity_id
        return out

    def device_of(self, entity_id: str) -> str | None:
        ent = er.async_get(self.hass).async_get(entity_id)
        return ent.device_id if ent else None

    def screen_for_device(self, device_id: str | None) -> str | None:
        """The screen a voice device is linked to (by its HA device)."""
        if not device_id:
            return None
        for sid, eid in self.links.items():
            if self.device_of(eid) == device_id and sid in self.hub.screens:
                return sid
        return None

    @callback
    def link(self, sid: str, entity_id: str | None) -> None:
        s = self.hub.screens.get(sid)
        if s is None:
            raise ValueError("unknown screen")
        old = self.links.get(sid)
        if old:
            self._unwrap(old)
        if entity_id:
            self.links[sid] = entity_id
            if sid not in self.prev_wake:
                self.prev_wake[sid] = s.wake_word
            if s.wake_word:
                self.hub.set_kiosk(s, "wake_word", "")    # the device listens for the wake word now
        else:
            self.links.pop(sid, None)
            prev = self.prev_wake.pop(sid, None)
            if prev and not s.wake_word:
                self.hub.set_kiosk(s, "wake_word", prev)
        self.save()
        self.attach()
        self.watch()

    # ------------------------------------------------------------ following the device
    def _entity(self, entity_id: str) -> Any:
        comp = self.hass.data.get(SAT)
        try:
            return comp.get_entity(entity_id) if comp is not None else None
        except Exception:  # noqa: BLE001
            return None

    @callback
    def attach(self, *_: Any) -> None:
        """Wrap each linked device's pipeline events and timers (again, if it reconnected since)."""
        for sid, eid in self.links.items():
            ent = self._entity(eid)
            cb = getattr(ent, "_internal_on_pipeline_event", None) if ent is not None else None
            if cb is not None and getattr(cb, MARK, None) is not self:
                orig = ent.__dict__.get("_internal_on_pipeline_event")
                orig = getattr(orig, "__wrapped__", None) or cb       # never wrap an old wrapper

                @callback
                def wrapped(event: Any, _orig: Any = orig, _eid: str = eid) -> None:
                    _orig(event)
                    try:
                        self.on_event(_eid, event)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("pane voice link: an event")
                wrapped.__wrapped__ = orig
                setattr(wrapped, MARK, self)
                ent._internal_on_pipeline_event = wrapped
            self._wrap_timers(sid, eid)

    def _unwrap(self, eid: str) -> None:
        ent = self._entity(eid)
        if ent is not None and "_internal_on_pipeline_event" in ent.__dict__:
            del ent.__dict__["_internal_on_pipeline_event"]
        from .timers import _manager
        mgr = _manager(self.hass)
        dev = self.device_of(eid)
        h = mgr.handlers.get(dev) if mgr is not None and dev else None
        if h is not None and getattr(h, "__wrapped__", None) is not None:
            mgr.handlers[dev] = h.__wrapped__

    def _wrap_timers(self, sid: str, eid: str) -> None:
        from .timers import _manager
        mgr = _manager(self.hass)
        dev = self.device_of(eid)
        handlers = getattr(mgr, "handlers", None)
        if dev is None or not isinstance(handlers, dict):
            return
        h = handlers.get(dev)
        if h is None or getattr(h, MARK, None) is self:
            return
        orig = getattr(h, "__wrapped__", None) or h

        @callback
        def timer_handler(event_type: Any, timer: Any, _orig: Any = orig) -> None:
            _orig(event_type, timer)
            st = self.hass.data.get("pane_timers")
            sid_now = next((s for s, e in self.links.items() if e == eid), None)
            if st is not None and sid_now:
                st.on_timer(sid_now, event_type, timer, ring=False)
        timer_handler.__wrapped__ = orig
        setattr(timer_handler, MARK, self)
        handlers[dev] = timer_handler

    @callback
    def stop(self) -> None:
        """Before new code takes over: put every device's own callbacks back."""
        for un in self.unsub:
            try:
                un()
            except Exception:  # noqa: BLE001
                pass
        self.unsub.clear()
        for eid in self.links.values():
            try:
                self._unwrap(eid)
            except Exception:  # noqa: BLE001
                pass
        for r in self.runs.values():
            if r.get("clear"):
                r["clear"]()

    # ------------------------------------------------------------ the screen's card
    def _set(self, sid: str, **ui: Any) -> None:
        self.hub.command({"cmd": "run", "action": {"set": ui}}, sid)

    def _run(self, sid: str) -> dict[str, Any]:
        return self.runs.setdefault(sid, {"n": 0, "heard": "", "answer": "", "tts": False, "sent_at": 0.0, "clear": None,
                                          "words": "", "shown": False})

    def _cancel_clear(self, r: dict[str, Any]) -> None:
        if r.get("clear"):
            r["clear"]()
            r["clear"] = None

    def _clear_later(self, sid: str, delay: float) -> None:
        r = self._run(sid)
        self._cancel_clear(r)
        n = r["n"]

        @callback
        def go(_now: Any) -> None:
            r["clear"] = None
            if r["n"] == n and r["shown"]:
                r["shown"] = False
                r["answer"] = ""
                self._set(sid, voice="", voiceHeard="", voiceAnswer="")
        r["clear"] = async_call_later(self.hass, delay, go)

    @callback
    def on_event(self, eid: str, event: Any) -> None:
        sid = next((s for s, e in self.links.items() if e == eid), None)
        if sid is None or sid not in self.hub.screens:
            return
        kind = str(getattr(event, "type", ""))
        d = getattr(event, "data", None) or {}
        r = self._run(sid)
        if kind == "stt-start":
            r["n"] += 1
            self._cancel_clear(r)
            r.update(heard="", tts=False, words="")
            self.hub.command({"cmd": "screen", "on": True}, sid)
            r["shown"] = True
            self._set(sid, voice="listening", voiceHeard="", **({} if r["answer"] else {"voiceAnswer": ""}))
        elif kind == "stt-end":
            r["heard"] = ((d.get("stt_output") or {}).get("text") or "").strip()
            r["answer"] = ""
            if r["heard"]:
                self._set(sid, voice="thinking", voiceHeard=r["heard"], voiceAnswer="")
        elif kind == "intent-progress":
            delta = (d.get("chat_log_delta") or {}).get("content")
            if delta:
                r["words"] += delta
                now = time.monotonic()
                if now - r["sent_at"] > 0.4:                    # a few updates a second is plenty
                    r["sent_at"] = now
                    self._set(sid, voiceAnswer=r["words"])
        elif kind == "intent-end":
            out = d.get("intent_output") or {}
            speech = ((((out.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech") or "").strip()
            r["answer"] = speech or r["words"]
            self._set(sid, voice="speaking", voiceAnswer=r["answer"])
        elif kind == "tts-start":
            r["tts"] = True
        elif kind == "error":
            code = str(d.get("code") or "")
            if "no-text" in code or "timeout" in code or not r["heard"]:   # nobody spoke (a follow-up unanswered): quietly away
                self._clear_later(sid, 0.5)
            else:
                r["answer"] = "Sorry, that didn't work."
                self._set(sid, voice="error", voiceAnswer=r["answer"])
                self._clear_later(sid, 6)
        elif kind == "run-end":
            if not r["tts"] and not r.get("clear"):          # nothing to say aloud: read time, then away
                self._clear_later(sid, min(15, 4 + 0.25 * _words(r["answer"])))
        # with a voice, the card goes once the device has finished speaking (its state, below)

    @callback
    def on_state(self, ev: Event) -> None:
        eid = ev.data.get("entity_id")
        new = ev.data.get("new_state")
        sid = next((s for s, e in self.links.items() if e == eid), None)
        if sid is None or new is None:
            return
        r = self._run(sid)
        if new.state == "idle" and r["shown"]:
            self._clear_later(sid, min(15, 4 + 0.25 * _words(r["answer"])))
        elif new.state in ("listening", "processing", "responding"):
            self._cancel_clear(r)
            ent = self._entity(eid)
            wrapped = getattr(getattr(ent, "_internal_on_pipeline_event", None), MARK, None) is self
            if not wrapped:                                  # no events from this HA: follow the state alone
                r["shown"] = True
                if new.state == "listening":
                    self.hub.command({"cmd": "screen", "on": True}, sid)
                self._set(sid, voice={"listening": "listening", "processing": "thinking", "responding": "speaking"}[new.state])
        if (old := ev.data.get("old_state")) is None or old.state == "unavailable":
            self.attach()                                    # it came (back): follow it again


def _links(hass: HomeAssistant) -> VoiceLinks:
    return hass.data["pane_voice"]


async def setup(hass: HomeAssistant, hub: Any) -> VoiceLinks:
    old = hass.data.get("pane_voice")
    if old is not None:
        old.stop()
    v = VoiceLinks(hass, hub)
    if old is not None:                      # a code reload: the links carry over (the store may not be written yet)
        v.links, v.prev_wake = dict(old.links), dict(old.prev_wake)
    else:
        await v.load()
    hass.data["pane_voice"] = v

    @callback
    def states(ev: Event) -> None:
        v.on_state(ev)

    v.unsub.append(async_track_time_interval(hass, v.attach, timedelta(seconds=30)))
    watching: dict[str, Any] = {}

    @callback
    def watch(*_: Any) -> None:
        for eid in set(v.links.values()) - set(watching):
            watching[eid] = async_track_state_change_event(hass, [eid], states)
        for eid in set(watching) - set(v.links.values()):
            watching.pop(eid)()
    v.watch = watch
    v.unsub.append(lambda: [un() for un in watching.values()])
    watch()
    v.attach()

    async def link_service(call: Any) -> None:
        rs = hass.data.get("pane_recipes")
        sid = rs.screen(call.data["screen"]) if rs is not None else None
        if not sid:
            raise vol.Invalid("No screen by that name")
        sat = (call.data.get("satellite") or "").strip()
        if sat and not sat.startswith(SAT + "."):
            raise vol.Invalid("That isn't a voice device (an assist_satellite entity)")
        v.link(sid, sat or None)

    hass.services.async_register(DOMAIN, "voice_link", link_service, vol.Schema({
        vol.Required("screen"): str, vol.Optional("satellite"): vol.Any(str, None)}))
    return v
