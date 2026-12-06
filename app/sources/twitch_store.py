import hashlib
import json
import secrets
import sqlite3
import time
from uuid import uuid4

from cryptography.fernet import InvalidToken

from app.clients.twitch import TwitchError
from app.sources.viewers import ViewerRequests


OAUTH_TTL = 600


def _digest(state):
    return hashlib.sha256(state.encode()).digest()


class TwitchStore:
    def __init__(self, store, runtime):
        self.store = store
        self.runtime = runtime
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS twitch_connection (
                    owner TEXT PRIMARY KEY REFERENCES account(id) ON DELETE CASCADE,
                    client_id TEXT NOT NULL, channel_id TEXT NOT NULL, login TEXT NOT NULL,
                    tokens TEXT, hook_id TEXT NOT NULL UNIQUE, hook_secret TEXT NOT NULL,
                    reward_id TEXT, creating_title TEXT, enable_pending INTEGER NOT NULL DEFAULT 0,
                    subscribed INTEGER NOT NULL DEFAULT 0, error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_twitch_channel
                    ON twitch_connection(client_id, channel_id) WHERE tokens IS NOT NULL;
                CREATE TABLE IF NOT EXISTS twitch_oauth (
                    state BLOB PRIMARY KEY, expires REAL NOT NULL,
                    owner TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                    session_digest BLOB NOT NULL REFERENCES session(digest) ON DELETE CASCADE
                );
            """)

    def begin_oauth(self, owner, session):
        state = secrets.token_urlsafe(32)
        digest = self.store.session_digest(owner, session)
        now = time.time()
        with self.store.connect() as db:
            db.execute("DELETE FROM twitch_oauth WHERE expires<=? OR session_digest=?", (now, digest))
            if not db.execute("""
                INSERT INTO twitch_oauth(state,owner,session_digest,expires)
                SELECT ?,account_id,digest,? FROM session WHERE digest=? AND account_id=? AND expires>?
                """, (_digest(state), now + OAUTH_TTL, digest, owner, now)).rowcount:
                raise TwitchError("Сеанс панели завершён. Войдите снова.", 409)
        return state

    def consume_oauth(self, state):
        now = time.time()
        with self.store.connect() as db:
            return db.execute("""
                DELETE FROM twitch_oauth WHERE state=? AND expires>? AND EXISTS (
                    SELECT 1 FROM session WHERE digest=session_digest AND account_id=owner AND expires>?
                ) RETURNING owner,session_digest
                """, (_digest(state), now, now)).fetchone()

    def link(self, pending, client_id, identity, tokens):
        owner = pending["owner"]
        channel = identity["user_id"]
        sealed = self.runtime.seal(json.dumps(tokens))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM session WHERE digest=? AND account_id=? AND expires>?",
                          (pending["session_digest"], owner, time.time())).fetchone() is None:
                raise TwitchError("Сеанс панели завершён. Войдите снова.", 409)
            existing = db.execute("SELECT * FROM twitch_connection WHERE owner=?", (owner,)).fetchone()
            same_link = existing and existing["channel_id"] == channel and existing["client_id"] == client_id
            if existing and existing["tokens"] and existing["client_id"] == client_id and not same_link:
                raise TwitchError("Подтвердите прежний канал Twitch или отключите его перед сменой канала.", 409)
            try:
                if same_link:
                    db.execute("""
                        UPDATE twitch_connection SET tokens=?,login=?,subscribed=0,error=NULL WHERE owner=?
                        """, (sealed, identity["login"], owner))
                else:
                    db.execute("DELETE FROM twitch_connection WHERE owner=?", (owner,))
                    db.execute("""
                        INSERT INTO twitch_connection(owner,client_id,channel_id,login,tokens,hook_id,hook_secret)
                        VALUES (?,?,?,?,?,?,?)
                        """, (owner, client_id, channel, identity["login"], sealed, uuid4().hex,
                              self.runtime.seal(secrets.token_urlsafe(32))))
            except sqlite3.IntegrityError:
                raise TwitchError("Этот канал Twitch уже подключён к другой студии.", 409) from None

    def get(self, owner):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM twitch_connection WHERE owner=?", (owner,)).fetchone()

    def hook(self, id, client_id):
        with self.store.connect() as db:
            return db.execute("""
                SELECT * FROM twitch_connection WHERE hook_id=? AND client_id=? AND tokens IS NOT NULL
                """, (id, client_id)).fetchone()

    def active(self, client_id):
        with self.store.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT owner FROM twitch_connection WHERE client_id=? AND tokens IS NOT NULL", (client_id,))]

    def update(self, link, **fields):
        assignments = ",".join(f"{key}=?" for key in fields)
        with self.store.connect() as db:
            db.execute(f"UPDATE twitch_connection SET {assignments} WHERE owner=? AND hook_id=?",
                       (*fields.values(), link["owner"], link["hook_id"]))

    def save_tokens(self, link, tokens):
        sealed = self.runtime.seal(json.dumps(tokens))
        with self.store.connect() as db:
            saved = db.execute("""
                UPDATE twitch_connection SET tokens=? WHERE owner=? AND hook_id=? AND tokens=?
                """, (sealed, link["owner"], link["hook_id"], link["tokens"])).rowcount
        return bool(saved)

    def tokens(self, link):
        return json.loads(self._unseal(link["tokens"]))

    def secret(self, link):
        return self._unseal(link["hook_secret"])

    def _unseal(self, value):
        try:
            return self.runtime.unseal(value)
        except (InvalidToken, OSError, ValueError):
            raise TwitchError("Восстановите файл .private/settings.key из копии тома панели.") from None

    def receive(self, link, event):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("""
                SELECT 1 FROM twitch_connection WHERE owner=? AND hook_id=? AND channel_id=? AND reward_id=?
                    AND tokens IS NOT NULL
                """, (link["owner"], link["hook_id"], event.channel_id, event.reward_id)).fetchone()
            if active:
                return ViewerRequests.receive(db, link["owner"], event)[0]
        return None
