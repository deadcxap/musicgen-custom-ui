import asyncio
import json
import logging
from contextlib import suppress
from types import SimpleNamespace

import httpx
import pytest

import app.queue as queue_module
from app.clients.ace_step import AceError, AceStep, JobUpdate, SubmissionUncertain, generation_payload
from app.queue import Queue


BRIEF = {"style": "groove metal", "lyrics": "[Verse]\nКот уже проснулся", "time": "4",
         "bpm": 115, "duration": 60, "language": "ru"}


class Generator:
    def __init__(self):
        self.submissions = []
        self.updates = {}
        self.is_idle = False
        self.submit_error = None

    async def submit_payload(self, payload, clip):
        self.submissions.append((payload, clip.read_bytes() if clip else None))
        if self.submit_error:
            raise self.submit_error
        return str(len(self.submissions))

    async def query(self, task_id):
        return self.updates.get(task_id, JobUpdate(0, "Создаём аудиокоды", 50))

    async def idle(self):
        return self.is_idle

    async def save_audio(self, route, dest):
        dest.write_bytes(route.encode())


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_logs_show_job_transitions_once_without_request_or_file_data(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(queue_module.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(queue_module.logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=queue_module.logger.name)
    now = 1000
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    key = "a" * 32
    queue.enqueue(key, "PRIVATE_REQUEST", BRIEF)
    queue.enqueue(key, "PRIVATE_REQUEST", BRIEF)
    await queue._step()
    await queue._step()
    generator.updates["1"] = JobUpdate(0, "Создаём аудиокоды", 59)
    await queue._step()
    now += 185
    await queue._step()
    await queue._step()
    generator.updates["1"] = JobUpdate(1, file="/v1/audio?path=PRIVATE_PATH")
    await queue._step()
    await queue._step()
    queue.delete(key)

    records = [r for r in caplog.records if r.name == queue_module.logger.name]
    assert [r.getMessage() for r in records] == [f"job={key} {event}" for event in [
        "Заявка добавлена в очередь", "Отправляем заявку в ACE-Step", "Задание принято",
        "Создаём аудиокоды", "Истекло время ожидания ACE-Step (180.0 с), очередь ждёт",
        "ACE-Step закончил генерацию, подготавливаем MP3", "MP3 готов за 185.0 с",
        "Запись удалена из истории",
    ]]
    assert [r.levelname for r in records].count("WARNING") == 1


async def test_fifo_duplicate_approval_snapshot_and_restart(tmp_path):
    generator = Generator()
    queue = Queue(tmp_path, generator, poll_interval=0.01)
    reference = tmp_path / "preset.wav"
    reference.write_bytes(b"approved excerpt")
    usage = {"total_tokens": 448, "cost_usd": 0.0023}
    queue.enqueue("one", "Первая", BRIEF, reference, usage=usage)
    queue.enqueue("one", "Повтор", BRIEF, None)
    queue.enqueue("two", "Вторая", BRIEF, None)
    reference.write_bytes(b"another excerpt")
    pending = await queue.history_detail("one")
    assert pending["payload"] == generation_payload(BRIEF)
    assert pending["costs"] == {"text": None, "reviews": None, "music": "0", "total": "0.0023"}
    assert pending["has_reference"] and pending["elapsed_seconds"] is None
    assert [job["position"] for job in queue.state()] == [1, 2]
    worker = asyncio.create_task(queue.run())
    try:
        await wait_until(lambda: queue.state()[0]["progress"] == 50)
        assert len(generator.submissions) == 1
        assert queue.state()[0]["stage"] == "Создаём аудиокоды"
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    resumed = Queue(tmp_path, generator, poll_interval=0.01)
    generator.updates["1"] = JobUpdate(1, file="/v1/audio?path=one")
    generator.updates["2"] = JobUpdate(1, file="/v1/audio?path=two")
    worker = asyncio.create_task(resumed.run())
    try:
        await wait_until(lambda: all(job["status"] == "ready" for job in resumed.state()))
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    expected = generation_payload(BRIEF)
    assert generator.submissions == [(expected, b"approved excerpt"), (expected, None)]
    detail = await resumed.history_detail("one")
    assert detail["payload"] == expected and detail["has_reference"]
    assert detail["elapsed_seconds"] >= 0 and detail["duration_seconds"] is None  # Mock files contain no MP3.
    assert detail["usage"] == resumed.state()[0]["usage"] == usage
    assert detail["costs"] == resumed.state()[0]["costs"] == pending["costs"]
    assert not (await resumed.history_detail("two"))["has_reference"]
    assert "payload" not in resumed.state()[0]
    assert resumed.media("one").read_bytes() == b"/v1/audio?path=one"
    assert resumed.media("two").read_bytes() == b"/v1/audio?path=two"
    first_path = resumed.media("one")
    resumed.delete("one")
    assert await resumed.history_detail("one") is None
    with resumed._db() as db:
        tombstone = db.execute("SELECT payload,usage,clip FROM jobs WHERE id='one'").fetchone()
    assert tuple(tombstone) == (None, None, None)
    assert not first_path.exists()
    resumed.enqueue("one", "Запоздалый повтор", BRIEF, None)
    resumed.enqueue("three", "На потом", BRIEF, None)
    resumed.clear_history()
    assert [job["id"] for job in resumed.state()] == ["three"]
    resumed.withdraw("three")
    assert resumed.state() == []
    assert not list(resumed.clips.iterdir())


async def test_timeout_holds_slot_until_idle(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF, None)
    queue.enqueue("b", "Вторая", BRIEF, None)
    now += 300  # Time waiting in the queue must not count.
    await queue._step()
    await queue._step()
    assert queue.state()[0]["status"] == "running"
    now += 181
    await queue._step()
    assert [job["status"] for job in queue.state()] == ["timed_out", "queued"]
    assert "Проверьте ACE-Step" in queue.state()[0]["error"]
    with pytest.raises(ValueError):
        queue.delete("a")
    queue.clear_history()
    assert len(queue.state()) == 2
    generator.is_idle = True
    await queue._step()
    now += 3
    await queue._step()
    await queue._step()
    assert [job["status"] for job in queue.state()] == ["failed", "running"]
    assert (await queue.history_detail("a"))["elapsed_seconds"] == 184
    assert len(generator.submissions) == 2


async def test_ready_track_is_recovered_after_panel_misses_the_deadline(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF)
    queue.enqueue("b", "Вторая", BRIEF)
    await queue._step()
    generator.updates["1"] = JobUpdate(1, file="/v1/audio?path=finished.flac")
    # ACE-Step finished while the panel was offline. Its next poll arrives late.
    now += 240
    resumed = Queue(tmp_path, generator)
    await resumed._step()
    assert [job["status"] for job in resumed.state()] == ["running", "queued"]
    assert resumed.state()[0]["stage"] == "Подготавливаем файл"
    await resumed._step()
    assert resumed.media("a").read_bytes() == b"/v1/audio?path=finished.flac"
    assert resumed.state()[0]["error"] is None
    assert (await resumed.history_detail("a"))["elapsed_seconds"] == 240
    assert len(generator.submissions) == 1
    await resumed._step()
    assert [job["status"] for job in resumed.state()] == ["ready", "running"]
    assert len(generator.submissions) == 2


async def test_timeout_is_visible_while_a_result_request_is_pending(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    polling = asyncio.Event()
    reply = asyncio.Event()

    class SlowGenerator(Generator):
        async def query(self, task_id):
            polling.set()
            await reply.wait()
            return JobUpdate(1, file="/v1/audio?path=late.flac")

    generator = SlowGenerator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF)
    queue.enqueue("b", "Вторая", BRIEF)
    await queue._step()
    now += 179
    worker = asyncio.create_task(queue._step())
    await polling.wait()
    try:
        assert queue.state()[0]["status"] == "running"
        now += 1
        first, second = queue.state()
        assert first["status"] == "timed_out" and "Проверьте ACE-Step" in first["error"]
        assert second["status"] == "queued" and len(generator.submissions) == 1
    finally:
        reply.set()
        await worker
    await queue._step()
    assert queue.state()[0]["status"] == "ready"


async def test_expired_ace_cache_entry_cannot_release_a_busy_generator(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    submissions = []
    running = 1

    def server(request):
        if request.url.path == "/release_task":
            submissions.append(request)
            return httpx.Response(200, json={"data": {"task_id": str(len(submissions))}})
        if request.url.path == "/v1/stats":
            data = {"jobs": {"queued": 0, "running": running}, "queue_size": 0}
        else:
            assert request.url.path == "/query_result"
            task_id = json.loads(request.content)["task_id_list"][0]
            # ACE's cache expiry changes the outer status without stopping its worker.
            cached = {"status": 2, "stage": "failed"}
            if task_id == "1":
                cached = {"create_time": 1_000, "status": 0, "stage": "Generating music", "progress": 0.7}
            data = [{"task_id": task_id, "result": json.dumps([cached]), "status": 2}]
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        queue = Queue(tmp_path, AceStep(http, "http://ace.test", "test"))
        queue.enqueue("a", "Первая", BRIEF)
        queue.enqueue("b", "Вторая", BRIEF)
        await queue._step()
        now += 3601
        await queue._step()
        await queue._step()
        assert [job["status"] for job in queue.state()] == ["timed_out", "queued"]
        assert len(submissions) == 1
        running = 0
        await queue._step()
        now += 3
        await queue._step()
        await queue._step()
        assert [job["status"] for job in queue.state()] == ["failed", "running"]
        assert len(submissions) == 2
        await queue._step()
        assert queue.state()[1]["status"] == "failed"
        assert "ошибке генерации" in queue.state()[1]["error"]


async def test_last_response_visible_only_when_displayed_status_stalls(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("song", "Песня", BRIEF)
    await queue._step()
    await queue._step()
    now += 30
    await queue._step()  # The same stage and percentage still count as a response.
    assert queue.state()[0]["last_response_seconds"] is None
    now += 7
    resumed = Queue(tmp_path, generator)
    assert resumed.state()[0]["last_response_seconds"] == 7
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] == 0
    generator.updates["1"] = JobUpdate(0, "Создаём аудиокоды", 51)
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] is None
    now += 31
    generator.updates["1"] = JobUpdate(0, "Генерируем музыку", 51)
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] is None


async def test_running_job_from_older_database_keeps_last_contact(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("song", "Песня", BRIEF)
    await queue._step()
    await queue._step()
    with queue._db() as db:
        db.execute("ALTER TABLE jobs DROP COLUMN status_since")
    now += 42
    migrated = Queue(tmp_path, generator)
    assert migrated.state()[0]["last_response_seconds"] == 42
    await migrated._step()
    assert migrated.state()[0]["last_response_seconds"] == 0
    assert len(generator.submissions) == 1


async def test_legacy_history_migrates_and_measures_saved_tracks_once(tmp_path, monkeypatch):
    generator = Generator()
    queue = Queue(tmp_path, generator)
    for key in ("removed", "old", "newer", "damaged"):
        queue.enqueue(key, key, BRIEF)
    queue.withdraw("removed")
    with queue._db() as db:
        db.execute("UPDATE jobs SET status='ready', submitted_at=100, ready_at=137 WHERE id IN ('old','newer')")
        db.execute("UPDATE jobs SET brief='broken json' WHERE id='damaged'")
        for column in ("payload", "usage", "duration_seconds", "engine", "selection"):
            db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")

    measured = []
    def measure(path):
        measured.append(path.name)
        return 97.2
    monkeypatch.setattr(queue_module, "_mp3_seconds", measure)
    migrated = Queue(tmp_path, generator, poll_interval=0.01)
    worker = asyncio.create_task(migrated.run())
    try:
        await wait_until(lambda: migrated.state()[0]["duration_seconds"] is not None)
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    assert measured == ["3.mp3", "2.mp3"]
    restarted = Queue(tmp_path, generator)
    detail = await restarted.history_detail("old")
    assert detail == {"brief": BRIEF, "payload": generation_payload(BRIEF), "has_reference": False,
                      "reference_name": None, "instrumental": False, "score_parameters": None,
                      "engine": "ace_step", "lyrics": BRIEF["lyrics"], "has_score": False,
                      "elapsed_seconds": 37, "duration_seconds": 97.2, "usage": None,
                      "costs": {"text": None, "reviews": None, "music": "0", "total": None}}
    assert measured == ["3.mp3", "2.mp3"]
    assert restarted.state()[-1]["status"] == "failed" and generator.submissions == []
    damaged = await restarted.history_detail("damaged")
    assert damaged["payload"] is None and damaged["brief"] is None
    assert await restarted.history_detail("removed") is None


def test_variant_opens_legacy_draft_with_only_section_tags(tmp_path):
    queue = Queue(tmp_path, Generator())
    queue.enqueue("legacy", "Без слов", BRIEF)
    legacy = {**BRIEF, "lyrics": "[Instrumental]"}
    with queue._db() as db:
        db.execute("UPDATE jobs SET status='ready', brief=? WHERE id='legacy'", (json.dumps(legacy),))
    with queue.variant_source("legacy") as (_, brief, _, _):
        assert brief["lyrics"] == "[Instrumental]"
        assert brief["instrumental"] is False


async def test_uncertain_ack_is_not_retried_and_unreachable_is_visible(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    generator.submit_error = SubmissionUncertain("Неизвестен результат отправки.")
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF, None)
    await queue._step()
    queue = Queue(tmp_path, generator)
    await queue._step()
    assert len(generator.submissions) == 1
    generator.is_idle = True
    await queue._step()
    now += 3
    await queue._step()
    assert queue.state()[0]["status"] == "failed"
    generator.submit_error = AceError("Нет связи с ACE-Step.")
    queue.enqueue("b", "Вторая", BRIEF, None)
    await queue._step()
    assert queue.state()[1]["error"] == "Нет связи с ACE-Step."


async def test_unanswered_submission_reaches_reconciliation_without_a_second_post(tmp_path):
    class MissingAck(Generator):
        async def submit_payload(self, payload, clip):
            self.submissions.append(payload)
            await asyncio.Event().wait()

    generator = MissingAck()
    queue = Queue(tmp_path, generator, deadline=0.02)
    queue.enqueue("a", "Первая", BRIEF)
    queue.enqueue("b", "Вторая", BRIEF)
    async with asyncio.timeout(1):
        await queue._step()
    assert [job["status"] for job in queue.state()] == ["timed_out", "queued"]
    await queue._step()
    assert len(generator.submissions) == 1
