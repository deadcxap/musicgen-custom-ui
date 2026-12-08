import asyncio
import hashlib
import io
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.queue import Queue
from tests.fakes import FakeServices


def panel(directory, upstream):
    config = Settings(directory, "http://generator.test", "ace-test-token", "router-test-token",
                      "example/songwriter", "streamer", "test-password")
    return TestClient(create_app(config, transport=upstream.transport(), poll_interval=0.02),
                      follow_redirects=False)


def login(client):
    response = client.post("/login", data={"username": "streamer", "password": "test-password"})
    assert response.status_code == 303
    assert "httponly" in response.headers["set-cookie"].lower()


def draft(client, text):
    response = client.post("/api/drafts", json={"request": text})
    assert response.status_code == 201, response.text
    return response.json()


def reviewed_draft(client, key):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        drafts = client.get("/api/state").json()["drafts"]
        saved = next(item for item in drafts if item["id"] == key)
        if saved["review"] and saved["review"]["status"] == "clean":
            return saved
        time.sleep(0.01)
    pytest.fail(f"Draft {key} never finished lyric review")


def jobs_matching(client, condition):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        jobs = client.get("/api/state").json()["jobs"]
        if condition(jobs):
            return jobs
        time.sleep(0.01)
    pytest.fail(f"Queue did not reach expected state: {jobs}")


@pytest.mark.parametrize(("name", "mode", "code"), [
    ("panel.sqlite3", "rw", sqlite3.SQLITE_CANTOPEN),
    ("queue.sqlite3", "ro", sqlite3.SQLITE_READONLY),
])
def test_startup_reports_unwritable_storage(tmp_path, monkeypatch, name, mode, code):
    database = tmp_path / name
    if mode == "ro":
        database.touch()
    connect = sqlite3.connect

    def restricted_connect(path, **kwargs):
        if path == database:
            # Exercise SQLite open/write errors even when the tests run as root.
            return connect(f"{database.as_uri()}?mode={mode}", uri=True, **kwargs)
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", restricted_connect)
    with pytest.raises(sqlite3.OperationalError) as failure, panel(tmp_path, FakeServices()):
        pass
    assert failure.value.sqlite_errorcode & 0xff == code
    assert f"DATA_DIR={tmp_path}" in failure.value.__notes__[0]
    assert f"UID {os.geteuid()}" in failure.value.__notes__[0]


def test_corrupt_database_is_preserved_and_reported_as_corrupt(tmp_path):
    database = tmp_path / "panel.sqlite3"
    contents = b"This file is not a SQLite database."
    database.write_bytes(contents)
    with pytest.raises(sqlite3.DatabaseError) as failure, panel(tmp_path, FakeServices()):
        pass
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
    assert not getattr(failure.value, "__notes__", [])
    assert database.read_bytes() == contents


def test_robots_and_favicon_are_served_to_logged_out_users(tmp_path, upstream):
    with panel(tmp_path, upstream) as client:
        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert robots.headers["content-type"].startswith("text/plain")
        assert robots.text.splitlines() == ["User-agent: *", "Disallow: /", "Allow: /login$"]
        signed_out = client.get("/login")
        assert signed_out.headers["x-robots-tag"] == "noindex, nofollow"
        icon = client.get("/static/favicon.svg")
        assert icon.status_code == 200 and icon.headers["content-type"].startswith("image/svg+xml")
        assert 'href="/static/favicon.svg"' in signed_out.text
        assert client.get("/api/state").status_code == 401
        login(client)
        assert 'href="/static/favicon.svg"' in client.get("/").text


def test_pages_version_scripts_and_styles_by_their_served_content(tmp_path, upstream):
    with panel(tmp_path, upstream) as client:
        pages = [client.get("/login")]
        login(client)
        pages.extend([client.get("/"), client.get("/admin")])
        for page in pages:
            page.raise_for_status()
            urls = re.findall(r'(?:src|href)="(/static/[^"]+\.(?:js|css)[^"]*)"', page.text)
            assert urls
            for url in urls:
                asset = client.get(url)
                asset.raise_for_status()
                digest = hashlib.sha256(asset.content).hexdigest()[:16]
                assert url.endswith(f"?v={digest}"), url


def test_instrumental_drafts_preserve_hidden_words_and_respect_regeneration_mode(tmp_path):
    upstream = FakeServices()
    upstream.instrumental = True
    with panel(tmp_path, upstream) as client:
        login(client)
        song = draft(client, "Техно без слов")
        route = "/api/drafts/" + song["id"]
        assert song["brief"]["instrumental"] and song["brief"]["lyrics"] == ""
        vocal = {**song["brief"], "instrumental": False}
        assert client.put(route, json={"brief": vocal}).is_success
        assert client.post(route + "/approve", json={"brief": vocal}).status_code == 422
        regen = client.post(route + "/regenerate", json={"instrumental": False}).json()["brief"]
        assert not regen["instrumental"] and regen["lyrics"]
        hidden = {**regen, "instrumental": True, "lyrics": "My handwritten verse", "language": "en"}
        assert client.put(route, json={"brief": hidden}).is_success

    with panel(tmp_path, upstream) as client:
        login(client)
        assert client.get("/api/state").json()["drafts"][0]["brief"] == hidden
        # Existing clients send an empty POST and inherit the saved mode.
        regenerated = client.post(route + "/regenerate").json()["brief"]
        assert regenerated["instrumental"]
        assert (regenerated["lyrics"], regenerated["language"]) == (hidden["lyrics"], "en")
        assert not upstream.submissions


def test_model_recovery_draft_lifecycle_and_access(tmp_path, caplog, monkeypatch):
    log = logging.getLogger("uvicorn.error.panel.drafts")
    monkeypatch.setattr(log, "handlers", [caplog.handler])
    monkeypatch.setattr(log, "propagate", False)
    caplog.set_level(logging.INFO, logger=log.name)
    upstream = FakeServices()
    upstream.supported = False
    with panel(tmp_path, upstream) as client:
        assert client.get("/").headers["location"] == "/login"
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/history/any").status_code == 401
        assert client.get("/api/audio/any").status_code == 401
        assert client.post("/login", data={"username": "streamer", "password": "wrong"}).status_code == 401
        login(client)
        state = client.get("/api/state").json()
        assert "структурированных" in state["model_error"]
        assert client.post("/api/drafts", json={"request": "Песня"}).status_code == 400
        upstream.supported = True
        upstream.reject = True
        rejected = client.post("/api/drafts", json={"request": "Отклоняемая заявка"})
        assert rejected.status_code == 400 and "отклонён" in rejected.json()["detail"]
        assert not client.get("/api/state").json()["drafts"]
        upstream.reject = False
        song = draft(client, "Русская песня")
        route = "/api/drafts/" + song["id"]
        assert song["brief"]["language"] == "ru"
        edited = {**song["brief"], "lyrics": "[Verse]\nДругой куплет"}
        assert client.put(route, json={"brief": edited}).json()["brief"] == edited
        refreshed = client.post(route + "/regenerate").json()
        assert refreshed["id"] == song["id"] and refreshed["brief"]["lyrics"] != edited["lyrics"]
        events = [record.getMessage() for record in caplog.records if record.name == log.name]
        assert f"Создан черновик {song['id']}." in events
        assert f"Пересоздание черновика {song['id']} через OpenRouter." in events
        assert f"Черновик {song['id']} пересоздан." in events
        assert any("Создание черновика не удалось. Запрос отклонён." in event for event in events)
        for private in ("Русская песня", "Другой куплет", "[Verse]", "router-test-token", "test-password"):
            assert private not in "\n".join(events)
        assert client.get("/api/state").json()["model_error"] is None
        assert client.delete(route).is_success
        assert not upstream.submissions and upstream.drafts == 3
        update = {"sound": "off", "autoplay": True}
        assert client.put("/api/settings", json=update, headers={"Origin": "https://other.example"}).status_code == 403
        assert client.get("/api/state").json()["settings"] == {"sound": "chime", "autoplay": False}
        assert client.put("/api/settings", json=update).is_success
        for path in ("/", "/api/state"):
            page = client.get(path)
            assert page.is_success
            for secret in ("ace-test-token", "router-test-token", "test-password", "generator.test"):
                assert secret not in page.text
        token = client.cookies.get("ace_session")
        assert client.post("/logout").status_code == 303
        client.cookies.set("ace_session", token)
        assert client.get("/api/state").status_code == 401

    with panel(tmp_path, upstream) as restarted:
        login(restarted)
        state = restarted.get("/api/state").json()
        assert state["settings"] == {"sound": "off", "autoplay": True}
        assert state["drafts"] == [] and state["jobs"] == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the HTTP audio flow")
def test_approval_freezes_clip_fifo_and_history(tmp_path):
    upstream = FakeServices()
    upstream.held_tasks = {1, 2}
    with panel(tmp_path, upstream) as client:
        login(client)
        first = draft(client, "Первая песня")
        second = draft(client, "Вторая песня")
        first_route = f"/api/drafts/{first['id']}"
        reviewed_draft(client, first["id"])
        upstream.reject = True
        assert client.post(first_route + "/regenerate").status_code == 400
        upstream.reject = False
        assert client.post(first_route + "/regenerate").is_success
        reviewed_draft(client, first["id"])

        raw = io.BytesIO()
        with wave.open(raw, "wb") as audio:
            audio.setparams((1, 2, 48000, 0, "NONE", ""))
            audio.writeframes(b"\0\0" * 24000 + b"\x28\x01" * 24000)
        saved = client.post("/api/references", files={"file": ("ref.wav", raw.getvalue(), "audio/wav")},
                            data={"start": 0.5, "end": 1.0, "name": "Пресет"})
        assert saved.status_code == 201
        clip_id = saved.json()["id"]
        reference = client.get(f"/api/references/{clip_id}/audio").content
        with wave.open(io.BytesIO(reference), "rb") as audio:
            assert audio.getnframes() == 24000 and any(audio.readframes(5))

        url = first_route + "/approve"
        lyrics = "[Verse]\nУтверждённая строка\n\n[Chorus - anthemic]\n(Ла-ла)"
        edit = {"brief": {**first["brief"], "lyrics": lyrics, "bpm": 160, "time": "6", "duration": 210},
                "reference_id": clip_id, "usage": {"total_tokens": 1, "cost_usd": "0"}}
        assert not upstream.submissions
        assert client.post(url, json=edit).is_success
        assert client.post(url, json=edit).is_success
        assert client.post(f"/api/drafts/{second['id']}/approve", json={"brief": second["brief"]}).is_success
        jobs = jobs_matching(client, lambda jobs: len(jobs) == 2 and jobs[0]["progress"] is not None)
        assert jobs[0]["status"] == "running" and jobs[1]["status"] == "queued" and jobs[1]["position"] == 1
        assert jobs[0]["stage"] in {"Подготавливаем музыкальные параметры", "Создаём аудиокоды",
                                     "Генерируем музыку", "Декодируем аудио", "Подготавливаем файл"}
        assert client.get(f"/api/history/{first['id']}").json()["payload"]["lyrics"] == lyrics
        assert client.get(f"/api/history/{second['id']}").json()["payload"]["lyrics"] == second["brief"]["lyrics"]
        assert len(upstream.submissions) == 1
        submitted = upstream.submissions[0]
        assert submitted["reference_audio"] == reference
        assert submitted["bpm"] == "160" and submitted["time_signature"] == "6"
        assert submitted["audio_duration"] == "210"
        assert client.delete(f"/api/history/{first['id']}").status_code == 400
        upstream.held_tasks.remove(1)
        first_job, _ = jobs_matching(client, lambda jobs: jobs[0]["status"] == "ready" and jobs[1]["status"] == "running")
        # Three draft requests and two initial lyric checks for the generated texts.
        assert first_job["usage"] == {"total_tokens": 660, "cost_usd": "0.0038"}
        assert first_job["elapsed_seconds"] >= 0
        assert first_job["duration_seconds"] == pytest.approx(2, abs=0.1)
        assert "payload" not in first_job and lyrics not in str(first_job)
        detail_url = f"/api/history/{first['id']}"
        detail = client.get(detail_url).json()
        assert detail["payload"]["lyrics"] == lyrics
        assert detail["payload"]["prompt"] == submitted["prompt"]
        assert detail["payload"]["audio_duration"] == 210
        assert detail["has_reference"] is True
        assert detail["usage"] == first_job["usage"]
        assert "ace-test-token" not in str(detail) and "generator.test" not in str(detail)
        media = f"/api/audio/{first['id']}"
        full = client.get(media + "?download=true")
        assert full.status_code == 200 and full.headers["content-type"].startswith("audio/mpeg")
        assert "attachment" in full.headers["content-disposition"]
        part = client.get(media, headers={"Range": "bytes=0-63"})
        assert part.status_code == 206 and part.content == full.content[:64]
        drafts_before, jobs_before = upstream.drafts, len(upstream.submissions)
        copy = client.post(detail_url + "/variant")
        assert copy.status_code == 201
        variant = copy.json()
        assert variant["id"] != first["id"] and variant["request"] == first["request"]
        assert variant["brief"] == edit["brief"] and variant["missing_reference"] is False
        assert variant["usage"] == {"total_tokens": 0, "cost_usd": "0"}
        assert variant["review"]["status"] == "pending"
        assert (drafts_before, jobs_before) == (upstream.drafts, len(upstream.submissions))
        assert client.delete("/api/history").is_success
        assert client.post(detail_url + "/variant").status_code == 404
        assert client.get(f"/api/references/{variant['reference_id']}/audio").content == reference
        assert client.get(detail_url).status_code == 404
        assert client.get(media).status_code == 404 and not list(tmp_path.rglob("*.mp3"))
        jobs = client.get("/api/state").json()["jobs"]
        assert len(jobs) == 1 and jobs[0]["id"] == second["id"]
        upstream.held_tasks.remove(2)
        jobs_matching(client, lambda jobs: len(jobs) == 1 and jobs[0]["status"] == "ready")
        assert len(upstream.submissions) == 2
        assert "audio_duration" not in upstream.submissions[1]
        assert reviewed_draft(client, variant["id"]) == {
            **variant, "review": {"status": "clean", "findings": []},
            "usage": {"total_tokens": 30, "cost_usd": "0.0001"},
            "preparation_costs": {"text": "0", "reviews": "0.0001"},
        }
        assert len(client.get("/api/state").json()["drafts"]) == 1

    with panel(tmp_path, upstream) as restarted:
        media = f"/api/audio/{second['id']}"
        assert restarted.get(media, headers={"Range": "bytes=0-63"}).status_code == 401
        login(restarted)
        detail = restarted.get(f"/api/history/{second['id']}").json()
        assert "audio_duration" not in detail["payload"]
        assert detail["has_reference"] is False
        assert detail["usage"] == {"total_tokens": 230, "cost_usd": "0.0013"}
        assert restarted.get(f"/api/references/{variant['reference_id']}/audio").content == reference
        assert restarted.get(media).is_success
        assert restarted.delete(f"/api/history/{second['id']}").is_success
        assert restarted.get(media).status_code == 404
        assert not list(tmp_path.rglob("*.mp3"))


def test_failed_variants_preserve_or_report_the_original_reference(tmp_path, monkeypatch):
    upstream = FakeServices()
    upstream.held_tasks = {1}
    original = {"style": "garage rock", "lyrics": "[Verse]\nСтарый текст", "language": "ru",
                "bpm": 125, "time": "4", "duration": None}
    clip = tmp_path / "reference.wav"
    clip.write_bytes(b"immutable reference excerpt")
    queue = Queue(tmp_path, None)
    for key in ("current", "legacy"):
        queue.enqueue(key, "Песня", original, clip)
        row, _ = queue._next()
        queue._ended(row, "Ошибка генерации.")
    # A finished v1.0 job kept the clip name but dropped the bytes.
    (queue.clips / "2.wav").unlink()
    with panel(tmp_path, upstream) as client:
        login(client)
        legacy = client.post("/api/history/legacy/variant").json()
        reviewed_draft(client, legacy["id"])
        assert legacy["missing_reference"] and legacy["reference_id"] is None
        assert legacy["brief"]["instrumental"] is False
        copying = threading.Event()
        resume = threading.Event()
        copy_clip = client.app.state.refs.copy_approved_clip

        def hold_copy(source):
            copying.set()
            assert resume.wait(5)
            return copy_clip(source)

        monkeypatch.setattr(client.app.state.refs, "copy_approved_clip", hold_copy)
        # The queue lock must be released before copying a large WAV across mounts.
        with ThreadPoolExecutor(max_workers=1) as pool:
            copying_variant = pool.submit(client.post, "/api/history/current/variant")
            try:
                assert copying.wait(5)
                assert client.delete("/api/history").is_success
            finally:
                resume.set()
            response = copying_variant.result(timeout=5)
        assert response.status_code == 201
        variant = response.json()
        assert variant["reference_id"] and not variant["missing_reference"]
        assert not list(queue.clips.iterdir())
        draft_url = f"/api/drafts/{legacy['id']}"
        changed = {**legacy["brief"], "lyrics": "[Verse]\nНовый текст"}
        assert client.put(draft_url, json={"brief": changed}).json()["missing_reference"]
        data = {"brief": changed, "reference_id": variant["reference_id"]}
        assert not client.put(draft_url, json=data).json()["missing_reference"]
        assert not upstream.drafts and not upstream.submissions
        assert client.post(draft_url + "/approve", json=data).is_success
        jobs_matching(client, lambda jobs: jobs and jobs[0]["progress"] is not None)
        assert upstream.submissions[0]["reference_audio"] == clip.read_bytes()
        assert upstream.submissions[0]["lyrics"] == changed["lyrics"]
        assert client.get(f"/api/history/{legacy['id']}").json()["usage"] == {"total_tokens": 30, "cost_usd": "0.0001"}


async def test_approval_in_another_tab_includes_inflight_regeneration(tmp_path, monkeypatch):
    upstream = FakeServices()
    config = Settings(tmp_path, "http://ace.test", "test", "test", "example/songwriter", "admin", "demo")
    app = create_app(config, transport=upstream.transport())
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://panel.test"
    ) as client:
        await client.post("/login", data={"username": "admin", "password": "demo"})
        draft = (await client.post("/api/drafts", json={"request": "Две вкладки"})).json()
        path = "/api/drafts/" + draft["id"]
        started, release = asyncio.Event(), asyncio.Event()
        generate = app.state.llm.generate

        async def slow_completion(*args, **kwargs):
            started.set()
            await release.wait()
            return await generate(*args, **kwargs)

        monkeypatch.setattr(app.state.llm, "generate", slow_completion)
        async with asyncio.timeout(5):
            regeneration = asyncio.create_task(client.post(path + "/regenerate"))
            await started.wait()
            approval = asyncio.create_task(client.post(path + "/approve", json={"brief": draft["brief"]}))
            await asyncio.sleep(0)
            release.set()
            assert (await regeneration).is_success
            assert (await approval).is_success
        jobs = (await client.get("/api/state")).json()["jobs"]
        assert len(jobs) == 1 and jobs[0]["usage"] == {"total_tokens": 460, "cost_usd": "0.0026"}
        assert jobs[0]["costs"] == {"text": "0.0024", "reviews": "0.0002", "music": "0", "total": "0.0026"}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the HTTP audio flow")
def test_clearing_history_during_a_range_download(tmp_path, monkeypatch):
    with panel(tmp_path, FakeServices()) as client:
        login(client)
        song = draft(client, "Песня на память")
        key = song["id"]
        assert client.post(f"/api/drafts/{key}/approve", json={"brief": song["brief"]}).is_success
        jobs_matching(client, lambda jobs: jobs and jobs[0]["status"] == "ready")
        url = f"/api/audio/{key}"
        expected = client.get(url).content[:64]

        # Pause the transfer after the server has committed to its range response.
        headers_sent = threading.Event()
        resume = threading.Event()
        serve_file = FileResponse.__call__

        async def pause_after_headers(response, scope, receive, send):
            async def paused_send(message):
                await send(message)
                if message["type"] == "http.response.start":
                    headers_sent.set()
                    assert await asyncio.to_thread(resume.wait, 5)

            await serve_file(response, scope, receive, paused_send)

        monkeypatch.setattr(FileResponse, "__call__", pause_after_headers)
        with ThreadPoolExecutor(max_workers=1) as reader:
            download = reader.submit(client.get, url + "?download=true", headers={"Range": "bytes=0-63"})
            try:
                assert headers_sent.wait(5)
                assert client.delete("/api/history").is_success
                assert not list(tmp_path.rglob("*.mp3"))
                assert client.get(url).status_code == 404
            finally:
                resume.set()
            partial = download.result(timeout=5)
        assert partial.status_code == 206 and partial.content == expected
        assert "attachment" in partial.headers["content-disposition"]
