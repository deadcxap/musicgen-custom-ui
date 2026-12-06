import asyncio
import base64
import gzip
import json
import re
from pathlib import PureWindowsPath

import httpx

from app.main import create_app


BOT = "/api/integrations/streamerbot"
VIEWERS = "/api/viewer-requests"


def event(id="donation-1", text="!ПЕСНЯ   Синтвейв про ночной поезд"):
    return {"event_id": id, "event_type": "donation", "source": "DonationAlerts", "text": text,
            "author": "Alex", "amount": "150,50", "currency": "rub"}


async def test_bot_delivery_is_private_and_deduplicated(studio_settings, upstream):
    app = create_app(studio_settings, transport=upstream.transport())
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as owner,
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as bot,
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as other,
    ):
        assert (await bot.get(BOT + "/action")).status_code == 401
        assert (await owner.post("/login", data={"username": "demo", "password": "demo"})).status_code == 303
        (await owner.post("/api/admin/users", json={"username": "artist", "password": "test12345"})).raise_for_status()
        await other.post("/login", data={"username": "artist", "password": "test12345"})
        first_key = (await owner.post(BOT + "/key")).json()["token"]
        second_key = (await other.post(BOT + "/key")).json()["token"]
        headers = {"Authorization": "Bearer " + first_key}
        assert (await bot.post(BOT + "/events", json=event())).status_code == 401
        assert (await bot.post(BOT + "/events", headers=headers, json=event(text="Обычный донат"))).json() == {
            "status": "ignored"}
        assert (await bot.post(BOT + "/events", headers=headers, json=event(text="!песня"))).status_code == 422
        first = await bot.post(BOT + "/events", headers=headers, json=event())
        assert first.status_code == 201
        id = first.json()["id"]
        duplicate = await bot.post(BOT + "/events", headers=headers, json=event())
        assert duplicate.json() == {"id": id, "status": "duplicate"}
        assert upstream.drafts == 0
        other_event = await bot.post(BOT + "/events", headers={"Authorization": "Bearer " + second_key}, json=event())
        assert other_event.status_code == 201 and other_event.json()["id"] != id
        assert (await other.post(f"{VIEWERS}/{id}/accept", json={"revision": 0})).status_code == 404
        snapshot = (await owner.get("/api/state")).json()
        assert snapshot["viewer_requests"]["pending"] == 1
        [item] = snapshot["viewer_requests"]["items"]
        assert (item["request"], item["amount"], item["currency"]) == ("Синтвейв про ночной поезд", "150.50", "RUB")
        command = await owner.patch(f"{VIEWERS}/{id}", json={"revision": 0, "request": "Джаз про ночной поезд"})
        command.raise_for_status()
        assert (await owner.patch(f"{VIEWERS}/{id}", json={"revision": 0, "request": "Устаревшая правка"})).status_code == 409
        draft = (await owner.post(f"{VIEWERS}/{id}/accept", json={"revision": 1})).raise_for_status().json()
        assert draft["request"] == "Джаз про ночной поезд" and upstream.drafts == 1
        assert (await owner.post(f"{VIEWERS}/{id}/accept", json={"revision": 1})).json()["id"] == draft["id"]
        assert (await owner.get("/api/state")).json()["jobs"] == []
        (await owner.post(f"/api/drafts/{draft['id']}/approve", json={"brief": draft["brief"]})).raise_for_status()
        assert (await owner.get("/api/state")).json()["jobs"][0]["id"] == draft["id"]

        assert (await owner.get(BOT)).json()["last_seen"] is not None
        (await owner.delete(BOT + "/key")).raise_for_status()
        assert (await bot.post(BOT + "/events", headers=headers, json=event("new"))).status_code == 401
        download = (await owner.get(BOT + "/action")).raise_for_status()
        content = base64.b64decode(download.content)
        assert content.startswith(b"SBAE")
        subaction = json.loads(gzip.decompress(content[4:]))["data"]["actions"][0]["subActions"][0]
        assert base64.b64decode(subaction["byteCode"]) == (await owner.get("/static/streamerbot-action.cs")).content
        assert first_key.encode() not in base64.b64decode(subaction["byteCode"])
        references = [PureWindowsPath(path) for path in subaction["references"]]
        assert {path.name for path in references if path.is_absolute()} >= {
            "mscorlib.dll", "System.dll", "System.Core.dll"}
        assert PureWindowsPath("Newtonsoft.Json.dll") in references
        assert all(path.name != "System.Net.Http.dll" for path in references)


async def test_double_accept_and_rejection_during_preparation(studio_settings, upstream):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(request):
        if request.url.path.endswith("/chat/completions"):
            started.set()
            await release.wait()
        return upstream.handle(request)

    app = create_app(studio_settings, transport=httpx.MockTransport(hold))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://panel.test",
    ) as client:
        await client.post("/login", data={"username": "demo", "password": "demo"})
        token = (await client.post(BOT + "/key")).json()["token"]
        delivery = await client.post(BOT + "/events", headers={"Authorization": "Bearer " + token}, json=event())
        path = f"{VIEWERS}/{delivery.json()['id']}"
        payload = {"revision": 0}
        async with asyncio.TaskGroup() as group:
            preparing = group.create_task(client.post(path + "/accept", json=payload))
            await asyncio.wait_for(started.wait(), timeout=3)
            try:
                assert (await client.post(path + "/accept", json=payload)).status_code == 409
                assert (await client.post(path + "/reject", json=payload)).status_code == 409
            finally:
                release.set()
        assert preparing.result().status_code == 200 and upstream.drafts == 1
        assert (await client.post(path + "/reject", json=payload)).is_success
        assert (await client.get("/api/state")).json()["drafts"] == []


async def test_viewer_pages_include_requests_beyond_the_first_fifty(studio_settings, upstream):
    app = create_app(studio_settings, transport=upstream.transport())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client,
    ):
        assert (await client.post("/login", data={"username": "demo", "password": "demo"})).status_code == 303
        empty = (await client.get("/api/state", params={"viewer_page": 2})).json()["viewer_requests"]
        assert empty == {"pending": 0, "page": 1, "pages": 1, "items": []}

        token = (await client.post(BOT + "/key")).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        ids = []
        for number in range(55):
            result = await client.post(BOT + "/events", headers=headers, json=event(id=f"donation-{number}"))
            assert result.status_code == 201
            ids.append(result.json()["id"])

        for page in range(1, 11):
            inbox = (await client.get("/api/state", params={"viewer_page": page})).json()["viewer_requests"]
            assert (inbox["page"], inbox["pages"], inbox["pending"]) == (page, 10, 55)
            assert [item["id"] for item in inbox["items"]] == ids[6 * (page - 1):6 * page]

        (await client.post(f"{VIEWERS}/{ids[0]}/reject", json={"revision": 0})).raise_for_status()
        last = (await client.get("/api/state", params={"viewer_page": 20})).json()["viewer_requests"]
        assert (last["page"], last["pages"], last["pending"]) == (10, 10, 54)
        assert [(item["id"], item["status"]) for item in last["items"]] == [(ids[0], "rejected")]


async def test_viewer_inbox_keeps_its_page_and_opens_the_existing_draft_editor(studio):
    from playwright.async_api import expect

    tabs = studio.get_by_role("tablist", name="Заявки")
    manual = tabs.get_by_role("tab", name="Новая заявка", exact=True)
    viewers = tabs.get_by_role("tab", name="Заявки зрителей", exact=True)
    inbox = studio.get_by_role("tabpanel", name="Заявки зрителей", exact=True)
    manual_text = studio.get_by_role("textbox", name="О чём будет песня?")
    await expect(manual).to_have_attribute("aria-selected", "true")
    await expect(tabs.get_by_role("tab").nth(1)).to_have_attribute("id", "viewer-request-tab")
    await manual_text.fill("Черновой текст ручной заявки")
    await manual.press("ArrowRight")
    await expect(viewers).to_be_focused()
    await expect(inbox.get_by_text("Заявок зрителей пока нет.")).to_be_visible()
    await expect(manual_text).to_be_hidden()

    await studio.get_by_role("button", name="Настройки", exact=True).click()
    settings = studio.get_by_role("dialog", name="Настройки", exact=True)
    bot_tab = settings.get_by_role("tab", name="Streamer.bot", exact=True)
    await bot_tab.click()
    await settings.get_by_role("button", name="Выпустить ключ").click()
    key = settings.get_by_label("Новый ключ")
    await expect(key).to_have_value(re.compile(r"[A-Za-z0-9_-]{43}"))
    token = await key.input_value()
    assert len(token) == 43
    await settings.get_by_role("tab", name="Twitch", exact=True).click()
    await bot_tab.click()
    await expect(key).to_have_value(token)
    await settings.get_by_role("button", name="Закрыть", exact=True).click()
    await expect(studio.locator("#streamerbot-key")).to_have_value("")
    headers = {"Authorization": "Bearer " + token}
    for number in range(6):
        result = await studio.request.post(BOT + "/events", headers=headers,
                                           data=event(id=f"test-{number}", text=f"!песня Тестовая заявка {number}"))
        assert result.status == 201
    result = await studio.request.post(BOT + "/events", headers=headers, data=event())
    assert result.status == 201
    await expect(studio.locator("#viewer-count")).to_have_text("7", timeout=5000)
    await expect(inbox.get_by_role("article")).to_have_count(6)
    previous_page = inbox.get_by_role("button", name="Назад", exact=True)
    next_page = inbox.get_by_role("button", name="Далее", exact=True)
    await expect(previous_page).to_be_disabled()
    await next_page.click()
    await expect(inbox.get_by_text("Страница 2 из 2")).to_be_visible()
    await expect(inbox.get_by_role("article")).to_have_count(1)
    await expect(next_page).to_be_disabled()
    await previous_page.click()
    await expect(inbox.get_by_text("Страница 1 из 2")).to_be_visible()
    await next_page.click()
    await expect(inbox.get_by_text("Синтвейв про ночной поезд", exact=True)).to_be_visible()

    async with studio.expect_response(lambda response: response.url.endswith("/api/state?viewer_page=2")):
        await manual.click()
        await expect(manual_text).to_have_value("Черновой текст ручной заявки")
        await viewers.click()
    await expect(inbox.get_by_text("Страница 2 из 2")).to_be_visible()
    await inbox.get_by_role("button", name="Изменить").click()
    await studio.get_by_label("Описание трека", exact=True).fill("Лоуфай про синий поезд")
    await studio.locator("#viewer-edit").get_by_role("button", name="Сохранить").click()
    await expect(inbox.get_by_text("Лоуфай про синий поезд", exact=True)).to_be_visible()
    await inbox.get_by_role("button", name="Принять").click()
    await expect(studio.locator("#draft-request")).to_have_text("Лоуфай про синий поезд")
    await expect(studio.locator("#brief-style")).to_be_focused()
    await expect(studio.locator("#viewer-count")).to_have_text("6")
