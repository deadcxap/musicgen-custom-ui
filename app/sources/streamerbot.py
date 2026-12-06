import base64
import gzip
import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from app.sources import STREAMERBOT_EVENTS
from app.sources.http import read_event
from app.sources.manual import ManualRequest
from app.sources.viewers import ViewerEvent, ViewerRequests


router = APIRouter()
SETTINGS = "/api/integrations/streamerbot"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
# Streamer.bot 1.x resolves bare assembly names against its app folder.
# Its portable archive ships Newtonsoft.Json while .NET Framework provides the base assemblies.
FRAMEWORK64 = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319"


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    event_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    event_type: Literal["chat", "donation", "custom"]
    source: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    text: Annotated[str, StringConstraints(max_length=4020)]
    author: Annotated[str, StringConstraints(max_length=160)] | None = None
    amount: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,14}([.,][0-9]{1,6})?$")] | None = None
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{3}$")] | None = None


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class StreamerBot:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS streamerbot_connection (
                    owner TEXT PRIMARY KEY REFERENCES account(id) ON DELETE CASCADE,
                    digest BLOB NOT NULL UNIQUE, last_seen REAL
                )
                """)

    def settings(self, owner):
        with self.store.connect() as db:
            row = db.execute("SELECT last_seen FROM streamerbot_connection WHERE owner=?", (owner,)).fetchone()
        return {"enabled": row is not None, "last_seen": row["last_seen"] if row else None,
                "endpoint": STREAMERBOT_EVENTS}

    def issue(self, owner):
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            if not db.execute("""
                INSERT INTO streamerbot_connection(owner,digest) SELECT id,? FROM account WHERE id=?
                ON CONFLICT(owner) DO UPDATE SET digest=excluded.digest,last_seen=NULL
                """, (digest(token), owner)).rowcount:
                raise HTTPException(409, "Студия отключена.")
        return token

    def revoke(self, owner):
        with self.store.connect() as db:
            db.execute("DELETE FROM streamerbot_connection WHERE owner=?", (owner,))

    def authorized(self, key):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM streamerbot_connection WHERE digest=?", (key,)).fetchone() is not None

    def receive(self, key, event: ViewerEvent):
        with self.store.connect() as db:
            row = db.execute("""
                UPDATE streamerbot_connection SET last_seen=? WHERE digest=? RETURNING owner
                """, (time.time(), key)).fetchone()
            if row is None:
                raise HTTPException(401, "Недействительный ключ Streamer.bot.")
            return ViewerRequests.receive(db, row["owner"], event)


@router.get(SETTINGS)
async def bot_settings(request: Request):
    return request.app.state.streamerbot.settings(request.state.user["id"])


@router.get(SETTINGS + "/action")
async def action_import():
    source = (Path(__file__).parents[1] / "static" / "streamerbot-action.cs").read_bytes()
    name = "MusicGen - Send Song Request"
    code = {
        "id": "16ad9ed9-3634-44f4-bd45-1edcbfbaadb3", "type": 99999, "enabled": True, "index": 0,
        "name": name, "byteCode": base64.b64encode(source).decode("ascii"),
        "references": [
            FRAMEWORK64 + r"\mscorlib.dll",
            FRAMEWORK64 + r"\System.dll",
            FRAMEWORK64 + r"\System.Core.dll",
            "Newtonsoft.Json.dll",
        ],
        "precompile": False,
        "delayStart": False, "parentId": None, "weight": 0.0, "saveResultToVariable": False,
    }
    action = {
        "id": "8a83f55d-8a4c-459b-8837-555c28fd3b26", "name": name, "enabled": True,
        "group": "MusicGen", "queue": None, "triggers": [], "subActions": [code], "collapsedGroups": [],
    }
    export = {
        "meta": {"name": name, "version": "1.0.1", "author": "MusicGen Custom UI", "minimumVersion": "1.0.0"},
        "data": {"actions": [action], "queues": [], "commands": [], "websocketServers": [],
                 "websocketClients": [], "timers": []},
        "version": 23, "exportedFrom": "1.0.5", "minimumVersion": "1.0.0",
    }
    encoded = base64.b64encode(b"SBAE" + gzip.compress(json.dumps(export).encode(), mtime=0)).decode("ascii")
    return PlainTextResponse(encoded, headers={"Content-Disposition": 'attachment; filename="musicgen-action.sb"'})


@router.post(SETTINGS + "/key")
async def issue_key(request: Request):
    return {"token": request.app.state.streamerbot.issue(request.state.user["id"])}


@router.delete(SETTINGS + "/key")
async def revoke_key(request: Request):
    request.app.state.streamerbot.revoke(request.state.user["id"])
    return {"ok": True}


@router.post(STREAMERBOT_EVENTS)
async def bot_event(request: Request):
    bot = request.app.state.streamerbot
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not TOKEN_PATTERN.fullmatch(token) or not bot.authorized(key := digest(token)):
        raise HTTPException(401, "Недействительный ключ Streamer.bot.")
    try:
        payload = Event.model_validate_json(await read_event(request))
    except ValidationError:
        raise HTTPException(422, "Проверьте поля события Streamer.bot.") from None
    parts = payload.text.split(maxsplit=1)
    if not parts or parts[0].casefold() != "!песня":
        return {"status": "ignored"}
    try:
        text = ManualRequest(request=parts[1] if len(parts) == 2 else "").request
    except ValidationError:
        raise HTTPException(422, "Формат заявки — !песня <описание до 4000 символов>.") from None
    event = ViewerEvent("streamerbot", payload.source, payload.event_id, text, author=payload.author,
                        amount=payload.amount.replace(",", ".") if payload.amount else None,
                        currency=payload.currency.upper() if payload.currency else None, event_type=payload.event_type)
    id, created = bot.receive(key, event)
    return JSONResponse({"id": id, "status": "received" if created else "duplicate"},
                        status_code=201 if created else 200)
