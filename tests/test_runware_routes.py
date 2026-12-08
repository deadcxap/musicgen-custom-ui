import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from tests.fakes import FakeServices, test_audio_flac as sample_flac


@pytest.mark.parametrize("admin_connection", [False, True])
async def test_cloud_draft_approval_history_and_download_use_studio_permissions(tmp_path, monkeypatch, admin_connection):
    router = FakeServices()
    prompts, submissions = [], []
    private_url = "https://am.runware.ai/audio/private-test-track.flac"
    audio_id = "86c34170-27d7-4e16-99b5-8080926661c7"
    cloud_url = "https://cloud.example.test/panel-api" if admin_connection else "https://api.runware.ai/v1"
    cloud_key = "admin-cloud-key" if admin_connection else "local-cloud-secret"
    cloud_model = "runware:ace-step@test" if admin_connection else "runware:ace-step@v1.5-xl-turbo"

    def upstream(request):
        if request.url.host == "openrouter.ai":
            if request.url.path.endswith("/chat/completions"):
                body = json.loads(request.content)
                if body["response_format"]["json_schema"]["name"] == "song_brief":
                    prompts.append(body["messages"][0]["content"])
            return router.handle(request)
        if str(request.url) == cloud_url:
            assert request.headers["Authorization"] == "Bearer " + cloud_key
            task, = json.loads(request.content)
            if task["taskType"] == "accountManagement":
                return httpx.Response(200, json={"data": [{**task, "balance": 0.9, "team": ["private roster"]}]})
            submissions.append(task)
            return httpx.Response(200, json={"data": [{"taskUUID": task["taskUUID"], "audioUUID": audio_id,
                                                       "audioURL": private_url, "seed": 0, "cost": 0.0012}]})
        assert str(request.url) == private_url and request.method == "GET"
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=sample_flac())

    config = Settings(tmp_path, "", "", "router-test", "example/songwriter", "admin", "local-admin",
                      runware_key="" if admin_connection else cloud_key, music_engine="runware")
    monkeypatch.setattr("app.queue_engines.RUNWARE_FIRST_DOWNLOAD", 0)
    app = create_app(config, transport=httpx.MockTransport(upstream), poll_interval=.02)
    server = httpx.ASGITransport(app=app)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=server, base_url="http://panel.test") as admin,
                httpx.AsyncClient(transport=server, base_url="http://panel.test") as artist,
                httpx.AsyncClient(transport=server, base_url="http://panel.test") as visitor):
        assert (await admin.post("/login", data={"username": "admin", "password": "local-admin"})).status_code == 303
        if admin_connection:
            saved = await admin.patch("/api/admin/settings", json={"changes": {
                "RUNWARE_API_KEY": cloud_key, "RUNWARE_API_URL": cloud_url, "RUNWARE_MODEL": cloud_model,
            }})
            saved.raise_for_status()
            assert saved.json()["fields"]["RUNWARE_API_KEY"] == {"source": "override", "value": None}
        for username, client in [("radio", artist), ("guest", visitor)]:
            login = {"username": username, "password": "artist-password"}
            (await admin.post("/api/admin/users", json=login)).raise_for_status()
            assert (await client.post("/login", data=login)).status_code == 303

        pricing = {"changes": {"COST_MULTIPLIER": "2,5"}}
        assert (await artist.patch("/api/admin/settings", json=pricing)).status_code == 403
        (await admin.patch("/api/admin/settings", json=pricing)).raise_for_status()
        draft = (await artist.post("/api/drafts", json={"request": "Песня про поезд"})).raise_for_status().json()
        assert draft["preparation_costs"] == {"text": "0.00300", "reviews": "0"}
        assert draft["usage"]["cost_usd"] == "0.00300"
        draft_path = "/api/drafts/" + draft["id"]
        updated = (await artist.post(draft_path + "/regenerate")).raise_for_status().json()
        assert updated["preparation_costs"]["text"] == "0.00600"
        assert len(prompts) == 2 and all("3000" in prompt and "Runware" in prompt for prompt in prompts)
        approval = {"expected_engine": "runware", "brief": updated["brief"]}
        invalid = {**approval, "brief": {**updated["brief"], "lyrics": "🎵" * 3001}}
        assert (await artist.post(draft_path + "/approve", json=invalid)).status_code == 400
        assert (await artist.post(draft_path + "/approve", json={**approval, "reference_id": "clip"})).status_code == 422
        assert (await artist.post(draft_path + "/approve", json={**approval, "expected_engine": "yue2"})).status_code == 409
        assert not submissions
        (await artist.post(draft_path + "/approve", json=approval)).raise_for_status()
        # A browser can repeat the approval when its connection is interrupted.
        (await artist.post(draft_path + "/approve", json=approval)).raise_for_status()
        async with asyncio.timeout(6):
            while True:
                listing = (await artist.get("/api/state")).raise_for_status()
                if listing.json()["jobs"][0]["status"] == "ready":
                    break
                await asyncio.sleep(.02)
        task, = submissions
        assert task["model"] == cloud_model
        history = "/api/history/" + draft["id"]
        reviews = Decimal("0.0001") * len(router.reviews)
        costs = {"text": "0.0024", "reviews": str(reviews), "music": "0.0012", "total": str(Decimal("0.0036") + reviews)}
        for client in (artist, admin):
            entry = (await client.get(history)).raise_for_status()
            detail = entry.json()
            assert detail["engine"] == "runware" and detail["payload"] == [task]
            assert detail["lyrics"] == updated["brief"]["lyrics"] and detail["duration_seconds"] > 0
            multiplier = Decimal("1" if client is admin else "2.5")
            expected = {kind: str(Decimal(amount) * multiplier) for kind, amount in costs.items()}
            assert detail["costs"] == expected
            assert Decimal(detail["usage"]["cost_usd"]) == (Decimal("0.0024") + reviews) * multiplier
            metadata = {"taskUUID": task["taskUUID"], "audioUUID": audio_id, "seed": 0}
            if client is admin:
                metadata["cost"] = 0.0012
            assert detail["runware"] == metadata
            listing = (await client.get("/api/state")).raise_for_status()
            [track] = listing.json()["history" if client is admin else "jobs"]
            assert track["costs"] == expected
            assert track["usage"] == detail["usage"]
            for response in (entry, listing):
                assert private_url not in response.text and cloud_key not in response.text
            audio = await client.get("/api/audio/" + draft["id"], headers={"Range": "bytes=0-3"})
            assert (audio.status_code, audio.headers["content-type"], audio.content) == (206, "audio/flac", b"fLaC")
            assert (await client.get(history + "/score")).status_code == 404
        assert (await visitor.get(history)).status_code == 404
        assert (await visitor.get("/api/audio/" + draft["id"])).status_code == 404
        (await admin.patch("/api/admin/settings", json={"changes": {"COST_MULTIPLIER": "0"}})).raise_for_status()
        assert (await artist.get(history)).json()["costs"] == dict.fromkeys(costs, "0")
        assert (await admin.get(history)).json()["costs"] == costs
        (await artist.delete(history)).raise_for_status()
        assert (await admin.get(history)).status_code == 404
        balance = await admin.get("/api/admin/balances", params={"service": "runware"})
        report = balance.raise_for_status().json()
        assert "private roster" not in balance.text and report["remaining_usd"] == 0.9
        assert report["statistics"]["tracks"] == 1
        assert report["statistics"]["cost_per_minute_usd"] == pytest.approx(0.0012 * 60 / 2)
        assert report["estimated_minutes"] == pytest.approx(25)
