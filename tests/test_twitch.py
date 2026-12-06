import asyncio
import hmac
import json
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx

from app.clients.twitch import REDEMPTIONS, REWARDS, SCOPE, SUBSCRIPTIONS
from app.main import create_app
from app.sources import TWITCH_CALLBACK, TWITCH_EVENTS
from app.sources.twitch import REDEMPTION_ADD, REDEMPTION_UPDATE


ROOT = "/api/integrations/twitch"
ORIGIN = "https://panel.test"
REWARD = {"title": "Песня для эфира", "prompt": "Введите описание", "cost": 250,
          "background_color": "#8844ff", "enabled": True, "paused": False,
          "cooldown": 180, "max_per_stream": 4, "max_per_user": 2}


class MockTwitch:
    def __init__(self, generation):
        self.generation = generation
        self.client_id = "test-client"
        self.client_secret = "fake-twitch-app-secret"
        self.channel = "1234"
        self.login = "local_channel"
        self.reward = None
        self.reward_creations = 0
        self.subscriptions = {}
        self.redemptions = {}
        self.settlements = []
        self.pending_subscriptions = False
        self.fail_after_settlement = False

    def config(self, settings):
        return replace(settings, twitch_client_id=self.client_id, twitch_client_secret=self.client_secret,
                       twitch_public_url=ORIGIN)

    def auth(self, request):
        path = request.url.path
        if path == "/oauth2/token":
            params = parse_qs(request.content.decode())
            assert params["client_secret"] == [self.client_secret]
            if params["grant_type"] == ["client_credentials"]:
                return httpx.Response(200, json={"access_token": "fixture-app", "expires_in": 3600})
            assert params["grant_type"] == ["authorization_code"]
            assert params["redirect_uri"] == [ORIGIN + TWITCH_CALLBACK]
            return httpx.Response(200, json={"access_token": "fixture-user", "refresh_token": "fixture-refresh"})
        if path == "/oauth2/validate":
            assert request.headers["authorization"] == "OAuth fixture-user"
            return httpx.Response(200, json={"client_id": self.client_id, "user_id": self.channel,
                                            "scopes": [SCOPE], "login": self.login})
        if path == "/oauth2/revoke":
            return httpx.Response(200)
        raise AssertionError(f"Unknown mock Twitch authentication route {path}")

    def eventsub(self, request):
        assert request.headers["authorization"] == "Bearer fixture-app"
        if request.method == "GET":
            data = list(self.subscriptions.values())
        elif request.method == "DELETE":
            self.subscriptions.pop(request.url.params["id"])
            return httpx.Response(204)
        else:
            sub = json.loads(request.content)
            id = "test-sub-" + sub["type"].rsplit(".", 1)[-1]
            state = "webhook_callback_verification_pending" if self.pending_subscriptions else "enabled"
            self.subscriptions[id] = {**sub, "id": id, "status": state}
            return httpx.Response(202, json={"data": [self.subscriptions[id]]})
        return httpx.Response(200, json={"data": data, "pagination": {}})

    def handle(self, request):
        if request.url.host == "id.twitch.tv":
            return self.auth(request)
        if request.url.host != "api.twitch.tv":
            return self.generation.handle(request)
        path = request.url.path.removeprefix("/helix")
        if path == SUBSCRIPTIONS:
            return self.eventsub(request)
        assert request.headers["authorization"] == "Bearer fixture-user"
        assert request.url.params["broadcaster_id"] == self.channel
        if path == REWARDS:
            if request.method == "POST":
                self.reward_creations += 1
                self.reward = {"id": "test-reward", **json.loads(request.content)}
            elif request.method == "PATCH":
                assert request.url.params["id"] == self.reward["id"]
                self.reward.update(json.loads(request.content))
                for setting, enabled, value in (
                    ("global_cooldown_setting", "is_global_cooldown_enabled", "global_cooldown_seconds"),
                    ("max_per_stream_setting", "is_max_per_stream_enabled", "max_per_stream"),
                    ("max_per_user_per_stream_setting", "is_max_per_user_per_stream_enabled", "max_per_user_per_stream"),
                ):
                    self.reward[setting] = {"is_enabled": self.reward[enabled], value: self.reward[value]}
            return httpx.Response(200, json={"data": [self.reward] if self.reward else []})
        if path == REDEMPTIONS:
            ids = request.url.params.get_list("id")
            data = [row for id, row in self.redemptions.items() if id in ids or
                    (not ids and row["status"] == request.url.params["status"])]
            if request.method == "PATCH":
                data = [row for row in data if row["status"] == "UNFULFILLED"]
                for row in data:
                    row["status"] = json.loads(request.content)["status"]
                    self.settlements.append((row["id"], row["status"]))
                if self.fail_after_settlement:
                    return httpx.Response(503)
            return httpx.Response(200 if data or not ids else 404, json={"data": data, "pagination": {}})
        raise AssertionError(f"Unknown mock Twitch route {path}")

    def redemption(self, id, status="UNFULFILLED"):
        row = {"id": id, "broadcaster_id": self.channel, "user_name": "Twitch viewer",
               "user_input": "Песня о ветре и море", "status": status,
               "reward": {"id": self.reward["id"], "cost": self.reward["cost"]},
               "redeemed_at": datetime.now(timezone.utc).isoformat()}
        self.redemptions[id] = row
        return row


async def connect_twitch(client, external=None):
    base = await client.post("/login", data={"username": "demo", "password": "demo"})
    assert base.status_code == 303
    response = (await client.post(ROOT + "/connect")).raise_for_status()
    assert "SameSite=lax" in response.headers["set-cookie"]
    start = parse_qs(urlsplit(response.json()["url"]).query)
    assert start["scope"] == [SCOPE]
    query = {"state": start["state"][0], "code": "fake-oauth-code"}
    if external is not None:
        assert 'href="/?twitch=expired"' in (await external.get(TWITCH_CALLBACK, params=query)).text
        external.cookies.update(response.cookies)
    callback = await (external or client).get(TWITCH_CALLBACK, params=query)
    assert 'href="/?twitch=connected"' in callback.text
    assert 'href="/?twitch=expired"' in (await client.get(TWITCH_CALLBACK, params=query)).text


def signed_message(secret, channel, reward, row=None, *, message_id="twitch-1", kind="notification",
                   event_type=REDEMPTION_ADD, timestamp=None):
    subscription = {"type": event_type, "version": "1",
                    "condition": {"broadcaster_user_id": channel, "reward_id": reward}}
    data = {"subscription": subscription, "event": row} if row else {"subscription": subscription, "challenge": "abc"}
    content = json.dumps(data).encode()
    timestamp = timestamp or datetime.now(timezone.utc).isoformat()
    signature = hmac.digest(secret.encode(), (message_id + timestamp).encode() + content, "sha256").hex()
    return {"content": content, "headers": {"Twitch-Eventsub-Message-Type": kind,
            "Twitch-Eventsub-Message-Id": message_id, "Twitch-Eventsub-Message-Timestamp": timestamp,
            "Twitch-Eventsub-Message-Signature": "sha256=" + signature}}


async def test_twitch_oauth_reward_webhook_and_balances(studio_settings, upstream):
    mock = MockTwitch(upstream)
    mock.pending_subscriptions = True
    app = create_app(mock.config(studio_settings), transport=httpx.MockTransport(mock.handle), poll_interval=0.01)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client,
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as twitch_client,
    ):
        await connect_twitch(client, twitch_client)
        link = app.state.twitch.links.get("admin")
        assert "fixture-user" not in link["tokens"]
        response = await client.put(ROOT + "/reward", json=REWARD)
        response.raise_for_status()
        assert mock.reward_creations == 1
        assert not mock.reward["is_enabled"]
        assert mock.reward["is_user_input_required"] and not mock.reward["should_redemptions_skip_request_queue"]
        await app.state.twitch.tick()
        assert len(mock.subscriptions) == 2
        assert not mock.reward["is_enabled"]
        for sub in mock.subscriptions.values():
            sub["status"] = "enabled"
        app.state.twitch.schedule("admin", resync=True)
        await app.state.twitch.tick()
        assert mock.reward["is_enabled"]
        assert (await client.get(ROOT)).json()["reward"]["max_per_user"] == 2
        assert (await client.put(ROOT + "/reward", json={**REWARD, "cost": 300})).is_success
        assert mock.reward_creations == 1

        link = app.state.twitch.links.get("admin")
        path = TWITCH_EVENTS + "/" + link["hook_id"]
        secret = app.state.twitch.links.secret(link)
        reward = mock.reward["id"]
        proof = await twitch_client.post(path, **signed_message(secret, mock.channel, reward,
                                     kind="webhook_callback_verification"))
        assert (proof.status_code, proof.text) == (200, "abc")
        to_reject = mock.redemption("reject-1")
        invalid = signed_message("signed-with-the-wrong-secret", mock.channel, reward, to_reject)
        assert (await twitch_client.post(path, **invalid)).status_code == 403
        late = signed_message(secret, mock.channel, reward, to_reject, timestamp="2024-01-01T00:00:00Z")
        assert (await twitch_client.post(path, **late)).status_code == 403
        delivery = signed_message(secret, mock.channel, reward, to_reject)
        repeated_delivery = signed_message(secret, mock.channel, reward, to_reject, message_id="another-delivery")
        assert (await twitch_client.post(path, **delivery)).status_code == 204
        assert (await twitch_client.post(path, **repeated_delivery)).status_code == 204
        [item] = (await client.get("/api/state")).json()["viewer_requests"]["items"]
        assert item["request"] == to_reject["user_input"]
        assert upstream.drafts == 0
        assert (await client.post("/api/viewer-requests/" + item["id"] + "/reject", json={"revision": 0})).is_success
        await app.state.twitch.tick()
        assert to_reject["status"] == "CANCELED"

        to_generate = mock.redemption("generate-1")
        delivery = signed_message(secret, mock.channel, reward, to_generate, message_id="generate-delivery")
        assert (await twitch_client.post(path, **delivery)).status_code == 204
        item = (await client.get("/api/state")).json()["viewer_requests"]["items"][0]
        draft = (await client.post("/api/viewer-requests/" + item["id"] + "/accept",
                                   json={"revision": 0})).raise_for_status().json()
        assert to_generate["status"] == "UNFULFILLED"
        (await client.post(f"/api/drafts/{draft['id']}/approve", json={"brief": draft["brief"]})).raise_for_status()
        async with asyncio.timeout(10):
            while to_generate["status"] != "FULFILLED":
                await asyncio.sleep(.05)
                await app.state.twitch.tick()
        assert mock.settlements == [("reject-1", "CANCELED"), ("generate-1", "FULFILLED")]

        external = mock.redemption("external-cancel", "CANCELED")
        assert (await twitch_client.post(path, **signed_message(secret, mock.channel, reward, external,
                              message_id="update-first", event_type=REDEMPTION_UPDATE))).status_code == 204
        assert (await twitch_client.post(path, **signed_message(secret, mock.channel, reward,
                              {**external, "status": "UNFULFILLED"}, message_id="stale-add"))).status_code == 204
        assert (await client.get("/api/state")).json()["viewer_requests"]["pending"] == 0
        assert (await client.post(ROOT + "/disconnect")).is_success
        assert mock.reward["is_paused"] and not mock.subscriptions
        assert (await twitch_client.post(path, **delivery)).status_code == 404


async def test_twitch_recovers_a_refund_when_the_remote_response_was_lost(studio_settings, upstream):
    mock = MockTwitch(upstream)
    config = mock.config(studio_settings)
    app = create_app(config, transport=httpx.MockTransport(mock.handle))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
    ) as client:
        await connect_twitch(client)
        (await client.put(ROOT + "/reward", json=REWARD)).raise_for_status()
        mock.redemption("pending-before-restart")
        app.state.twitch.schedule("admin", resync=True)
        await app.state.twitch.tick()
        [item] = (await client.get("/api/state")).json()["viewer_requests"]["items"]
        mock.fail_after_settlement = True
        (await client.post("/api/viewer-requests/" + item["id"] + "/reject", json={"revision": 0})).raise_for_status()
        await app.state.twitch.tick()
        [before] = (await client.get("/api/state")).json()["viewer_requests"]["items"]
        assert before["twitch_sync_pending"] and before["remote_status"] == "UNFULFILLED"
        assert mock.settlements == [("pending-before-restart", "CANCELED")]

    restarted = create_app(config, transport=httpx.MockTransport(mock.handle))
    async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restarted), base_url=ORIGIN,
    ) as client:
        await client.post("/login", data={"username": "demo", "password": "demo"})
        await restarted.state.twitch.tick()
        [recovered] = (await client.get("/api/state")).json()["viewer_requests"]["items"]
        assert recovered["id"] == item["id"]
        assert recovered["remote_status"] == "CANCELED" and not recovered["twitch_sync_pending"]
        assert mock.settlements == [("pending-before-restart", "CANCELED")]
