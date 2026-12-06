import time
from dataclasses import dataclass
from uuid import uuid4


PREPARATION_LEASE = 120
VIEWER_PAGE_SIZE = 6


@dataclass(frozen=True)
class ViewerEvent:
    source: str
    platform: str
    event_id: str
    text: str
    author: str | None = None
    amount: str | None = None
    currency: str | None = None
    channel_id: str = ""
    reward_id: str = ""
    remote_status: str | None = None
    received: float | None = None
    event_type: str = "custom"


class ViewerRequests:
    def __init__(self, store, queue):
        self.store = store
        self.queue = queue
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS viewer_request (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                    source TEXT NOT NULL, platform TEXT NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL,
                    channel_id TEXT NOT NULL, reward_id TEXT NOT NULL,
                    author TEXT, amount TEXT, currency TEXT, original_text TEXT NOT NULL,
                    request TEXT NOT NULL, received REAL NOT NULL, state TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0, attempt TEXT, attempt_until REAL,
                    draft_id TEXT UNIQUE, error TEXT, remote_status TEXT, resolution TEXT,
                    retry_after REAL NOT NULL DEFAULT 0,
                    UNIQUE(owner, source, platform, channel_id, reward_id, event_id)
                );
                CREATE INDEX IF NOT EXISTS viewer_requests_for_owner
                    ON viewer_request(owner, state, received, id);
                CREATE INDEX IF NOT EXISTS viewer_requests_twitch
                    ON viewer_request(owner, channel_id, reward_id, remote_status, retry_after)
                    WHERE source='twitch';
            """)

    @staticmethod
    def receive(db, owner: str, event: ViewerEvent) -> tuple[str, bool]:
        key = (owner, event.source, event.platform, event.channel_id, event.reward_id, event.event_id)
        closed = event.remote_status in {"CANCELED", "FULFILLED"}
        id = uuid4().hex
        created = db.execute("""
            INSERT INTO viewer_request
                (owner,source,platform,channel_id,reward_id,event_id,event_type,id,author,amount,currency,
                 original_text,request,received,state,remote_status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(owner,source,platform,channel_id,reward_id,event_id) DO NOTHING
            """, (*key, event.event_type, id, event.author, event.amount, event.currency, event.text, event.text,
                  event.received if event.received is not None else time.time(),
                  "closed" if closed else "pending", event.remote_status)).rowcount
        if created:
            return id, True
        existing = db.execute("""
            SELECT id FROM viewer_request WHERE owner=? AND source=? AND platform=? AND channel_id=?
                AND reward_id=? AND event_id=?
            """, key).fetchone()["id"]
        if closed:
            ViewerRequests.observe_resolution(db, existing, event.remote_status)
        return existing, False

    @staticmethod
    def observe_resolution(db, id: str, status: str) -> None:
        db.execute("""
            UPDATE viewer_request SET remote_status=?, resolution=NULL, attempt=NULL, attempt_until=NULL,
                state=CASE WHEN state IN ('pending','preparing') THEN 'closed' ELSE state END
            WHERE id=? AND remote_status='UNFULFILLED'
            """, (status, id))

    def defer(self, id: str, seconds: float):
        with self.store.connect() as db:
            db.execute("UPDATE viewer_request SET retry_after=? WHERE id=?", (time.time() + seconds, id))

    def twitch_open(self, owner, channel_id, reward_id):
        with self.store.connect() as db:
            return db.execute("""
                SELECT id, event_id, draft_id, resolution, retry_after FROM viewer_request
                WHERE owner=? AND source='twitch' AND channel_id=? AND reward_id=?
                    AND remote_status='UNFULFILLED' ORDER BY received
                """, (owner, channel_id, reward_id)).fetchall()

    def _recover_preparations(self, db, owner):
        now = time.time()
        if db.execute("""
            SELECT 1 FROM viewer_request WHERE owner=? AND state='preparing' AND attempt_until<=? LIMIT 1
            """, (owner, now)).fetchone() is None:
            return
        db.execute("""
            UPDATE viewer_request SET state='pending', attempt=NULL, attempt_until=NULL,
                error='Подготовка черновика прервалась. Можно повторить.'
            WHERE owner=? AND state='preparing' AND attempt_until<=?
            """, (owner, now))

    def get(self, owner, id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM viewer_request WHERE owner=? AND id=?", (owner, id)).fetchone()
        return row

    def _status(self, row, drafts, outcomes):
        job = outcomes.get(row["draft_id"])
        if row["state"] == "accepted":
            if job and job["ready_at"] is not None:
                return "ready"
            if job and job["status"] != "removed":
                return job["status"] if job["status"] in {"queued", "failed", "uncertain"} else "generating"
            if row["remote_status"] == "CANCELED":
                return "closed"
            return "draft" if row["draft_id"] in drafts else "retry"
        return row["state"]

    def status(self, row, studio):
        draft_id = row["draft_id"]
        if draft_id is None:
            return row["state"]
        drafts = {draft_id} if studio.draft(draft_id) else set()
        return self._status(row, drafts, self.queue.job_outcomes(studio.owner, [draft_id]))

    def snapshot(self, owner, drafts, page=1):
        with self.store.connect() as db:
            self._recover_preparations(db, owner)
            if not db.in_transaction:
                db.execute("BEGIN")
            counts = db.execute("""
                SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE state='pending') AS pending
                FROM viewer_request WHERE owner=?
                """, (owner,)).fetchone()
            pages = max(1, (counts["total"] + VIEWER_PAGE_SIZE - 1) // VIEWER_PAGE_SIZE)
            page = min(page, pages)
            rows = db.execute("""
                SELECT * FROM viewer_request WHERE owner=?
                ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'preparing' THEN 1 ELSE 2 END,
                         CASE WHEN state='pending' THEN received ELSE -received END, id
                LIMIT ? OFFSET ?
                """, (owner, VIEWER_PAGE_SIZE, (page - 1) * VIEWER_PAGE_SIZE)).fetchall()
        outcomes = self.queue.job_outcomes(owner, [row["draft_id"] for row in rows if row["draft_id"]])
        draft_ids = {draft["id"] for draft in drafts}
        keys = ("id", "source", "platform", "event_type", "author", "amount", "currency", "original_text", "request",
                "received", "revision", "draft_id", "error", "remote_status")
        return {"pending": counts["pending"], "page": page, "pages": pages, "items": [
            {**{key: row[key] for key in keys}, "status": self._status(row, draft_ids, outcomes),
             "twitch_sync_pending": bool(row["resolution"] or
                                         (row["remote_status"] == "UNFULFILLED"
                                          and outcomes.get(row["draft_id"], {}).get("ready_at") is not None))}
            for row in rows
        ]}

    def edit(self, owner, id, revision, request):
        with self.store.connect() as db:
            return db.execute("""
                UPDATE viewer_request SET request=?, revision=revision+1, error=NULL
                WHERE owner=? AND id=? AND state='pending' AND revision=?
                """, (request, owner, id, revision)).rowcount > 0

    def begin(self, owner, id, revision, previous_draft):
        attempt = uuid4().hex
        with self.store.connect() as db:
            self._recover_preparations(db, owner)
            return db.execute("""
                UPDATE viewer_request SET state='preparing', attempt=?, attempt_until=?, draft_id=NULL, error=NULL
                WHERE owner=? AND id=? AND revision=?
                    AND (state='pending' OR (state='accepted' AND draft_id=?))
                    AND (remote_status IS NULL OR remote_status='UNFULFILLED')
                RETURNING request, attempt
                """, (attempt, time.time() + PREPARATION_LEASE, owner, id, revision, previous_draft)).fetchone()

    def create_draft(self, studio, id, attempt, request, brief, usage):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT 1 FROM viewer_request WHERE owner=? AND id=? AND state='preparing' AND attempt=?
                """, (studio.owner, id, attempt)).fetchone()
            if row is None:
                return None
            draft_id = studio.insert_draft(db, request, brief, usage)
            db.execute("""
                UPDATE viewer_request SET state='accepted', attempt=NULL, attempt_until=NULL, draft_id=?
                WHERE id=?
                """, (draft_id, id))
        return studio.draft(draft_id)

    def release(self, owner, id, attempt):
        with self.store.connect() as db:
            db.execute("""
                UPDATE viewer_request SET state='pending', attempt=NULL, attempt_until=NULL,
                    error='Черновик не создан. Можно изменить описание или повторить.'
                WHERE owner=? AND id=? AND attempt=?
                """, (owner, id, attempt))

    def reject(self, owner, row):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""
                UPDATE viewer_request SET state='rejected', error=NULL,
                    resolution=CASE WHEN remote_status='UNFULFILLED' THEN 'CANCELED' END, retry_after=0
                WHERE owner=? AND id=? AND state=? AND draft_id IS ? AND revision=?
                """, (owner, row["id"], row["state"], row["draft_id"], row["revision"])).rowcount
            if changed and row["draft_id"]:
                db.execute("DELETE FROM draft WHERE owner=? AND id=?", (owner, row["draft_id"]))
        return bool(changed)

    def canceled(self, owner, draft_id):
        with self.store.connect() as db:
            return db.execute("""
                SELECT 1 FROM viewer_request WHERE owner=? AND draft_id=? AND remote_status='CANCELED'
                """, (owner, draft_id)).fetchone() is not None
