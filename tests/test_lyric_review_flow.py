"""Private draft review, manual approval and accounting with offline providers."""

import asyncio
from contextlib import asynccontextmanager

import httpx

from app.config import Settings
from app.main import create_app
from tests.test_studios import make_draft


FINDING = {"quote": "Кот проспал", "reason": "Реплика обращена к персонажу песни.", "basis": "streamer"}


@asynccontextmanager
async def signed_in(directory, upstream):
    config = Settings(directory, "http://ace.test", "ace-test", "router-test",
                      "example/songwriter", "owner", "owner-pass")
    app = create_app(config, transport=upstream.transport(), poll_interval=0.01)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client,
    ):
        assert (await client.post("/login", data={"username": "owner", "password": "owner-pass"})).status_code == 303
        yield app, client


async def wait_review(client, key, status):
    async with asyncio.timeout(5):
        while True:
            state = (await client.get("/api/state")).raise_for_status().json()
            song = next(draft for draft in state["drafts"] if draft["id"] == key)
            if song["review"] and song["review"]["status"] == status:
                return song
            await asyncio.sleep(.01)


async def test_vocal_review_regeneration_variant_and_usage_survive_restart(tmp_path, upstream):
    upstream.review_findings = [{**FINDING, "source": "", "before": "", "after": "", "scope": "all"}]
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Песня про кота")
        key = draft["id"]
        lyrics = draft["brief"]["lyrics"]
        path = "/api/drafts/" + key
        assert draft["review"]["status"] == "pending"
        checked = await wait_review(client, key, "flagged")
        assert checked["review"]["findings"] == [{**FINDING, "line": line, "occurrence": 1} for line in (2, 10)]
        assert checked["usage"] == {"total_tokens": 230, "cost_usd": "0.0013"}
        assert checked["preparation_costs"] == {"text": "0.0012", "reviews": "0.0001"}
        assert upstream.reviews == [lyrics] and not upstream.submissions

    async with signed_in(tmp_path, upstream) as (_, client):
        restored = await wait_review(client, key, "flagged")
        assert restored["review"] == checked["review"]
        assert restored["preparation_costs"] == checked["preparation_costs"]
        assert upstream.reviews == [lyrics]
        upstream.review_findings = []
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        regenerated_lyrics = regenerated["brief"]["lyrics"]
        assert regenerated["review"]["status"] == "pending"
        rechecked = await wait_review(client, key, "clean")
        assert upstream.reviews == [lyrics, regenerated_lyrics]
        assert not upstream.submissions
        assert rechecked["usage"] == {"total_tokens": 460, "cost_usd": "0.0026"}
        assert rechecked["preparation_costs"] == {"text": "0.0024", "reviews": "0.0002"}

        for _ in range(5):
            extra = await client.post(path + "/review", json={"lyrics": regenerated_lyrics})
            assert extra.raise_for_status().json()["status"] == "clean"
        assert (await client.post(path + "/approve", json={"brief": regenerated["brief"]})).is_success
        history = "/api/history/" + key
        approved = (await client.get(history)).raise_for_status().json()
        assert approved["usage"] == {"total_tokens": 610, "cost_usd": "0.0031"}
        assert approved["costs"] == {"text": "0.0024", "reviews": "0.0007", "music": "0", "total": "0.0031"}
        variant = (await client.post(history + "/variant")).raise_for_status().json()
        assert variant["review"]["status"] == "pending"
        assert variant["preparation_costs"] == {"text": "0", "reviews": "0"}
        reviewed = await wait_review(client, variant["id"], "clean")
        assert reviewed["usage"] == {"total_tokens": 30, "cost_usd": "0.0001"}
        variant_path = f"/api/drafts/{variant['id']}/approve"
        (await client.post(variant_path, json={"brief": variant["brief"]})).raise_for_status()
        jobs = (await client.get("/api/state")).json()["jobs"]
        assert [job["id"] for job in jobs] == [key, variant["id"]]
        assert jobs[1]["costs"] == {"text": "0", "reviews": "0.0001", "music": "0", "total": "0.0001"}
        assert upstream.drafts == 2
        assert upstream.reviews == [lyrics] + [regenerated_lyrics] * 6 + [variant["brief"]["lyrics"]]


async def test_autosave_keeps_only_untouched_review_occurrences_across_restart(tmp_path, upstream):
    async with signed_in(tmp_path, upstream) as (_, client):
        song = await make_draft(client, "Проверка нескольких фрагментов")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        brief = {**song["brief"], "lyrics": "🙂аа Кот Кот"}
        (await client.put(path, json={"brief": brief})).raise_for_status()
        upstream.review_findings = [{**FINDING, "quote": quote, "source": "", "before": "", "after": "", "scope": "all"}
                                    for quote in ("аа", "Кот")]
        checked = (await client.post(path + "/review", json={"lyrics": brief["lyrics"]})).raise_for_status().json()
        assert len(checked["findings"]) == 3

        # Insert at a mark boundary, edit the first of two identical marks and add a line.
        brief["lyrics"] = "🙂ааа Пёс\nКот"
        edits = [{"start": 2, "end": 2, "text": "а"}, {"start": 6, "end": 9, "text": "Пёс"},
                 {"start": 9, "end": 10, "text": "\n"}]
        saved = (await client.put(path, json={"brief": brief, "review_edits": edits})).raise_for_status().json()
        remaining = [{**checked["findings"][0], "start": 3},
                     {**checked["findings"][2], "line": 2, "occurrence": 1, "start": 10}]
        assert saved["review"] == {"status": "changed", "findings": remaining}

    async with signed_in(tmp_path, upstream) as (_, client):
        assert (await wait_review(client, key, "changed"))["review"] == saved["review"]
        # A change followed by undo restores the words, but the touched mark stays dismissed.
        edits = [{"start": 11, "end": 12, "text": "и"}, {"start": 11, "end": 12, "text": "о"}]
        saved = (await client.put(path, json={"brief": brief, "review_edits": edits})).raise_for_status().json()
        assert saved["review"] == {"status": "changed", "findings": remaining[:1]}
        brief["style"] = "swing jazz"
        assert (await client.put(path, json={"brief": brief})).raise_for_status().json()["review"] == saved["review"]
        assert upstream.reviews == [song["brief"]["lyrics"], "🙂аа Кот Кот"]

        # A manual verdict on new words wins over an older edit journal arriving on autosave.
        edits = [{"start": 0, "end": 0, "text": "Ночь "}]
        brief["lyrics"] = "Ночь " + brief["lyrics"]
        manual = (await client.post(path + "/review", json={"lyrics": brief["lyrics"]})).raise_for_status().json()
        assert manual["status"] == "flagged"
        saved = (await client.put(path, json={"brief": brief, "review_edits": edits})).raise_for_status().json()
        assert saved["review"] == manual

        # A stale edit journal cannot attach old remarks to different words in the submitted text.
        brief["lyrics"] = "Кот"
        saved = (await client.put(path, json={"brief": brief, "review_edits": edits})).raise_for_status().json()
        assert saved["review"] == {"status": "changed", "findings": []}
        assert len(upstream.reviews) == 3 and not upstream.submissions


async def test_interrupted_review_can_be_retried_after_restart(tmp_path, upstream, monkeypatch):
    started = asyncio.Event()
    handle = upstream.handle

    async def hold_first_review_response(request):
        previous = len(upstream.reviews)
        response = handle(request)
        if len(upstream.reviews) > previous and not started.is_set():
            started.set()
            # The provider already received the request, but the client never gets the usage.
            await asyncio.Event().wait()
        return response

    monkeypatch.setattr(upstream, "handle", hold_first_review_response)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Проверка прерывается")
        key = draft["id"]
        await asyncio.wait_for(started.wait(), timeout=5)

    async with signed_in(tmp_path, upstream) as (_, client):
        lyrics = draft["brief"]["lyrics"]
        interrupted = await wait_review(client, key, "error")
        assert interrupted["brief"] == draft["brief"]
        assert interrupted["usage"] is None
        assert interrupted["preparation_costs"] == {"text": "0.0012", "reviews": None}
        assert upstream.reviews == [lyrics] and not upstream.submissions
        retry = await client.post(f"/api/drafts/{key}/review", json={"lyrics": lyrics})
        assert retry.raise_for_status().json()["status"] == "clean"
        reviewed = await wait_review(client, key, "clean")
        assert reviewed["usage"] == {"total_tokens": None, "cost_usd": None}
        assert reviewed["preparation_costs"] == interrupted["preparation_costs"]
        assert upstream.reviews == [lyrics, lyrics] and not upstream.submissions


async def test_hidden_instrumental_words_are_never_reviewed(tmp_path, upstream):
    upstream.instrumental = True
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Техно без слов")
        path = "/api/drafts/" + draft["id"]
        edit = {**draft["brief"], "lyrics": "Текст, сохранённый для вокального режима"}
        assert (await client.put(path, json={"brief": edit})).is_success
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        assert regenerated["brief"]["lyrics"] == edit["lyrics"] and regenerated["review"] is None
        assert (await client.post(path + "/approve", json={"brief": regenerated["brief"]})).is_success
        variant = (await client.post("/api/history/" + draft["id"] + "/variant")).raise_for_status().json()
        assert variant["brief"]["instrumental"] and variant["review"] is None
        assert upstream.reviews == []


async def test_review_is_private_and_error_can_be_retried_or_approved(tmp_path, upstream):
    upstream.review_status = 503
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (app, client):
        draft = await make_draft(client, "Моя песня")
        path = "/api/drafts/" + draft["id"]
        lyrics = draft["brief"]["lyrics"]
        await wait_review(client, draft["id"], "error")
        credentials = {"username": "artist", "password": "artist-pass"}
        assert (await client.post("/api/admin/users", json=credentials)).is_success
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as other:
            assert (await other.post(path + "/review", json={"lyrics": lyrics})).status_code == 401
            assert (await other.post("/login", data=credentials)).status_code == 303
            assert (await other.post(path + "/review", json={"lyrics": lyrics})).status_code == 404
            assert (await other.get("/api/state")).json()["drafts"] == []
        assert upstream.reviews == [lyrics] and not upstream.submissions

        upstream.review_status = 200
        retried = (await client.post(path + "/review", json={"lyrics": lyrics})).raise_for_status().json()
        assert retried["status"] == "clean"
        upstream.review_status = 503
        retry = (await client.post(path + "/review", json={"lyrics": lyrics})).raise_for_status().json()
        assert retry["status"] == "error" and not upstream.submissions
        assert (await client.post(path + "/approve", json={"brief": draft["brief"]})).is_success
        assert (await client.get("/api/history/" + draft["id"])).json()["payload"]["lyrics"] == lyrics


async def test_late_review_cannot_restore_findings_after_edit(tmp_path, upstream, monkeypatch):
    upstream.review_findings = [{**FINDING, "source": "", "before": "", "after": "", "scope": "all"}]
    async with signed_in(tmp_path, upstream) as (app, client):
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics
        updated_lyrics = "Кот поёт совсем другие слова"

        async def hold_original(lyrics, **kwargs):
            if lyrics == updated_lyrics:
                return await review(lyrics, **kwargs)
            started.set()
            try:
                await release.wait()
                return await review(lyrics, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_original)
        async with asyncio.timeout(5):
            song = await make_draft(client, "Первое выступление")
            key = song["id"]
            path = "/api/drafts/" + key
            try:
                await started.wait()
                edit = {**song["brief"], "lyrics": updated_lyrics}
                changed = (await client.put(path, json={"brief": edit})).raise_for_status().json()
                assert not (changed["review"] or {}).get("findings")
            finally:
                release.set()
            await finished.wait()
            result = (await client.get("/api/state")).json()["drafts"][0]
            assert result["brief"]["lyrics"] == updated_lyrics and not (result["review"] or {}).get("findings")
            assert result["usage"] == {"total_tokens": 230, "cost_usd": "0.0013"}
            upstream.review_findings = []
            retried = (await client.post(path + "/review", json={"lyrics": updated_lyrics})).raise_for_status().json()
            assert retried["status"] == "clean"
            assert (await wait_review(client, key, "clean"))["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
            assert not upstream.submissions


async def test_edit_during_manual_retry_keeps_old_untouched_marks_on_reload(tmp_path, upstream, monkeypatch):
    upstream.review_findings = [{**FINDING, "source": "", "before": "", "after": "", "scope": "all"}]
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Несколько замечаний")
        key = song["id"]
        path = "/api/drafts/" + key
        flagged = await wait_review(client, key, "flagged")
        first, second = flagged["review"]["findings"]
        words = song["brief"]["lyrics"]
        started, release = asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics

        async def hold_retry(lyrics, **kwargs):
            started.set()
            await release.wait()
            return await review(lyrics, **kwargs)

        upstream.review_findings = []
        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_retry)
        async with asyncio.timeout(5):
            retry = asyncio.create_task(client.post(path + "/review", json={"lyrics": words}))
            try:
                await started.wait()
                position = words.index(first["quote"]) + 1
                edited = {**song["brief"], "lyrics": words[:position] + "и" + words[position + 1:]}
                journal = [{"start": position, "end": position + 1, "text": "и"}]
                saved = (await client.put(path, json={"brief": edited, "review_edits": journal})).raise_for_status().json()
                expected = {"status": "changed", "findings": [{**second, "start": words.rindex(second["quote"])}]}
                assert saved["review"] == expected
                assert (await wait_review(client, key, "changed"))["review"] == expected
            finally:
                release.set()
                response = await retry
        assert response.status_code == 409
        reloaded = await wait_review(client, key, "changed")
        assert reloaded["review"] == expected and reloaded["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
        assert upstream.reviews == [words, words] and not upstream.submissions


async def test_direct_approval_keeps_the_final_edit_without_another_review(tmp_path, upstream):
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (_, client):
        song = await make_draft(client, "Жду финальную редакцию")
        key = song["id"]
        original = await wait_review(client, key, "clean")
        edited = {**song["brief"], "lyrics": "[Verse]\nКот проспал новую репетицию"}
        (await client.post(f"/api/drafts/{key}/approve", json={"brief": edited})).raise_for_status()
        saved = (await client.get("/api/history/" + key)).raise_for_status().json()
        assert saved["payload"]["lyrics"] == edited["lyrics"]
        assert saved["usage"] == original["usage"]
        assert upstream.reviews == [song["brief"]["lyrics"]]


async def test_approval_preserves_style_changed_in_another_tab_while_reviewing(tmp_path, upstream, monkeypatch):
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Песня для двух вкладок")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        words = {**song["brief"], "lyrics": "Мы переписали этот припев"}
        (await client.put(path, json={"brief": words})).raise_for_status()
        started, release, approval_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics
        wait_for_active = app.state.reviews.wait_for_active

        async def hold_review(lyrics, **kwargs):
            started.set()
            await release.wait()
            return await review(lyrics, **kwargs)

        async def wait_on_approval(key):
            approval_waiting.set()
            await wait_for_active(key)

        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_review)
        monkeypatch.setattr(app.state.reviews, "wait_for_active", wait_on_approval)
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test",
                              cookies=client.cookies) as second_tab,
        ):
            manual = asyncio.create_task(client.post(path + "/review", json={"lyrics": words["lyrics"]}))
            await started.wait()
            approval = asyncio.create_task(client.post(path + "/approve", json={"brief": words}))
            try:
                await approval_waiting.wait()
                restyled = {**words, "style": "slow jazz waltz with upright bass"}
                (await second_tab.put(path, json={"brief": restyled})).raise_for_status()
            finally:
                release.set()
                response = await approval
                (await manual).raise_for_status()
        assert response.status_code == 409
        state = (await client.get("/api/state")).raise_for_status().json()
        assert state["drafts"][0]["brief"] == restyled
        assert state["drafts"][0]["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
        assert upstream.reviews == [song["brief"]["lyrics"], words["lyrics"]]
        assert not state["jobs"] and not upstream.submissions


async def test_delayed_review_for_revision_before_regeneration_is_not_billed(tmp_path, upstream):
    async with signed_in(tmp_path, upstream) as (_, client):
        song = await make_draft(client, "Старая и новая редакции")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        old_brief = {**song["brief"], "lyrics": "Слова из прошлой редакции"}
        old = (await client.put(path, json={"brief": old_brief})).raise_for_status().json()
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        assert regenerated["revision"] > old["revision"]
        assert regenerated["brief"]["lyrics"] != old_brief["lyrics"]
        checked = await wait_review(client, key, "clean")
        stale = await client.post(path + "/review", json={"lyrics": old_brief["lyrics"], "revision": old["revision"]})
        assert stale.status_code == 409
        current = (await client.get("/api/state")).raise_for_status().json()["drafts"][0]
        assert current["review"] == checked["review"] and current["usage"] == checked["usage"]
        assert upstream.reviews == [song["brief"]["lyrics"], regenerated["brief"]["lyrics"]]


async def test_discard_while_checking_model_skips_the_paid_review(tmp_path, upstream, monkeypatch):
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Проверка модели задержалась")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        started, release = asyncio.Event(), asyncio.Event()

        async def hold_model_check():
            started.set()
            await release.wait()

        monkeypatch.setattr(app.state.runtime, "ensure_review_model", hold_model_check)
        async with asyncio.timeout(5):
            retry = asyncio.create_task(client.post(path + "/review", json={"lyrics": song["brief"]["lyrics"]}))
            try:
                await started.wait()
                (await client.delete(path)).raise_for_status()
            finally:
                release.set()
                response = await retry
        assert response.status_code == 409
        assert upstream.reviews == [song["brief"]["lyrics"]]
        assert not upstream.submissions
