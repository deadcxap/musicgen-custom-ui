import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from app.briefs import normalize_newlines
from app.lyric_review import retained_findings
from app.usage import Usage, add_cost, add_usage


SESSION_SECONDS = 7 * 24 * 60 * 60
ADMIN_ID = "admin"


def lyrics_hash(lyrics: str) -> str:
    return hashlib.sha256(lyrics.encode("utf-8")).hexdigest()


class AccountConflict(ValueError):
    pass


class SessionExpired(ValueError):
    pass


def password_hash(password: str) -> bytes:
    salt = secrets.token_bytes(16)
    return salt + hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def password_matches(password: str, verifier: bytes) -> bool:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), verifier[:16], 600_000)
    return hmac.compare_digest(digest, verifier[16:])


def validate_username(username: str) -> str:
    if not isinstance(username, str) or not username.strip() or len(username) > 80 or not username.isprintable():
        raise ValueError("Введите логин от 1 до 80 символов.")
    return username.strip()


def validate_password(password: str) -> None:
    if not isinstance(password, str) or not 8 <= len(password) <= 1024 or len(password.encode()) > 2048:
        raise ValueError("Введите пароль от 8 до 1024 символов (до 2048 байт в UTF-8).")


class StudioStorage:
    def __init__(self, database: Path, owner: str):
        self.database = database
        self.owner = owner

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _draft(row):
        brief = json.loads(row["brief"])
        brief.setdefault("instrumental", False)
        if "lyrics" in brief:
            brief["lyrics"] = normalize_newlines(brief["lyrics"])
        data = dict(row)
        del data["owner"]
        del data["review_in_flight"]
        record = data.pop("lyric_review")
        score = data.pop("yue_score")
        data["score"] = json.loads(score)["info"] if score else None
        review = json.loads(record) if record and not brief["instrumental"] else None
        data["review"] = (review["result"] if review and review["hash"] == lyrics_hash(brief.get("lyrics", ""))
                          else None)
        data["preparation_costs"] = json.loads(row["preparation_costs"]) if row["preparation_costs"] else None
        return {**data, "brief": brief, "usage": json.loads(row["usage"]) if row["usage"] else None,
                "missing_reference": bool(row["missing_reference"])}

    def drafts(self):
        with self.connect() as db:
            return [self._draft(row) for row in db.execute(
                "SELECT * FROM draft WHERE owner=? ORDER BY created DESC", (self.owner,))]

    def draft(self, draft_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM draft WHERE owner=? AND id=?", (self.owner, draft_id)).fetchone()
            return self._draft(row) if row else None

    def create_draft(self, request, brief, usage: Usage | None = None, *,
                     reference_id: str | None = None, missing_reference: bool = False):
        with self.connect() as db:
            key = self.insert_draft(db, request, brief, usage, reference_id=reference_id,
                                    missing_reference=missing_reference)
        return self.draft(key)

    def insert_draft(self, db, request, brief, usage: Usage | None = None, *,
                     reference_id: str | None = None, missing_reference: bool = False):
        key = uuid4().hex
        costs = json.dumps({"text": usage["cost_usd"], "reviews": "0"}) if usage is not None else None
        db.execute("""
            INSERT INTO draft (id,owner,request,brief,created,usage,preparation_costs,reference_id,missing_reference)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (key, self.owner, request, json.dumps(brief, ensure_ascii=False), time.time(),
              json.dumps(usage) if usage is not None else None, costs, reference_id, missing_reference))
        return key

    def _add_usage(self, db, key: str, sample: Usage, category: Literal["text", "reviews"]):
        row = db.execute("SELECT usage, preparation_costs FROM draft WHERE owner=? AND id=?",
                         (self.owner, key)).fetchone()
        if row is not None:
            previous = json.loads(row["usage"]) if row["usage"] else None
            total = add_usage(previous, sample)
            costs = row["preparation_costs"]
            if costs is not None:
                breakdown = json.loads(costs)
                breakdown[category] = add_cost(breakdown[category], sample["cost_usd"])
                costs = json.dumps(breakdown)
            db.execute("UPDATE draft SET usage=?, preparation_costs=? WHERE owner=? AND id=?",
                       (json.dumps(total), costs, self.owner, key))

    @staticmethod
    def score_inputs(brief):
        return (normalize_newlines(brief.get("lyrics", "")), brief.get("style"), brief.get("bpm"),
                brief.get("instrumental", False))

    def save_score(self, key, brief, abc, info):
        info = {**info, "id": uuid4().hex}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT brief FROM draft WHERE owner=? AND id=?", (self.owner, key)).fetchone()
            if not row or self.score_inputs(json.loads(row["brief"])) != self.score_inputs(brief):
                return None
            db.execute("UPDATE draft SET yue_score=? WHERE owner=? AND id=?",
                       (json.dumps({"abc": abc, "info": info}, ensure_ascii=False), self.owner, key))
        return info

    def score_for_render(self, key, score_id, brief):
        with self.connect() as db:
            row = db.execute("SELECT brief,yue_score FROM draft WHERE owner=? AND id=?", (self.owner, key)).fetchone()
        if row and row["yue_score"] and self.score_inputs(json.loads(row["brief"])) == self.score_inputs(brief):
            score = json.loads(row["yue_score"])
            if score["info"]["id"] == score_id:
                return score
        return None

    def add_usage(self, key: str, sample: Usage):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._add_usage(db, key, sample, "text")

    @staticmethod
    def _review_after_edit(row, brief, edits):
        stored = row["lyric_review"]
        if not stored or brief.get("instrumental"):
            return None
        record = json.loads(stored)
        words = brief.get("lyrics", "")
        digest = lyrics_hash(words)
        result = record["result"]
        retry_superseded = result["status"] == "pending" and result["findings"] and record["hash"] != digest
        if edits and (result["status"] in {"flagged", "changed"} or retry_superseded):
            original = normalize_newlines(json.loads(row["brief"]).get("lyrics", ""))
            if record["hash"] == lyrics_hash(original):
                kept = retained_findings(original, words, result["findings"], edits)
                return json.dumps({**record, "hash": digest, "result": {"status": "changed", "findings": kept}})
        # A manual review of the submitted words can finish before their autosave.
        return stored if record["hash"] == digest else None

    def update_draft(self, key, brief, reference_id, revision=None, *, review_edits=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT brief, lyric_review FROM draft WHERE owner=? AND id=? AND (? IS NULL OR revision=?)
            """, (self.owner, key, revision, revision)).fetchone()
            if row is None:
                return None
            review = self._review_after_edit(row, brief, review_edits)
            keep_score = self.score_inputs(brief) == self.score_inputs(json.loads(row["brief"]))
            updated = db.execute("""
                UPDATE draft SET brief=?, reference_id=?, revision=revision+1,
                    lyric_review=?, yue_score=CASE WHEN ? THEN yue_score END,
                    missing_reference=CASE WHEN ? IS NOT NULL THEN 0 ELSE missing_reference END
                WHERE owner=? AND id=? RETURNING *
            """, (json.dumps(brief, ensure_ascii=False), reference_id, review, keep_score, reference_id, self.owner, key)).fetchone()
            return self._draft(updated)

    def review_record(self, key):
        with self.connect() as db:
            row = db.execute("SELECT lyric_review FROM draft WHERE owner=? AND id=?", (self.owner, key)).fetchone()
            return json.loads(row[0]) if row and row[0] else None

    def start_review(self, key, record):
        with self.connect() as db:
            return db.execute("UPDATE draft SET lyric_review=? WHERE owner=? AND id=?",
                              (json.dumps(record), self.owner, key)).rowcount == 1

    def begin_review_call(self, key, ticket):
        with self.connect() as db:
            return db.execute("""UPDATE draft SET review_in_flight=1 WHERE owner=? AND id=?
                AND json_extract(lyric_review, '$.ticket')=? AND json_extract(lyric_review, '$.result.status')='pending'
                """, (self.owner, key, ticket)).rowcount == 1

    def finish_review(self, key, ticket, result, charges):
        with self.connect() as db:
            # Even a superseded result can carry a bill for the completed call.
            db.execute("BEGIN IMMEDIATE")
            for sample in charges:
                self._add_usage(db, key, sample, "reviews")
            db.execute("UPDATE draft SET review_in_flight=0 WHERE owner=? AND id=?", (self.owner, key))
            return db.execute("""UPDATE draft SET lyric_review=json_set(lyric_review, '$.result', json(?))
                WHERE owner=? AND id=? AND json_extract(lyric_review, '$.ticket')=?
                AND json_extract(lyric_review, '$.result.status')='pending'""",
                (json.dumps(result, ensure_ascii=False), self.owner, key, ticket)).rowcount == 1

    def remove_draft(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM draft WHERE owner=? AND id=?", (self.owner, key))

    def settings(self):
        with self.connect() as db:
            row = db.execute("SELECT autoplay,sound FROM studio_playback WHERE owner=?", (self.owner,)).fetchone()
        return {"autoplay": bool(row["autoplay"]), "sound": row["sound"]} if row else {"autoplay": False, "sound": "chime"}

    def save_settings(self, autoplay, sound):
        with self.connect() as db:
            db.execute("""INSERT INTO studio_playback(owner,autoplay,sound) VALUES (?,?,?)
                          ON CONFLICT(owner) DO UPDATE SET autoplay=excluded.autoplay,sound=excluded.sound""",
                       (self.owner, autoplay, sound))


class Storage(StudioStorage):
    def __init__(self, data_dir: Path, username: str, password: str):
        data_dir.mkdir(parents=True, exist_ok=True)
        super().__init__(data_dir / "panel.sqlite3", ADMIN_ID)
        self.external_username = username
        self._external_password = password.encode()
        # A missing username still costs one password check on the public login route.
        self._external_hash = password_hash(password or secrets.token_urlsafe(32))
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS draft (
                    id TEXT PRIMARY KEY, request TEXT NOT NULL, brief TEXT NOT NULL,
                    reference_id TEXT, revision INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
                    usage TEXT, preparation_costs TEXT, missing_reference INTEGER NOT NULL DEFAULT 0,
                    owner TEXT NOT NULL DEFAULT 'admin'
                );
                CREATE TABLE IF NOT EXISTS account (
                    id TEXT PRIMARY KEY, username TEXT UNIQUE, password_hash BLOB,
                    CHECK (id='admin' OR (username IS NOT NULL AND password_hash IS NOT NULL))
                );
                INSERT OR IGNORE INTO account(id) VALUES ('admin');
                CREATE TABLE IF NOT EXISTS session (
                    digest BLOB PRIMARY KEY, expires REAL NOT NULL, account_id TEXT NOT NULL DEFAULT 'admin'
                );
                CREATE TABLE IF NOT EXISTS studio_playback (
                    owner TEXT PRIMARY KEY, autoplay INTEGER NOT NULL, sound TEXT NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(draft)")}
            if "usage" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN usage TEXT")
            if "preparation_costs" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN preparation_costs TEXT")
            if "missing_reference" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN missing_reference INTEGER NOT NULL DEFAULT 0")
            if "owner" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN owner TEXT NOT NULL DEFAULT 'admin'")
            if "lyric_review" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN lyric_review TEXT")
            if "yue_score" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN yue_score TEXT")
            if "review_in_flight" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN review_in_flight INTEGER NOT NULL DEFAULT 0")
            # An interrupted upstream call may have been billed before its receipt arrived.
            db.execute("""UPDATE draft SET usage=NULL, review_in_flight=0,
                          preparation_costs=json_set(preparation_costs, '$.reviews', NULL)
                          WHERE review_in_flight=1""")
            db.execute("""UPDATE draft SET lyric_review=json_set(lyric_review, '$.result.status', 'error',
                          '$.result.detail', 'Проверка прервана перезапуском панели. Можно повторить.')
                          WHERE json_extract(lyric_review, '$.result.status')='pending'""")
            if "account_id" not in {row["name"] for row in db.execute("PRAGMA table_info(session)")}:
                db.execute("ALTER TABLE session ADD COLUMN account_id TEXT NOT NULL DEFAULT 'admin'")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                db.execute("""INSERT OR IGNORE INTO studio_playback(owner,autoplay,sound)
                              SELECT 'admin',autoplay,sound FROM settings WHERE id=1""")
                db.execute("DROP TABLE settings")
            db.execute("CREATE INDEX IF NOT EXISTS draft_owner_created ON draft(owner,created)")
            db.execute("CREATE INDEX IF NOT EXISTS session_account ON session(account_id)")
            admin = self._admin(db)
            if not (admin["username"] or username) or not (admin["password_hash"] or password):
                raise RuntimeError("Для первого входа задайте ADMIN_USERNAME и ADMIN_PASSWORD в настройках контейнера.")

    def for_user(self, user_id: str):
        return StudioStorage(self.database, user_id)

    def account_exists(self, user_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM account WHERE id=?", (user_id,)).fetchone() is not None

    def all_draft_reference_ids(self):
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT DISTINCT reference_id FROM draft WHERE reference_id IS NOT NULL")}

    def remove_consumed_drafts(self, ids):
        with self.connect() as db:
            db.executemany("DELETE FROM draft WHERE id=?", ((key,) for key in ids))

    @staticmethod
    def _admin(db):
        return db.execute("SELECT username,password_hash FROM account WHERE id=?", (ADMIN_ID,)).fetchone()

    def admin_overrides(self, db):
        admin = self._admin(db)
        overrides = {}
        if admin["username"] is not None:
            overrides["ADMIN_USERNAME"] = admin["username"]
        if admin["password_hash"] is not None:
            overrides["ADMIN_PASSWORD"] = True
        return overrides

    def _admin_digest(self, admin, token):
        # The inherited credentials retain the HMAC scheme used by v1 sessions.
        key = hmac.digest(admin["password_hash"] or self._external_password,
                          (admin["username"] or self.external_username).encode(), hashlib.sha256)
        return hmac.digest(key, token.encode(), hashlib.sha256)

    def _session_user(self, db, token):
        if not token or len(token) > 100:
            return None
        admin = self._admin(db)
        now = time.time()
        row = db.execute("""SELECT a.id,a.username FROM session s JOIN account a ON a.id=s.account_id
                           WHERE s.expires>? AND ((s.account_id='admin' AND s.digest=?)
                              OR (s.account_id!='admin' AND s.digest=?))""",
                         (now, self._admin_digest(admin, token), hashlib.sha256(token.encode()).digest())).fetchone()
        if row:
            return {"id": row["id"], "username": row["username"] or self.external_username,
                    "is_admin": row["id"] == ADMIN_ID}
        return None

    def session_user(self, token):
        if not token or len(token) > 100:
            return None
        with self.connect() as db:
            return self._session_user(db, token)

    def session_digest(self, owner, token):
        if owner == ADMIN_ID:
            with self.connect() as db:
                return self._admin_digest(self._admin(db), token)
        return hashlib.sha256(token.encode()).digest()

    def require_admin_session(self, db, token):
        user = self._session_user(db, token)
        if not user or not user["is_admin"]:
            raise SessionExpired("Войдите в панель как администратор.")

    def _credentials(self, db, username):
        admin = self._admin(db)
        if username == (admin["username"] or self.external_username):
            return ADMIN_ID, admin["password_hash"] or self._external_hash
        row = db.execute("SELECT id,password_hash FROM account WHERE id!='admin' AND username=?", (username,)).fetchone()
        return (row["id"], row["password_hash"]) if row else (None, self._external_hash)

    def login(self, username, password):
        with self.connect() as db:
            credentials = self._credentials(db, username)
            account_id, verifier = credentials
            if not password_matches(password, verifier) or account_id is None:
                return None
            # A parallel password reset or deletion must also prevent this login from issuing a session.
            db.execute("BEGIN IMMEDIATE")
            if self._credentials(db, username) != credentials:
                return None
            token = secrets.token_urlsafe(32)
            digest = self._admin_digest(self._admin(db), token) if account_id == ADMIN_ID else hashlib.sha256(token.encode()).digest()
            now = time.time()
            db.execute("DELETE FROM session WHERE expires<=?", (now,))
            db.execute("INSERT INTO session(digest,expires,account_id) VALUES (?,?,?)", (digest, now + SESSION_SECONDS, account_id))
            return token

    def logout(self, token):
        if not token or len(token) > 100:
            return
        with self.connect() as db:
            db.execute("DELETE FROM session WHERE digest IN (?,?)",
                       (self._admin_digest(self._admin(db), token), hashlib.sha256(token.encode()).digest()))

    def set_admin_overrides(self, db, changes, *, keep_token=None):
        if not changes:
            return
        old = self._admin(db)
        name, verifier = old["username"], old["password_hash"]
        if "ADMIN_USERNAME" in changes:
            raw = changes["ADMIN_USERNAME"]
            name = None if raw is None else validate_username(raw)
        if "ADMIN_PASSWORD" in changes:
            raw = changes["ADMIN_PASSWORD"]
            if raw is None:
                verifier = None
            else:
                validate_password(raw)
                verifier = password_hash(raw)
        if not (name or self.external_username) or not (verifier or self._external_password):
            raise ValueError("В контейнере отсутствует значение для восстановления учётной записи администратора.")
        if db.execute("SELECT 1 FROM account WHERE id!='admin' AND username=?", (name or self.external_username,)).fetchone():
            raise AccountConflict("Этот логин уже используется.")
        if (name, verifier) == (old["username"], old["password_hash"]):
            return
        retained = None
        if keep_token:
            retained = db.execute("SELECT expires FROM session WHERE account_id=? AND digest=? AND expires>?",
                                  (ADMIN_ID, self._admin_digest(old, keep_token), time.time())).fetchone()
        db.execute("UPDATE account SET username=?,password_hash=? WHERE id=?", (name, verifier, ADMIN_ID))
        db.execute("DELETE FROM session WHERE account_id=?", (ADMIN_ID,))
        if retained:
            db.execute("INSERT INTO session(digest,expires,account_id) VALUES (?,?,?)",
                       (self._admin_digest(self._admin(db), keep_token), retained["expires"], ADMIN_ID))

    def users(self, token):
        with self.connect() as db:
            self.require_admin_session(db, token)
            return [{"id": row["id"], "username": row["username"] or self.external_username,
                     "is_admin": row["id"] == ADMIN_ID} for row in
                    db.execute("SELECT id,username FROM account ORDER BY id!='admin',username")]

    def create_user(self, token, username, password):
        name = validate_username(username)
        validate_password(password)
        verifier = password_hash(password)
        user_id = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_admin_session(db, token)
            if name in (self.external_username, self._admin(db)["username"]):
                raise AccountConflict("Этот логин зарезервирован для администратора.")
            try:
                db.execute("INSERT INTO account(id,username,password_hash) VALUES (?,?,?)", (user_id, name, verifier))
            except sqlite3.IntegrityError:
                raise AccountConflict("Этот логин уже используется.") from None
        return {"id": user_id, "username": name, "is_admin": False}

    def change_user_password(self, token, user_id, password):
        validate_password(password)
        verifier = password_hash(password)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_admin_session(db, token)
            if user_id == ADMIN_ID:
                raise AccountConflict("Пароль администратора меняется в глобальных настройках.")
            if not db.execute("UPDATE account SET password_hash=? WHERE id=?", (verifier, user_id)).rowcount:
                raise KeyError(user_id)
            db.execute("DELETE FROM session WHERE account_id=?", (user_id,))

    def delete_user(self, token, user_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_admin_session(db, token)
            if user_id == ADMIN_ID:
                raise AccountConflict("Нельзя удалить главного администратора.")
            if not db.execute("DELETE FROM account WHERE id=?", (user_id,)).rowcount:
                raise KeyError(user_id)
            db.execute("DELETE FROM session WHERE account_id=?", (user_id,))
