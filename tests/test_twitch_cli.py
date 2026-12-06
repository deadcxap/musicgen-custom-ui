import asyncio
import os
import socket
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn

from app.clients import twitch as twitch_api
from app.clients.twitch import REDEMPTIONS, REWARDS, SCOPE, TwitchApi
from app.main import create_app
from app.sources import TWITCH_EVENTS
from app.sources.twitch import REDEMPTION_ADD
from tests.test_twitch import MockTwitch, ORIGIN, REWARD, ROOT, connect_twitch


@pytest.fixture
def cli(tmp_path):
    binary = os.environ.get("TWITCH_CLI_BIN")
    if not binary:
        pytest.skip("Set TWITCH_CLI_BIN to the Linux Twitch CLI binary to run local Twitch checks.")
    executable = Path(binary).resolve(strict=True)
    if executable.parts[1:2] == ("mnt",) or executable.suffix.lower() == ".exe":
        pytest.fail("Use a Linux Twitch CLI binary in the WSL filesystem.")

    async def spawn(*args):
        return await asyncio.create_subprocess_exec(
            executable, *args, cwd=tmp_path, env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "cli-config")},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )

    return spawn


async def run_cli(cli, *args, timeout=15):
    proc = await cli(*args)
    try:
        async with asyncio.timeout(timeout):
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    report = output.decode(errors="replace")
    assert proc.returncode == 0, report
    return report


async def test_cli_signs_reward_challenges_and_notifications(cli, studio_settings, upstream):
    mock = MockTwitch(upstream)
    app = create_app(mock.config(studio_settings), transport=httpx.MockTransport(mock.handle))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", proxy_headers=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        local_url = "http://127.0.0.1:" + str(sock.getsockname()[1])
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(.01)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as panel:
                await connect_twitch(panel)
                (await panel.put(ROOT + "/reward", json=REWARD)).raise_for_status()
                link = app.state.twitch.links.get("admin")
                address = local_url + TWITCH_EVENTS + "/" + link["hook_id"]
                secret = app.state.twitch.links.secret(link)
                proof = await run_cli(cli, "event", "verify-subscription", REDEMPTION_ADD,
                                      "-b", mock.channel, "-F", address, "-s", secret)
                assert "Received challenge" in proof
                message_id = str(uuid4())
                await run_cli(cli, "event", "trigger", REDEMPTION_ADD, "-t", mock.channel,
                              "-i", mock.reward["id"], "-S", "unfulfilled", "-C", "250",
                              "-I", message_id, "-F", address, "-s", secret)
                [item] = (await panel.get("/api/state")).json()["viewer_requests"]["items"]
                assert item["request"] == "Test Input From CLI"
                await run_cli(cli, "event", "retrigger", "-i", message_id, "-F", address, "-s", secret)
                assert (await panel.get("/api/state")).json()["viewer_requests"]["pending"] == 1
                assert upstream.drafts == 0
        finally:
            server.should_exit = True
            await running


async def test_cli_mock_helix_supports_rewards_and_redemption_updates(cli, monkeypatch):
    await run_cli(cli, "mock-api", "generate", "-c", "6", timeout=50)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    mock_url = f"http://127.0.0.1:{port}"
    mock = await cli("mock-api", "start", "-p", str(port))
    try:
        async with httpx.AsyncClient(base_url=mock_url, trust_env=False) as http:
            async with asyncio.timeout(15):
                while True:
                    try:
                        res = await http.get("/units/clients")
                        if res.is_success and res.json()["data"]:
                            break
                    except httpx.RequestError:
                        pass
                    if mock.returncode is not None:
                        pytest.fail("Twitch CLI mock-api exited while starting.")
                    await asyncio.sleep(.05)
            client = res.json()["data"][0]
            users = (await http.get("/units/users")).raise_for_status().json()["data"]
            user = next(row for row in users if row["broadcaster_type"] == "partner")
            token = (await http.post("/auth/authorize", params={
                "client_id": client["ID"], "client_secret": client["Secret"],
                "grant_type": "user_token", "user_id": user["id"], "scope": SCOPE,
            })).raise_for_status().json()["access_token"]
            monkeypatch.setattr(twitch_api, "AUTH_URL", mock_url + "/auth")
            monkeypatch.setattr(twitch_api, "HELIX_URL", mock_url + "/mock")
            api = TwitchApi(http, client["ID"], client["Secret"])
            assert (await api.validate(token))["user_id"] == user["id"]
            broadcaster = {"broadcaster_id": user["id"]}
            seeded = api.records(await api.helix(token, "GET", REWARDS, params=broadcaster))
            created = api.records(await api.helix(token, "POST", REWARDS, params=broadcaster, payload={
                "title": "CLI local song request", "cost": 250, "prompt": "Describe a song",
                "is_enabled": False, "is_user_input_required": True, "should_redemptions_skip_request_queue": False,
            }))[0]
            updated = api.records(await api.helix(token, "PATCH", REWARDS,
                                                 params={**broadcaster, "id": created["id"]},
                                                 payload={"title": created["title"], "cost": 400}))
            assert updated[0]["cost"] == 400
            for reward in seeded:
                params = {**broadcaster, "reward_id": reward["id"]}
                pending = api.records(await api.helix(token, "GET", REDEMPTIONS,
                                                      params={**params, "status": "UNFULFILLED"}))
                if pending:
                    settled = api.records(await api.helix(token, "PATCH", REDEMPTIONS,
                        params={**params, "id": pending[0]["id"]}, payload={"status": "CANCELED"}))
                    assert settled[0]["status"] == "CANCELED"
                    break
            else:
                pytest.fail("Twitch CLI generated no unfulfilled redemptions for its partner fixture.")
    finally:
        if mock.returncode is None:
            mock.terminate()
        await mock.communicate()
