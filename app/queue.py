"""Persistent, cross-studio FIFO for a single shared GPU."""

import asyncio
import fcntl
import json
import logging
import math
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from uuid import uuid4

from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.mp3 import MPEGInfo

from app.briefs import EditableBrief
from app.clients.ace_step import AceStep, generation_payload
from app.clients.yue2 import MAX_METADATA, YueUncertain
from app.queue_engines import (
    AceGeneration, RunwareGeneration, YueGeneration, RESTORE_CONFIGURATION, TIMEOUT, YUE_UNCERTAIN, _job_id,
)
from app.usage import PreparationCosts, add_cost
from app.yue_score import score_info


ACTIVE = "('running', 'timed_out', 'finishing', 'uncertain')"
BLOCKING = "('queued', 'running', 'timed_out', 'finishing', 'uncertain')"
logger = logging.getLogger("uvicorn.error.panel.queue")


def _mp3_seconds(path: Path) -> float | None:
    try:
        with path.open("rb") as stream:
            duration = MPEGInfo(stream).length
    except (OSError, MutagenError, ValueError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _saved_json(raw, expected=dict):
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, expected) else None


def _runware_cost(raw_result):
    metadata = _saved_json(raw_result) or {}
    cost = metadata.get("cost")
    return cost if type(cost) in (int, float) and 0 <= cost <= sys.float_info.max else None


def _record_runware_sample(db, seq, raw_result, seconds):
    cost = _runware_cost(raw_result)
    if cost is None or type(seconds) not in (int, float) or not 0 < seconds < math.inf:
        return
    db.execute("""INSERT INTO runware_samples(job_seq, duration_seconds, cost_usd) VALUES(?, ?, ?)
                  ON CONFLICT(job_seq) DO NOTHING""", (seq, seconds, float(cost)))


def _history_score(abc, path, selection):
    try:
        if abc is None:
            with path.open("rb") as source:
                data = source.read(MAX_METADATA + 1)
            if len(data) > MAX_METADATA:
                return None
            abc = data.decode("utf-8")
        info = score_info(abc)
        if not math.isfinite(info["duration_seconds"]):
            return None
    except (ValueError, OverflowError, OSError):
        # A nonstandard or missing score must not hide the rest of the approved job.
        return None
    return {"tempo": info["tempo"], "meter": info["meter"], "bars": info["bars"],
            "duration_seconds": info["duration_seconds"], "intro_bars": sum(info["bars_per_intro_block"]),
            "trimmed_bars": selection.get("trimmed_bars"), "trim_intro_blocks": selection.get("trim_intro_blocks")}


class Queue:
    def __init__(self, data_dir: Path, ace: AceStep | None, poll_interval: float = 2.5, deadline: float = 180,
                 *, account_exists: Callable[[str], bool] | None = None, can_submit: Callable[[], bool] | None = None,
                 download_http=None):
        self.root = Path(data_dir)
        self.tracks = self.root / "tracks"
        self.clips = self.root / "queue-clips"
        self.tracks.mkdir(parents=True, exist_ok=True)
        self.clips.mkdir(exist_ok=True)
        self.staging = self.root / "queue-stage"
        self.staging.mkdir(exist_ok=True)
        self.configure_engine("ace_step", ace)
        self.can_submit = can_submit
        self.download_http = download_http
        self.step_lock = asyncio.Lock()
        self.account_exists = account_exists
        self.poll_interval = poll_interval
        self.deadline = deadline
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                    request TEXT NOT NULL, brief TEXT NOT NULL, clip TEXT,
                    status TEXT NOT NULL, stage TEXT NOT NULL, error TEXT, progress INTEGER,
                    created_at REAL NOT NULL, submitted_at REAL, ready_at REAL, last_update REAL,
                    remote_id TEXT, audio_route TEXT, idle_since REAL, status_since REAL,
                    payload TEXT, usage TEXT, preparation_costs TEXT, duration_seconds REAL,
                    instrumental INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
            if "ace_config" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN ace_config TEXT")
            if "engine" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN engine TEXT NOT NULL DEFAULT 'ace_step'")
                # The original index covered ACE states only.
                db.execute("DROP INDEX IF EXISTS single_active")
            db.execute("""CREATE TABLE IF NOT EXISTS gpu_plan (
                slot INTEGER PRIMARY KEY CHECK(slot=1), token TEXT NOT NULL, status TEXT NOT NULL, configuration_id TEXT
            )""")
            if "owner" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT 'admin'")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_by_owner ON jobs(owner, seq)")
            if "status_since" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN status_since REAL")
                db.execute(f"""UPDATE jobs SET status_since=COALESCE(last_update, submitted_at, created_at)
                               WHERE status IN {ACTIVE}""")
            if "payload" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN payload TEXT")
                # Earlier releases sent these fields directly from the approved brief.
                for row in db.execute("SELECT seq, brief FROM jobs WHERE status != 'removed'"):
                    try:
                        payload = generation_payload(json.loads(row["brief"]))
                    except (TypeError, ValueError):
                        continue
                    db.execute("UPDATE jobs SET payload=? WHERE seq=?",
                               (json.dumps(payload, ensure_ascii=False), row["seq"]))
            if "usage" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN usage TEXT")
            if "preparation_costs" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN preparation_costs TEXT")
            if "duration_seconds" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN duration_seconds REAL")
            if "instrumental" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN instrumental INTEGER NOT NULL DEFAULT 0")
            if "selection" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN selection TEXT")
            if "runware_result" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN runware_result TEXT")
                db.execute("ALTER TABLE jobs ADD COLUMN next_download REAL")
                db.execute("ALTER TABLE jobs ADD COLUMN download_until REAL")
            db.execute("""CREATE TABLE IF NOT EXISTS runware_samples (
                job_seq INTEGER PRIMARY KEY, duration_seconds REAL NOT NULL, cost_usd REAL NOT NULL
            )""")
            # Backfill existing history, including tracks created by an older panel on the same volume.
            for row in db.execute("""SELECT seq, runware_result, duration_seconds FROM jobs
                                     WHERE engine='runware' AND status='ready' AND duration_seconds > 0
                                       AND seq NOT IN (SELECT job_seq FROM runware_samples)"""):
                _record_runware_sample(db, row["seq"], row["runware_result"], row["duration_seconds"])
            db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS single_active ON jobs((1)) WHERE status IN {ACTIVE}")

    def configure_engine(self, name, client):
        if name == "runware" and client:
            self.bind_legacy_runware_jobs(client)
        adapter = {"ace_step": AceGeneration, "yue2": YueGeneration, "runware": RunwareGeneration}[name]
        self.engine = adapter(self, client)

    def bind_legacy_runware_jobs(self, client):
        # Before cloud settings were editable, pending jobs recorded only the
        # endpoint. Bind those jobs to the credential in use on this upgrade.
        with self._db() as db:
            db.execute(f"""UPDATE jobs SET ace_config=? WHERE engine='runware'
                           AND status IN {BLOCKING} AND ace_config=?""",
                       (client.configuration_id, client.legacy_configuration_id))

    @property
    def engine_name(self):
        return self.engine.name

    @property
    def engine_client(self):
        return self.engine.client

    @property
    def ace(self):
        return self.engine_client if self.engine_name == "ace_step" else None

    @ace.setter
    def ace(self, client):
        self.configure_engine("ace_step", client)

    @staticmethod
    def now():
        return time.time()

    @staticmethod
    def measure(path: Path):
        if path.suffix == ".mp3":
            return _mp3_seconds(path)
        try:
            duration = FLAC(path).info.length
        except (OSError, MutagenError, ValueError):
            return None
        return duration if math.isfinite(duration) and duration > 0 else None

    @property
    def configuration_id(self):
        return getattr(self.engine_client, "configuration_id", None)

    @staticmethod
    def _required(db):
        plan = db.execute("SELECT configuration_id FROM gpu_plan WHERE slot=1").fetchone()
        if plan:
            return {"engine": "yue2", "configuration_id": plan["configuration_id"]}
        row = db.execute(f"""SELECT engine, ace_config AS configuration_id FROM jobs
                             WHERE status IN {BLOCKING} ORDER BY seq LIMIT 1""").fetchone()
        return dict(row) if row else None

    def required_configuration(self):
        with self._db() as db:
            return self._required(db)

    def busy(self):
        return self.required_configuration() is not None

    def _matches(self, engine, identity):
        return self.engine_name == engine and (identity is None or self.configuration_id == identity)

    def uncertain_token(self):
        with self._db() as db:
            plan = db.execute("SELECT token FROM gpu_plan WHERE status='uncertain'").fetchone()
            if plan:
                return "plan-" + plan["token"]
            job = db.execute("SELECT id FROM jobs WHERE engine='yue2' AND status='uncertain'").fetchone()
            return "job-" + job["id"] if job else None

    def uncertain(self):
        return self.uncertain_token() is not None

    def release_uncertain(self, expected_token: str):
        if not isinstance(expected_token, str):
            raise ValueError("Нет ожидающего подтверждения задания YuE2.")
        job = None
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if expected_token.startswith("plan-"):
                released = db.execute("DELETE FROM gpu_plan WHERE token=? AND status='uncertain'",
                                      (expected_token[5:],)).rowcount
            elif expected_token.startswith("job-"):
                # Generation time ends when the connection was lost, even if an administrator releases it later.
                job = db.execute("""UPDATE jobs SET status='failed', stage='Ошибка',
                                         error='Генератор проверен администратором. Результат не получен.'
                                         WHERE id=? AND engine='yue2' AND status='uncertain' RETURNING seq""",
                                 (expected_token[4:],)).fetchone()
                released = job is not None
            else:
                released = 0
            if not released:
                raise ValueError("Эта заявка уже не ожидает подтверждения.")
        if job:
            self._clear_stage(job["seq"])
        logger.info("Администратор подтвердил освобождение генератора YuE2")

    @asynccontextmanager
    async def plan_slot(self):
        # The file lock distinguishes a live planner from a persisted intent left by a dead process.
        with (self.root / "plan.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Дождитесь окончания подготовки партитуры.") from None
            if self.engine_name != "yue2" or self.engine_client is None:
                raise ValueError("Для подготовки партитуры требуется YuE2.")
            token = uuid4().hex
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if self._required(db):
                    raise ValueError("Дождитесь освобождения очереди для подготовки партитуры.")
                db.execute("INSERT INTO gpu_plan(slot,token,status,configuration_id) VALUES(1,?,'running',?)",
                           (token, self.configuration_id))
            try:
                yield
            except (asyncio.CancelledError, YueUncertain, TimeoutError, OSError):
                with self._db() as db:
                    db.execute("UPDATE gpu_plan SET status='uncertain' WHERE token=?", (token,))
                raise
            finally:
                with self._db() as db:
                    db.execute("DELETE FROM gpu_plan WHERE token=? AND status='running'", (token,))

    def _plan_holds_slot(self, db):
        plan = db.execute("SELECT status FROM gpu_plan WHERE slot=1").fetchone()
        if not plan:
            return False
        if plan["status"] == "running":
            with (self.root / "plan.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                db.execute("UPDATE gpu_plan SET status='uncertain' WHERE slot=1")
                logger.warning("Подготовка партитуры прервана, очередь ожидает подтверждения администратора")
        return True

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.root / "queue.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, draft_id: str, request: str, brief: dict, reference: Path | None = None,
                *, usage: dict | None = None, preparation_costs: PreparationCosts | None = None,
                owner: str = "admin", abc: str | None = None, seed: int | None = None, selection: dict | None = None) -> str:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE id=? AND owner=?", (draft_id, owner)).fetchone():
                return draft_id
            required = self._required(db)
            if required and not self._matches(required["engine"], required["configuration_id"]):
                raise ValueError("Восстановите генератор сохранённых заявок в глобальных настройках.")
            if reference is not None and self.engine_name != "ace_step":
                name = "Runware" if self.engine_name == "runware" else "YuE2"
                raise ValueError(f"{name} не поддерживает аудиореференсы. Снимите референс перед отправкой.")
            payload = self.engine.payload(brief, abc=abc, seed=seed)
            row = db.execute("""
                INSERT INTO jobs(id, owner, request, brief, payload, usage, preparation_costs, created_at, instrumental,
                                 engine, ace_config, selection, status, stage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'В очереди') RETURNING seq, id
            """, (draft_id, owner, request, json.dumps(brief, ensure_ascii=False),
                  json.dumps(payload, ensure_ascii=False), json.dumps(usage) if usage is not None else None,
                  json.dumps(preparation_costs) if preparation_costs is not None else None,
                  time.time(), brief.get("instrumental", False), self.engine_name, self.configuration_id,
                  json.dumps(selection, ensure_ascii=False) if selection else None)).fetchone()
            if reference is not None:
                suffix = reference.suffix.lower()
                if not (suffix[1:].isalnum() and len(suffix) <= 8):
                    suffix = ".audio"
                clip = self.clips / f"{row['seq']}{suffix}"
                try:
                    shutil.copyfile(reference, clip)
                except OSError as exc:
                    clip.unlink(missing_ok=True)
                    raise ValueError("Не удалось приложить аудиореференс.") from exc
                db.execute("UPDATE jobs SET clip=? WHERE id=?", (clip.name, draft_id))
        logger.info("job=%s Заявка добавлена в очередь", _job_id(row))
        return draft_id

    @staticmethod
    def _metrics(row: sqlite3.Row) -> dict:
        finished = row["status_since"] if row["status"] in {"failed", "uncertain"} else row["ready_at"]
        if row["engine"] in {"yue2", "runware"} and row["status"] in {"running", "finishing"}:
            finished = time.time()
        started = row["submitted_at"]
        usage = _saved_json(row["usage"])
        preparation = _saved_json(row["preparation_costs"]) or {}
        music = "0"
        if row["engine"] == "runware":
            charge = _runware_cost(row["runware_result"])
            if charge is not None:
                music = str(charge)
            elif row["status"] != "queued":
                music = None
        return {
            "elapsed_seconds": max(0, finished - started) if finished is not None and started is not None else None,
            "duration_seconds": row["duration_seconds"],
            "usage": usage,
            "costs": {"text": preparation.get("text"), "reviews": preparation.get("reviews"), "music": music,
                      "total": add_cost(usage.get("cost_usd") if usage is not None else None, music)},
        }

    def consumed_ids(self) -> list[str]:
        with self._db() as db:
            return [row[0] for row in db.execute("SELECT id FROM jobs")]

    def job_outcomes(self, owner: str, ids: list[str]) -> dict[str, dict]:
        if not ids:
            return {}
        with self._db() as db:
            return {row["id"]: dict(row) for row in db.execute("""
                SELECT id,status,ready_at FROM jobs WHERE owner=?
                    AND id IN (SELECT value FROM json_each(?))
                """, (owner, json.dumps(ids)))}

    def runware_statistics(self) -> dict:
        """Average spend per minute of delivered music across the studios."""
        with self._db() as db:
            row = db.execute("""SELECT COUNT(*) AS tracks, TOTAL(duration_seconds) AS duration_seconds,
                                       TOTAL(cost_usd) AS cost_usd FROM runware_samples""").fetchone()
        minutes = row["duration_seconds"] / 60
        return {**dict(row), "cost_per_minute_usd": row["cost_usd"] / minutes if minutes else None}

    def state(self, owner: str | None = "admin") -> list[dict]:
        """Return FIFO-ordered jobs. The all-studio history includes each row's owner."""
        owner_filter = "" if owner is None else "AND owner=:owner"
        with self._db() as db:
            rows = db.execute(f"""
                SELECT id, owner, request, engine, ace_config, status, stage, error, progress, created_at, ready_at,
                       last_update, status_since, submitted_at, duration_seconds, usage, preparation_costs, instrumental,
                       runware_result
                FROM jobs WHERE status != 'removed' {owner_filter} ORDER BY seq
            """, {"owner": owner}).fetchall()
        jobs = []
        waiting = {}
        now = time.time()
        for row in rows:
            job = dict(row)
            if owner is not None:
                del job["owner"]
            del job["preparation_costs"], job["runware_result"]
            job["instrumental"] = bool(row["instrumental"])
            job.update(self._metrics(row))
            since = job.pop("status_since")
            submitted = job.pop("submitted_at")
            identity = job.pop("ace_config")
            ace = job["engine"] == "ace_step"
            name = {"ace_step": "ACE-Step", "yue2": "YuE2", "runware": "Runware"}[job["engine"]]
            restore = RESTORE_CONFIGURATION if ace else f"Восстановите прежние настройки {name} для активной заявки."
            mismatch = not self._matches(job["engine"], identity) or self.engine_client is None
            if ace and job["status"] in {"running", "timed_out"} and submitted is not None:
                deadline = submitted + self.deadline
                if now >= deadline and row["error"] != RESTORE_CONFIGURATION:
                    # Keep the warning timely even during a pending network request.
                    job.update(status="timed_out", stage=TIMEOUT, error=TIMEOUT, progress=None)
                    since = deadline
            needs_generator = ace or job["status"] != "finishing"
            if mismatch and needs_generator and job["status"] in {"running", "timed_out", "finishing"}:
                job.update(stage=restore, error=restore, progress=None)
            job["last_response_seconds"] = None
            if ace and job["status"] in {"running", "timed_out", "finishing"} and since is not None and now - since > 30:
                if job["last_update"] is not None:
                    job["last_response_seconds"] = max(0, int(now - job["last_update"]))
            if job["status"] == "finishing":
                job["status"] = "running"
            job["position"] = None
            if job["status"] == "queued":
                if mismatch:
                    job["stage"] = "Ожидаем настройки " + name
                position = waiting.get(row["owner"], 0) + 1
                waiting[row["owner"]] = position
                job["position"] = position
            job["deletable"] = job["status"] in {"ready", "failed"}
            jobs.append(job)
        return jobs

    def _measure_stored_track(self, seq: int) -> None:
        with self._db() as db:
            missing = db.execute("SELECT engine FROM jobs WHERE seq=? AND status='ready' AND duration_seconds IS NULL",
                                 (seq,)).fetchone()
        if not missing:
            return
        seconds = self.measure(self._audio_path(seq, missing["engine"]))
        if seconds is not None:
            with self._db() as db:
                measured = db.execute("""UPDATE jobs SET duration_seconds=?
                                         WHERE seq=? AND status='ready' AND duration_seconds IS NULL
                                         RETURNING engine, runware_result""", (seconds, seq)).fetchone()
                if measured and measured["engine"] == "runware":
                    _record_runware_sample(db, seq, measured["runware_result"], seconds)

    async def history_detail(self, job_id: str, owner: str | None = "admin", *,
                             include_runware_cost: bool = False) -> dict | None:
        with self._db() as db:
            row = db.execute("""
                SELECT seq, engine, payload, brief, selection, clip, status, ready_at, status_since, submitted_at,
                       duration_seconds, usage, preparation_costs, instrumental, runware_result
                FROM jobs WHERE id=:id AND (owner=:owner OR :owner IS NULL) AND status != 'removed'
            """, {"id": job_id, "owner": owner}).fetchone()
        if row is None:
            return None
        detail = self._metrics(row)
        if row["status"] == "ready" and detail["duration_seconds"] is None:
            await asyncio.to_thread(self._measure_stored_track, row["seq"])
            with self._db() as db:
                current = db.execute("SELECT duration_seconds FROM jobs WHERE seq=? AND status='ready'",
                                     (row["seq"],)).fetchone()
            if current is None:
                return None
            detail["duration_seconds"] = current["duration_seconds"]
        cloud = row["engine"] == "runware"
        payload = _saved_json(row["payload"], list if cloud else dict)
        selection = _saved_json(row["selection"]) or {}
        yue = row["engine"] == "yue2"
        request = (payload or {}).get("request") if yue else payload
        if cloud and payload and isinstance(payload[0], dict):
            task = payload[0]
            request = task.get("settings")
            metadata = _saved_json(row["runware_result"]) or {}
            detail["runware"] = {"taskUUID": task.get("taskUUID")}
            for key in ("seed", "audioUUID"):
                if key in metadata:
                    detail["runware"][key] = metadata[key]
            if include_runware_cost and "cost" in metadata:
                detail["runware"]["cost"] = metadata["cost"]
        words = request.get("lyrics") if isinstance(request, dict) else None
        options = request.get("options") if yue and isinstance(request, dict) else None
        abc = options.get("abc") if isinstance(options, dict) else None
        path = self.tracks / f"{row['seq']}.abc"
        has_score = yue and row["status"] == "ready" and path.is_file()
        score = None
        if isinstance(abc, str) or has_score:
            score = await asyncio.to_thread(_history_score, abc if isinstance(abc, str) else None, path, selection)
        return {**detail, "brief": _saved_json(row["brief"]), "payload": payload, "has_reference": row["clip"] is not None,
                "engine": row["engine"], "lyrics": words if isinstance(words, str) else None,
                "has_score": has_score, "score_parameters": score, "reference_name": selection.get("reference_name"),
                "instrumental": bool(row["instrumental"])}

    @contextmanager
    def variant_source(self, job_id: str, owner: str = "admin"):
        """Open the clip under the job lock, then let deletes and generation proceed."""
        with ExitStack() as files:
            clip = None
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT request, brief, clip FROM jobs WHERE id=? AND owner=? AND status != 'removed'",
                                 (job_id, owner)).fetchone()
                if row is not None and row["clip"]:
                    try:
                        clip = files.enter_context((self.clips / row["clip"]).open("rb"))
                    except FileNotFoundError:
                        # A completed v1.0 job can retain only the name of its reference.
                        pass
                    except OSError as exc:
                        raise ValueError("Не удалось открыть сохранённый аудиореференс.") from exc
            if row is None:
                yield None
                return
            try:
                brief = EditableBrief.model_validate_json(row["brief"]).model_dump()
            except ValueError:
                raise ValueError("Не удалось восстановить поля утверждённого черновика.") from None
            yield row["request"], brief, clip, bool(row["clip"] and clip is None)

    def _audio_path(self, seq: int, engine: str):
        suffix = ".flac" if engine in {"yue2", "runware"} else ".mp3"
        return self.tracks / f"{seq}{suffix}"

    def _media(self, job_id, owner, *, score):
        with self._db() as db:
            row = db.execute("""SELECT seq, engine FROM jobs
                                WHERE id=:id AND (owner=:owner OR :owner IS NULL) AND status='ready'""",
                             {"id": job_id, "owner": owner}).fetchone()
        if not row or (score and row["engine"] != "yue2"):
            return None
        path = self.tracks / f"{row['seq']}.abc" if score else self._audio_path(row["seq"], row["engine"])
        return path if path.is_file() else None

    def media(self, job_id: str, owner: str | None = "admin") -> Path | None:
        return self._media(job_id, owner, score=False)

    def score(self, job_id: str, owner: str | None = "admin") -> Path | None:
        return self._media(job_id, owner, score=True)

    def withdraw(self, job_id: str, owner: str = "admin") -> None:
        self._remove(("queued",), job_id, owner)

    def delete(self, job_id: str, owner: str = "admin") -> None:
        self._remove(("ready", "failed"), job_id, owner)

    def clear_history(self, owner: str = "admin") -> None:
        self._remove(("ready", "failed"), None, owner)

    def _remove(self, statuses: tuple[str, ...], job_id: str | None, owner: str) -> None:
        filters = "owner=? AND status IN (" + ", ".join("?" for _ in statuses) + ")"
        params = [owner, *statuses]
        if job_id is not None:
            filters += " AND id=?"
            params.append(job_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(f"SELECT id, seq, engine, clip FROM jobs WHERE {filters}", params).fetchall()
            if not rows and job_id is not None:
                raise ValueError("Эту заявку уже нельзя удалить или снять с очереди.")
            # Keep only a tombstone so a delayed second approval cannot resubmit.
            db.execute(f"""
                UPDATE jobs SET status='removed', request='', brief='', stage='', remote_id=NULL,
                    audio_route=NULL, error=NULL, payload=NULL, usage=NULL, preparation_costs=NULL, selection=NULL,
                    runware_result=NULL, next_download=NULL, download_until=NULL, duration_seconds=NULL, clip=NULL, instrumental=0
                    WHERE {filters}
            """, params)
        for row in rows:
            self._delete_files(row)
        if job_id is None:
            logger.info("История очищена, удалено записей: %d", len(rows))
        else:
            event = "Заявка снята с очереди" if statuses == ("queued",) else "Запись удалена из истории"
            logger.info("job=%s %s", _job_id(rows[0]), event)

    def _delete_files(self, row: sqlite3.Row) -> None:
        self._audio_path(row["seq"], row["engine"]).unlink(missing_ok=True)
        if row["engine"] == "runware":
            (self.tracks / f"{row['seq']}.flac.partial").unlink(missing_ok=True)
        if row["engine"] == "yue2":
            (self.tracks / f"{row['seq']}.abc").unlink(missing_ok=True)
            self._clear_stage(row["seq"])
        if row["clip"]:
            (self.clips / row["clip"]).unlink(missing_ok=True)

    def _clear_stage(self, seq):
        for suffix in (".json", ".json.partial"):
            (self.staging / f"{seq}{suffix}").unlink(missing_ok=True)

    def _recover_files(self) -> None:
        # Files can outlive their SQL transaction if the process is killed.
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            live_clips = {r[0] for r in db.execute("""
                SELECT clip FROM jobs WHERE clip IS NOT NULL AND status != 'removed'
            """)}
            for clip in self.clips.iterdir():
                if clip.stem.isdecimal() and clip.name not in live_clips:
                    clip.unlink(missing_ok=True)
            for row in db.execute("SELECT seq, engine, clip FROM jobs WHERE status='removed'"):
                self._delete_files(row)
            for row in db.execute("SELECT seq, status FROM jobs WHERE engine='yue2'"):
                if row["status"] in {"ready", "failed"}:
                    self._clear_stage(row["seq"])
                    if row["status"] == "failed":
                        self._audio_path(row["seq"], "yue2").unlink(missing_ok=True)
                        (self.tracks / f"{row['seq']}.abc").unlink(missing_ok=True)
                elif row["status"] == "running":
                    received = (self.staging / f"{row['seq']}.json").is_file()
                    stage = "Сохраняем FLAC и партитуру" if received else YUE_UNCERTAIN
                    db.execute("UPDATE jobs SET status=?, stage=?, error=?, status_since=? WHERE seq=?",
                               ("finishing" if received else "uncertain", stage, None if received else stage,
                                self.now(), row["seq"]))
            self._plan_holds_slot(db)
        for directory in self.tracks.glob(".encoding-*"):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)
        for partial in self.tracks.glob("*.flac.partial"):
            if partial.name.partition(".")[0].isdecimal():
                partial.unlink(missing_ok=True)

    def active_configuration(self) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute(f"SELECT engine, ace_config FROM jobs WHERE status IN {ACTIVE}").fetchone()

    def _next(self, *, start_queued: bool = True) -> tuple[sqlite3.Row | None, bool]:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(f"SELECT * FROM jobs WHERE status IN {ACTIVE}").fetchone()
            if current:
                if current["ace_config"] is None and current["engine"] == self.engine_name and self.configuration_id:
                    db.execute("UPDATE jobs SET ace_config=? WHERE seq=?", (self.configuration_id, current["seq"]))
                return current, False
            if self._plan_holds_slot(db) or not start_queued:
                return None, False
            first = db.execute("SELECT seq, engine, ace_config FROM jobs WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if not first or not self._matches(first["engine"], first["ace_config"]):
                return None, False
            if self.can_submit is not None and not self.can_submit():
                return None, False
            # Commit the submission intent before sending a non-idempotent POST.
            now = self.now()
            stage = {"yue2": "Генерируем музыку в YuE2", "runware": "Генерируем музыку в Runware",
                     "ace_step": "Отправляем в ACE-Step"}[self.engine_name]
            row = db.execute("""
                UPDATE jobs SET status='running', stage=?, error=NULL, submitted_at=?, status_since=?, ace_config=?
                WHERE seq=? RETURNING *
            """, (stage, now, now, self.configuration_id, first["seq"])).fetchone()
            if row and self.account_exists and not self.account_exists(row["owner"]):
                # Deleting an account withdraws its waiting work even across a restart.
                db.execute("""UPDATE jobs SET status='failed', stage='Ошибка', submitted_at=NULL,
                              error='Учётная запись удалена до начала генерации.' WHERE seq=?""", (row["seq"],))
                logger.info("job=%s Снята заявка удалённой студии", _job_id(row))
                return None, False
            return row, row is not None

    def _wait_for_connection(self, row, detail: str):
        # A verified pre-send connection failure leaves this job first in FIFO. The health
        # gate will allow a fresh attempt when the selected generator responds again.
        self._update(row, status="queued", stage=detail, error=detail, submitted_at=None, progress=None)
        logger.warning("job=%s Генератор недоступен до отправки, заявка ждёт подключения", _job_id(row))

    def _update(self, row: sqlite3.Row, **values) -> None:
        if any(key in values and values[key] != row[key] for key in ("status", "stage", "progress")):
            values["status_since"] = time.time()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._db() as db:
            db.execute(f"UPDATE jobs SET {assignments} WHERE seq=?", (*values.values(), row["seq"]))
            if row["engine"] == "runware" and values.get("status") == "ready":
                _record_runware_sample(db, row["seq"], row["runware_result"], values["duration_seconds"])
        if "status" not in values and "stage" in values and values["stage"] != row["stage"]:
            level = logging.WARNING if values.get("error") else logging.INFO
            logger.log(level, "job=%s %s", _job_id(row), values["stage"])

    def _ended(self, row: sqlite3.Row, error: str | None = None, *, duration_seconds: float | None = None) -> None:
        now = time.time()
        self._update(row, status="failed" if error else "ready",
                     stage="Ошибка" if error else "Готово", progress=None if error else 100,
                     error=error, ready_at=None if error else now,
                     audio_route=row["audio_route"] if error and row["engine"] == "runware" else None, remote_id=None,
                     duration_seconds=duration_seconds)
        started = row["submitted_at"]
        timing = f" за {max(0, now - started):.1f} с" if started is not None else ""
        if error:
            logger.error("job=%s Заявка завершилась ошибкой%s. %s", _job_id(row), timing, error)
        else:
            format_name = self._audio_path(row["seq"], row["engine"]).suffix[1:].upper()
            logger.info("job=%s %s готов%s", _job_id(row), format_name, timing)

    async def _step(self):
        async with self.step_lock:
            row, fresh = self._next(start_queued=self.engine_client is not None)
            if row is None or row["status"] == "uncertain":
                return
            runner = self.engine
            if row["engine"] == "runware" and not fresh:
                # Only delivery or closing an interrupted POST remains. Neither needs the original key.
                if self.engine_name != "runware":
                    runner = RunwareGeneration(self, None)
            elif row["engine"] == "yue2" and row["status"] == "finishing":
                # The completed HTTP response is on disk; encoding requires no GPU or endpoint.
                if self.engine_name != "yue2":
                    runner = YueGeneration(self, None)
            elif self.engine_client is None or not self._matches(row["engine"], row["ace_config"]):
                return
            await runner.advance(row, fresh)

    async def run(self) -> None:
        # An overlapping application restart must not create two submitters.
        with (self.root / "queue.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(self.poll_interval)
            self._recover_files()
            with self._db() as db:
                active = db.execute(f"SELECT seq, id FROM jobs WHERE status IN {ACTIVE}").fetchone()
                if active:
                    logger.info("job=%s Возобновляем обработку сохранённой заявки", _job_id(active))
                missing_durations = [r[0] for r in db.execute(
                    "SELECT seq FROM jobs WHERE status='ready' AND duration_seconds IS NULL ORDER BY seq"
                )]
            # Fill older tracks newest first, one header between normal queue ticks.
            while True:
                await self._step()
                if missing_durations:
                    await asyncio.to_thread(self._measure_stored_track, missing_durations.pop())
                await asyncio.sleep(self.poll_interval)
