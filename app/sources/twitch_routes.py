import hmac
import json
import re
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.clients.twitch import TwitchError
from app.sources import TWITCH_CALLBACK, TWITCH_EVENTS
from app.sources.http import read_event
from app.sources.twitch import REDEMPTION_TYPES, RewardSettings, public_url
from app.sources.twitch_store import OAUTH_TTL
from app.web import COOKIE


router = APIRouter()
SETTINGS = "/api/integrations/twitch"
STATE_COOKIE = "panel_twitch_oauth"
OAUTH_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
SIGNATURE = re.compile(r"sha256=[a-f0-9]{64}")


def settings_error(exc):
    return HTTPException(409 if exc.status in {400, 403, 404, 409} else 502, str(exc))


@router.get(SETTINGS)
async def twitch_settings(request: Request):
    return await request.app.state.twitch.settings(request.state.user["id"])


@router.post(SETTINGS + "/connect")
async def begin_twitch(request: Request):
    twitch = request.app.state.twitch
    if not twitch.configured:
        raise HTTPException(409, "Администратор должен задать данные приложения Twitch и HTTPS-адрес панели.")
    if public_url(f"{request.url.scheme}://{request.url.netloc}") != twitch.base_url:
        raise HTTPException(409, f"Откройте настройки Twitch по адресу {twitch.base_url}.")
    try:
        state = twitch.links.begin_oauth(request.state.user["id"], request.cookies[COOKIE])
    except TwitchError as exc:
        raise settings_error(exc) from None
    # A narrowly scoped Lax cookie survives the redirect. The studio cookie stays Strict.
    reply = JSONResponse({"url": twitch.api.authorization_url(twitch.redirect_uri, state)})
    reply.set_cookie(STATE_COOKIE, state, max_age=OAUTH_TTL, path=TWITCH_CALLBACK, httponly=True,
                     secure=True, samesite="lax")
    return reply


@router.get(TWITCH_CALLBACK)
async def return_from_twitch(request: Request):
    twitch = request.app.state.twitch
    state = request.query_params.get("state", "")
    cookie = request.cookies.get(STATE_COOKIE, "")
    status = "expired"
    if (twitch.configured and OAUTH_VALUE.fullmatch(state) and OAUTH_VALUE.fullmatch(cookie)
            and hmac.compare_digest(state, cookie)):
        pending = twitch.links.consume_oauth(state)
        if pending:
            primary_session = request.cookies.get(COOKIE)
            if primary_session and not hmac.compare_digest(
                    twitch.links.store.session_digest(pending["owner"], primary_session), pending["session_digest"]):
                raise HTTPException(409, "Активная студия изменилась во время подключения Twitch.")
            if request.query_params.get("error"):
                status = "denied"
            elif (code := request.query_params.get("code")) and len(code) <= 512:
                try:
                    await twitch.connect(pending, code)
                    status = "connected"
                except TwitchError as exc:
                    status = "conflict" if exc.status == 409 else "error"
    # A same-origin navigation from this page can send the Strict studio cookie.
    destination = "/?twitch=" + status
    reply = HTMLResponse(
        f'<!doctype html><html lang="ru"><meta charset="utf-8"><title>Twitch · MusicGen</title>'
        f'<meta http-equiv="refresh" content="0;url={destination}">'
        f'<a href="{destination}">Вернуться в панель</a></html>',
        headers={"Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'"},
    )
    reply.delete_cookie(STATE_COOKIE, path=TWITCH_CALLBACK, secure=True, httponly=True, samesite="lax")
    return reply


@router.put(SETTINGS + "/reward")
async def save_reward(request: Request, payload: RewardSettings):
    try:
        return await request.app.state.twitch.save_reward(request.state.user["id"], payload)
    except TwitchError as exc:
        raise settings_error(exc) from None


@router.post(SETTINGS + "/disconnect")
async def disconnect_twitch(request: Request):
    try:
        await request.app.state.twitch.disconnect(request.state.user["id"])
    except TwitchError as exc:
        raise settings_error(exc) from None
    return {"ok": True}


def verify(body, headers, secret):
    id = headers.get("twitch-eventsub-message-id", "")
    timestamp = headers.get("twitch-eventsub-message-timestamp", "")
    signature = headers.get("twitch-eventsub-message-signature", "")
    if not 0 < len(id) <= 200 or len(timestamp) > 40 or not SIGNATURE.fullmatch(signature):
        return False
    try:
        sent = datetime.fromisoformat(timestamp)
        if sent.tzinfo is None or abs(time.time() - sent.timestamp()) > 600:
            return False
    except (ValueError, OverflowError):
        return False
    expected = "sha256=" + hmac.digest(secret.encode(), (id + timestamp).encode() + body, "sha256").hex()
    return hmac.compare_digest(signature, expected)


@router.post(TWITCH_EVENTS + "/{hook_id}")
async def twitch_event(request: Request, hook_id: str):
    twitch = request.app.state.twitch
    link = twitch.links.hook(hook_id, twitch.api.client_id) if twitch.configured else None
    if link is None or not link["reward_id"]:
        raise HTTPException(404, "Подключение Twitch не найдено.")
    body = await read_event(request)
    try:
        secret = twitch.links.secret(link)
    except TwitchError:
        raise HTTPException(503, "Обработчик Twitch временно недоступен.") from None
    if not verify(body, request.headers, secret):
        raise HTTPException(403, "Twitch не подтвердил подпись события.")
    try:
        payload = json.loads(body)
        subscription = payload["subscription"]
        condition = subscription["condition"]
        if (subscription["type"] not in REDEMPTION_TYPES or subscription["version"] != "1"
                or condition["broadcaster_user_id"] != link["channel_id"]
                or condition.get("reward_id", link["reward_id"]) != link["reward_id"]):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "Событие принадлежит другой подписке Twitch.") from None

    kind = request.headers.get("twitch-eventsub-message-type")
    if kind == "webhook_callback_verification":
        challenge = payload.get("challenge")
        if isinstance(challenge, str) and 0 < len(challenge) <= 256:
            return PlainTextResponse(challenge)
    elif kind == "notification" and twitch.receive(link, payload.get("event")):
        return Response(status_code=204)
    elif kind == "revocation" and subscription.get("status") in {
        "authorization_revoked", "notification_failures_exceeded", "user_removed", "version_removed",
        "webhook_callback_verification_failed",
    }:
        twitch.links.update(link, subscribed=0, error="Подписка Twitch была отозвана.")
        twitch.validate_after.pop(link["owner"], None)
        twitch.schedule(link["owner"], resync=True)
        return Response(status_code=204)
    raise HTTPException(400, "Неизвестный формат события Twitch.")
