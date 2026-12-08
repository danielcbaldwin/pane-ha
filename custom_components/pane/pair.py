"""Signing a tablet in with a phone (like signing a TV app in).

1. The tablet, not signed in yet, asks for a pairing: POST /api/pane/pair {"name", "screen_id", "device"}. It gets a
   short code to show, a secret only it knows, and the link for the QR code.
2. Someone scans the QR code with their phone: HA's own page /pane-pair?code=… (admins only; HA does the login) shows
   which tablet is asking and lets them pick the person it signs in as, or make a new one, and approve.
3. The tablet, asking GET /api/pane/pair/<secret> every couple of seconds, gets a long-lived token for that person.
   It's listed on the person's profile as "Pane: <tablet>", so it can be revoked there; pairing the same tablet again
   replaces it.

Pairings live 10 minutes, in memory only. Nothing here works without an admin approving it on a signed-in phone, and a
tablet never signs in as an admin.
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import voluptuous as vol
from aiohttp import web

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.components import panel_custom, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import NoURLAvailableError, get_url

LIFE = 600             # seconds a pairing waits for its approval
MAX_PENDING = 20       # pairings waiting at once (anyone on the network can ask for one)
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I: read off a screen
PANEL = "pane-pair"


@dataclass
class Pairing:
    code: str
    secret: str
    name: str
    screen_id: str
    device: str
    ip: str
    created: float = field(default_factory=time.monotonic)
    token: str | None = None
    user: str | None = None
    denied: bool = False

    @property
    def left(self) -> int:
        return max(0, int(LIFE - (time.monotonic() - self.created)))


class Pairings:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.by_code: dict[str, Pairing] = {}

    def prune(self) -> None:
        for c in [c for c, p in self.by_code.items() if p.left == 0]:
            del self.by_code[c]

    def start(self, name: str, screen_id: str, device: str, ip: str) -> Pairing:
        self.prune()
        for c in [c for c, p in self.by_code.items() if p.ip == ip and p.screen_id == screen_id]:
            del self.by_code[c]           # the same tablet asking again: its old code goes
        if len(self.by_code) >= MAX_PENDING:
            raise OverflowError("too many tablets are waiting to be signed in; try again in a few minutes")
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
        p = Pairing(code, secrets.token_urlsafe(32), name[:60] or "Tablet", screen_id[:80], device[:60], ip)
        self.by_code[code] = p
        return p

    def find(self, code: str) -> Pairing | None:
        self.prune()
        return self.by_code.get(code.strip().upper().replace("-", "").replace(" ", ""))

    def by_secret(self, secret: str) -> Pairing | None:
        self.prune()
        for p in self.by_code.values():
            if hmac.compare_digest(p.secret, secret):
                return p
        return None

    async def approve(self, p: Pairing, user_id: str | None, new_name: str | None) -> str:
        auth = self.hass.auth
        if new_name:
            user = await auth.async_create_user(new_name.strip()[:60], group_ids=[GROUP_ID_USER], local_only=True)
        else:
            user = await auth.async_get_user(user_id or "")
            if user is None or user.system_generated or not user.is_active:
                raise ValueError("that person can't be used")
            if user.is_admin:       # a wall tablet with a 10-year admin token could change anything
                raise ValueError("A tablet can't sign in as an admin. Pick someone else or make a new person.")
        client = f"Pane: {p.name}"
        for rt in list(user.refresh_tokens.values()):      # pairing the same tablet again replaces its old sign-in
            if rt.token_type == TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN and rt.client_name == client:
                auth.async_remove_refresh_token(rt)
        rt = await auth.async_create_refresh_token(user, client_name=client, token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
                                                   access_token_expiration=timedelta(days=3650))
        p.token = auth.async_create_access_token(rt)
        p.user = user.name
        return user.name or ""


def setup(hass: HomeAssistant) -> Pairings:
    pairings = Pairings(hass)
    hass.http.register_view(PairStartView(pairings))
    hass.http.register_view(PairPollView(pairings))
    for cmd in (ws_pair_info, ws_pair_approve, ws_pair_deny):
        websocket_api.async_register_command(hass, cmd)
    hass.data["pane_pairings"] = pairings
    return pairings


async def register_panel(hass: HomeAssistant, version: str) -> None:
    """The approval page: hidden from the sidebar (no title), admins only."""
    try:
        await panel_custom.async_register_panel(hass, frontend_url_path=PANEL, webcomponent_name="pane-pair",
                                                module_url=f"/pane/pair.js?v={version}", require_admin=True)
    except ValueError:      # already there (the integration was reloaded)
        pass


def _link(hass: HomeAssistant, request: web.Request, code: str) -> str:
    try:
        base = get_url(hass, prefer_external=False, allow_cloud=False)
    except NoURLAvailableError:
        base = f"{request.scheme}://{request.host}"
    return f"{base}/{PANEL}?code={code}"


# ---------------------------------------------------------------------- the tablet's side (no login yet)
class PairStartView(HomeAssistantView):
    url = "/api/pane/pair"
    name = "api:pane:pair"
    requires_auth = False

    def __init__(self, pairings: Pairings) -> None:
        self.pairings = pairings

    async def post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            p = self.pairings.start(str(body.get("name") or ""), str(body.get("screen_id") or ""), str(body.get("device") or ""),
                                    request.remote or "")
        except OverflowError as e:
            return self.json_message(str(e), 429)
        return self.json({"code": p.code, "secret": p.secret, "url": _link(self.pairings.hass, request, p.code), "expires_in": p.left})


class PairPollView(HomeAssistantView):
    url = "/api/pane/pair/{secret}"
    name = "api:pane:pair:poll"
    requires_auth = False

    def __init__(self, pairings: Pairings) -> None:
        self.pairings = pairings

    async def get(self, request: web.Request, secret: str) -> web.Response:
        p = self.pairings.by_secret(secret)
        if p is None:
            return self.json({"status": "expired"}, 404)
        if p.denied:
            del self.pairings.by_code[p.code]
            return self.json({"status": "denied"})
        if p.token:
            del self.pairings.by_code[p.code]       # handed over once
            return self.json({"status": "approved", "token": p.token, "user": p.user}, headers={"Cache-Control": "no-store"})
        return self.json({"status": "pending", "expires_in": p.left})


# ---------------------------------------------------------------------- the phone's side (an admin, signed in)
def _pairings(hass: HomeAssistant) -> Pairings:
    return hass.data["pane_pairings"]


def _guess(users: list[dict], tablet: str) -> str | None:
    """The person whose name shares a word with the tablet's ("Kitchen tablet" -> "KitchenDisplay")."""
    words = {w.lower() for w in tablet.replace("-", " ").split() if len(w) > 2 and w.lower() not in ("tablet", "pane", "fire")}
    for u in users:
        if not u["admin"] and any(w in u["name"].lower() for w in words):
            return u["id"]
    return None


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "pane/pair/info", vol.Required("code"): str})
@websocket_api.async_response
async def ws_pair_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _pairings(hass).find(msg["code"])
    if p is None:
        connection.send_error(msg["id"], "not_found", "That code has expired. The tablet shows a new one: scan it again.")
        return
    users = [{"id": u.id, "name": u.name or "", "admin": False}       # admins aren't offered (see approve)
             for u in await hass.auth.async_get_users() if not u.system_generated and u.is_active and not u.is_admin]
    users.sort(key=lambda u: (u["admin"], u["name"].lower()))
    connection.send_result(msg["id"], {"name": p.name, "device": p.device, "ip": p.ip, "expires_in": p.left,
                                       "approved": p.token is not None, "users": users, "suggested": _guess(users, p.name)})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "pane/pair/approve", vol.Required("code"): str,
                                  vol.Exclusive("user_id", "who"): str, vol.Exclusive("new_user", "who"): str})
@websocket_api.async_response
async def ws_pair_approve(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _pairings(hass).find(msg["code"])
    if p is None:
        connection.send_error(msg["id"], "not_found", "That code has expired. The tablet shows a new one: scan it again.")
        return
    if not msg.get("user_id") and not (msg.get("new_user") or "").strip():
        connection.send_error(msg["id"], "invalid", "Pick who the tablet signs in as.")
        return
    try:
        who = await _pairings(hass).approve(p, msg.get("user_id"), msg.get("new_user"))
    except ValueError as e:
        connection.send_error(msg["id"], "invalid", str(e))
        return
    connection.send_result(msg["id"], {"user": who})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "pane/pair/deny", vol.Required("code"): str})
@websocket_api.async_response
async def ws_pair_deny(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    p = _pairings(hass).find(msg["code"])
    if p is not None:
        p.denied = True
    connection.send_result(msg["id"])

