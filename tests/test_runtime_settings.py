import asyncio
import logging
import stat
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.config import RUNWARE_API_URL, RUNWARE_MODEL, Settings
from app.clients.openrouter import BASE_URL
from app.health import Health, ServiceClient
from app.main import create_app
from app.queue import RESTORE_CONFIGURATION
from app.runtime_settings import RuntimeProxyHeaders
from tests.fakes import FakeServices
from tests.test_queue import BRIEF


def settings(directory):
    return Settings(directory, "", "", "", "", "admin", "local-test-password")


async def test_runware_health_uses_only_local_configuration_and_persists_selection(tmp_path, monkeypatch):
    seen = []

    def handle(request):
        seen.append((request.method, request.url.host))
        return httpx.Response(503, headers={"Retry-After": "1000"})

    monkeypatch.setenv("RUNWARE_API_KEY", "local-cloud-secret")
    monkeypatch.delenv("RUNWARE_API_URL", raising=False)
    monkeypatch.delenv("RUNWARE_MODEL", raising=False)
    external = Settings.from_env()
    assert external.runware_key == "local-cloud-secret" and external.runware_key not in repr(external)
    config = replace(settings(tmp_path), ace_url="http://ace.test", ace_key="ace-test", yue_url="http://yue.test",
                     runware_key=external.runware_key, runware_url=external.runware_url,
                     runware_model=external.runware_model)
    app = create_app(config, transport=httpx.MockTransport(handle), poll_interval=60)
    async with app.router.lifespan_context(app):
        state = app.state
        await state.runtime.update({"MUSIC_ENGINE": "runware"})
        cloud = state.queue.engine_client
        assert (cloud.url, cloud.model) == (RUNWARE_API_URL, RUNWARE_MODEL)
        fields = state.runtime.snapshot()
        assert fields["RUNWARE_API_KEY"] == {"source": "external", "value": None}
        assert fields["RUNWARE_API_URL"] == {"source": "default", "value": RUNWARE_API_URL}
        assert fields["RUNWARE_MODEL"] == {"source": "default", "value": RUNWARE_MODEL}
        assert "local-cloud-secret" not in str(state.runtime.snapshot())
        assert await state.health.generation_available() and state.health.can_submit()
        assert "ace" not in state.health.probes
        assert state.health.snapshot()["services"]["ace"]["detail"] == "Ключ задан"
        assert seen == []
        await cloud.http.get("https://am.runware.ai/test", extensions={"runware": True})
        await state.runtime.require_engine("runware")
        status = state.health.snapshot()["services"]["ace"]
        assert status["status"] == "green" and status["failures"] == 0 and status["last_success"] is None
        assert seen == [("GET", "am.runware.ai")]

        state.queue.enqueue("song", "Cloud music", BRIEF)
        with pytest.raises(HTTPException) as rejection:
            await state.runtime.update({"MUSIC_ENGINE": "yue2"})
        assert rejection.value.status_code == 409
        state.queue.withdraw("song")
        await state.runtime.update({"ACE_API_URL": "http://new-ace.test"})
        assert state.queue.engine_client is cloud and "ace" not in state.health.probes

    app = create_app(replace(config, runware_key=""), transport=httpx.MockTransport(handle))
    async with app.router.lifespan_context(app):
        state = app.state
        assert state.queue.engine_name == "runware"
        assert state.health.snapshot()["services"]["ace"]["status"] == "red"
        with pytest.raises(HTTPException, match="RUNWARE_API_KEY") as missing_key:
            await state.runtime.require_engine("runware")
        assert missing_key.value.status_code == 503
        assert seen == [("GET", "am.runware.ai")]


async def test_runtime_overrides_persist_without_disclosing_keys_and_reset_to_external(tmp_path):
    config = replace(settings(tmp_path), model="external/model", cost_multiplier="1.25")
    upstream = FakeServices()
    requests = []

    def handle(request):
        requests.append(request)
        return upstream.handle(request)

    def application():
        return create_app(config, transport=httpx.MockTransport(handle))

    app = application()
    async with app.router.lifespan_context(app):
        state = app.state
        initial = state.runtime.snapshot()
        assert initial["OPENROUTER_MODEL"] == {"source": "external", "value": None}
        assert initial["OPENROUTER_REASONING_EFFORT"] == {"source": "default", "value": "low"}
        assert initial["OPENROUTER_API_KEY"] == {"source": "unset", "value": None}
        assert state.runtime.values["COST_MULTIPLIER"] == "1.25"
        assert state.health.snapshot()["status"] == "red"
        assert not requests

        for invalid in ("-1", "NaN", "Infinity", "1e309", "2,5,0"):
            with pytest.raises(ValueError, match="множитель стоимости"):
                await state.runtime.update({"COST_MULTIPLIER": invalid})
        assert state.runtime.values["COST_MULTIPLIER"] == "1.25"
        updates = {"ACE_API_URL": "http://ace.test/", "ACE_API_KEY": "saved-ace-secret",
                   "OPENROUTER_API_KEY": "saved-router-secret", "OPENROUTER_MODEL": "changed/model",
                   "COST_MULTIPLIER": "2,50"}
        await state.runtime.update(updates)
        await state.ensure_model()
        assert requests[-1].url.path.endswith("/models/changed/model/endpoints")
        assert requests[-1].headers["Authorization"] == "Bearer saved-router-secret"
        await state.health.probes["ace"]()
        assert requests[-1].url.host == "ace.test"
        assert requests[-1].headers["Authorization"] == "Bearer saved-ace-secret"
        for key in ("ACE_API_KEY", "OPENROUTER_API_KEY"):
            assert state.runtime.snapshot()[key] == {"source": "override", "value": None}
        with state.store.connect() as db:
            for name, value in db.execute("SELECT name,value FROM global_override"):
                if name in {"ACE_API_KEY", "OPENROUTER_API_KEY"}:
                    assert value != updates[name]
        assert stat.S_IMODE((tmp_path / ".private/settings.key").stat().st_mode) == 0o600

    app = application()
    async with app.router.lifespan_context(app):
        state = app.state
        assert state.model_error is None
        assert requests[-1].headers["Authorization"] == "Bearer saved-router-secret"
        assert state.runtime.snapshot()["COST_MULTIPLIER"] == {"source": "override", "value": "2.50"}
        await state.runtime.update({"OPENROUTER_MODEL": None, "COST_MULTIPLIER": None})
        assert state.runtime.values["COST_MULTIPLIER"] == "1.25"
        await state.ensure_model()
        assert requests[-1].url.path.endswith("/models/external/model/endpoints")
        assert state.runtime.snapshot()["OPENROUTER_MODEL"] == initial["OPENROUTER_MODEL"]
        await state.runtime.update({"OPENROUTER_API_KEY": None})
        assert state.llm is None and state.health.services["openrouter"].status() == "red"


async def test_atomic_save_and_live_proxy_trust(tmp_path):
    app = create_app(settings(tmp_path), transport=FakeServices().transport())
    probe_app = FastAPI()

    @probe_app.get("/peer")
    async def peer(request: Request):
        return [request.client.host, request.url.scheme]

    async with app.router.lifespan_context(app):
        state = app.state
        runtime = state.runtime
        logger = logging.getLogger("uvicorn.access")
        initial_log_level = logger.level

        def broken(db):
            db.execute("INSERT INTO global_override VALUES ('test-rollback','pending')")
            raise ValueError("unsaved")

        with pytest.raises(ValueError, match="unsaved"):
            await runtime.update({"OPENROUTER_REASONING_EFFORT": "high"}, persist=broken)
        assert runtime.snapshot()["OPENROUTER_REASONING_EFFORT"]["value"] == "low"
        with state.store.connect() as db:
            assert db.execute("SELECT count(*) FROM global_override").fetchone()[0] == 0

        with pytest.raises(ValueError):
            await runtime.update({"FORWARDED_ALLOW_IPS": "*", "UVICORN_LOG_LEVEL": "debug"})
        assert logger.level == initial_log_level

        target = RuntimeProxyHeaders(probe_app, state)
        headers = {"x-forwarded-for": "203.0.113.1", "x-forwarded-proto": "https"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=target, client=("192.0.2.3", 1234)),
                                     base_url="http://panel.test") as client:
            assert (await client.get("/peer", headers=headers)).json() == ["192.0.2.3", "http"]
            await runtime.update({"FORWARDED_ALLOW_IPS": "192.0.2.0/24", "UVICORN_LOG_LEVEL": "debug"})
            assert (await client.get("/peer", headers=headers)).json() == ["203.0.113.1", "https"]
            assert logger.level == logging.DEBUG
            await runtime.update({"FORWARDED_ALLOW_IPS": None, "UVICORN_LOG_LEVEL": None})
            assert (await client.get("/peer", headers=headers)).json() == ["192.0.2.3", "http"]
            assert logger.level == initial_log_level


async def test_running_generation_pins_its_ace_target_across_updates_and_restart(tmp_path):
    config = replace(settings(tmp_path), ace_url="http://first.test", ace_key="generator")
    upstream = FakeServices()
    seen = []

    def handle(request):
        seen.append((request.url.host, request.url.path))
        if request.url.path == "/query_result":
            assert request.headers["Authorization"] == "Bearer rotated"
        return upstream.handle(request)

    app = create_app(config, transport=httpx.MockTransport(handle), poll_interval=60)
    async with app.router.lifespan_context(app):
        queue = app.state.queue
        await asyncio.sleep(0)
        assert await app.state.health.generation_available()
        queue.enqueue("song", "a song", BRIEF)
        await queue._step()
        assert seen == [("first.test", "/v1/stats"), ("first.test", "/release_task")]
        with pytest.raises(HTTPException) as rejection:
            await app.state.runtime.update({"ACE_API_URL": "http://second.test"})
        assert rejection.value.status_code == 409
        assert app.state.runtime.snapshot()["ACE_API_URL"]["source"] == "external"
        await app.state.runtime.update({"ACE_API_KEY": "rotated"})
        await queue._step()
        assert seen[-1] == ("first.test", "/query_result")

    app = create_app(replace(config, ace_url="http://second.test"), transport=httpx.MockTransport(handle), poll_interval=60)
    async with app.router.lifespan_context(app):
        queue = app.state.queue
        await queue._step()
        assert queue.state()[0]["error"] == RESTORE_CONFIGURATION
        assert seen == [("first.test", "/v1/stats"), ("first.test", "/release_task"), ("first.test", "/query_result")]
        await app.state.runtime.update({"ACE_API_URL": "http://first.test"})
        await queue._step()
        assert seen[-1] == ("first.test", "/query_result")
        assert len(upstream.submissions) == 1


async def test_old_draft_responses_do_not_change_health_after_key_rotation():
    health = Health()
    started, release = asyncio.Event(), asyncio.Event()

    async def handle(request):
        started.set()
        await release.wait()
        return httpx.Response(429, headers={"Retry-After": "1000"})

    async with ServiceClient(health, transport=httpx.MockTransport(handle)) as http:
        async def old_draft():
            with health.drafting():
                await http.post(BASE_URL + "/chat/completions")
                await http.post(BASE_URL + "/chat/completions")

        pending = asyncio.create_task(old_draft())
        await started.wait()
        health.configure("openrouter", lambda: asyncio.sleep(0), "unconfigured")
        release.set()
        await pending
        current = health.services["openrouter"]
        assert current.failures == 0 and current.retry_after == 0 and current.last_check is None
