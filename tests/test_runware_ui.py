"""Cloud limits, overlapping highlights, and in-progress history in Chromium."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from tests.fakes import FakeServices, test_audio_flac as sample_flac

pw = pytest.importorskip("playwright.async_api")


class CloudServices(FakeServices):
    audio_id = "51c70d81-0a70-431d-8da5-e3b2753c12b6"
    audio_url = "https://am.runware.ai/test-track.flac"

    def __init__(self):
        super().__init__()
        self.finish = asyncio.Event()
        self.file_available = True

    async def handle(self, request):
        if request.url.host == "api.runware.ai":
            task, = json.loads(request.content)
            self.submissions.append(task)
            await self.finish.wait()
            return httpx.Response(200, json={"data": [{
                "taskUUID": task["taskUUID"], "audioUUID": self.audio_id,
                "audioURL": self.audio_url, "seed": 0, "cost": 0.0012,
            }]})
        if str(request.url) == self.audio_url:
            return httpx.Response(200, content=sample_flac()) if self.file_available else httpx.Response(403)
        return super().handle(request)


@pytest.fixture
def upstream():
    return CloudServices()


@pytest.fixture
def studio_settings(studio_settings, monkeypatch):
    monkeypatch.setattr("app.queue_engines.RUNWARE_FIRST_DOWNLOAD", 0)
    return replace(studio_settings, music_engine="runware", runware_key="local-fake")


async def open_draft(page):
    await page.locator("#request").fill("Песня в облаке")
    await page.locator("#create-draft").click()
    await pw.expect(page.locator("#lyric-review-status")).to_have_text("Рисков в тексте не найдено")


async def test_exact_unicode_overflow_keeps_review_clickable_and_manual(studio, upstream):
    await open_draft(studio)
    await pw.expect(studio.locator("#open-reference")).to_be_hidden()
    await pw.expect(studio.locator("#active-engine")).to_contain_text("Runware, облако) · ключ задан")
    lyrics = studio.locator("#brief-lyrics")
    approve = studio.locator("#approve-draft")
    header = "[Verse]\n🎤"
    prefix = header + "а" * (2999 - len(header)) + "\n"
    excess = "Спорное слово🎧"
    await lyrics.fill(prefix + excess)
    await pw.expect(studio.locator("#lyrics-limit")).to_contain_text(f"{3000 + len(excess)} / 3000")
    await pw.expect(studio.locator("#lyrics-overflow .runware-overflow")).to_have_text(excess)
    await pw.expect(approve).to_be_disabled()
    assert len(upstream.reviews) == 1
    upstream.review_findings = [{"quote": "Спорное", "source": "", "before": "", "after": " слово",
                                 "scope": "one", "basis": "streamer", "reason": "Проверьте контекст строки."}]
    await studio.locator("#review-lyrics").click()
    mark = studio.get_by_role("button", name="Замечание к строке 3 · Спорное")
    await pw.expect(mark).to_have_count(1)
    await lyrics.evaluate("field => { field.scrollTop = field.scrollHeight; }")
    await studio.wait_for_function("""() => {
        const editor = document.querySelector('#brief-lyrics');
        return editor.scrollTop > 0 && ['lyrics-overflow', 'lyric-highlights'].every(
            id => document.getElementById(id).scrollTop === editor.scrollTop);
    }""")
    await mark.click()
    await pw.expect(studio.get_by_role("region", name="Причина замечания")).to_contain_text("Проверьте контекст")
    await studio.keyboard.press("Escape")
    await lyrics.fill(prefix)
    await pw.expect(studio.locator("#lyrics-limit")).to_have_text("3000 / 3000")
    await pw.expect(studio.locator("#lyrics-overflow")).to_be_hidden()
    await pw.expect(approve).to_be_enabled()
    await studio.locator("#brief-style").fill("🎧" * 3000 + "!")
    await pw.expect(studio.locator("#style-limit")).to_contain_text("3001 / 3000")
    await pw.expect(studio.locator("#style-overflow .runware-overflow")).to_have_text("!")
    await pw.expect(approve).to_be_disabled()
    await studio.locator("#brief-style").fill("electronic")
    await pw.expect(approve).to_be_enabled()
    await lyrics.fill("[Verse]\n[Chorus]")
    await pw.expect(approve).to_be_disabled()
    await pw.expect(studio.locator("#generation-blocker")).to_contain_text("Добавьте слова")
    assert len(upstream.reviews) == 2 and not upstream.submissions


@pytest.mark.parametrize("file_available", [True, False])
async def test_preview_and_open_history_track_the_cloud_result(studio, upstream, file_available):
    upstream.file_available = file_available
    await open_draft(studio)
    hint = studio.locator("#duration-hint")
    duration = studio.locator("#brief-duration")
    approve = studio.locator("#approve-draft")
    await studio.locator("#brief-time").select_option("6")
    await studio.locator("#brief-bpm").fill("90")
    await pw.expect(hint).to_contain_text("48 с")
    await duration.fill("20")
    await pw.expect(hint).to_contain_text("30 с")
    await duration.fill("420")
    await pw.expect(hint).to_contain_text("300 с")
    await duration.fill("")
    await studio.locator("#brief-instrumental").check()
    await pw.expect(hint).to_contain_text("Укажите длительность")
    await pw.expect(approve).to_be_disabled()
    await pw.expect(studio.locator("#lyrics-limit")).to_be_hidden()
    await studio.locator("#brief-instrumental").uncheck()
    await pw.expect(hint).to_contain_text("48 с")
    await approve.click()
    row = studio.locator(".history-row")
    try:
        await row.locator(".history-details > summary").click()
        await row.locator(".generation-payload > summary").click()
        await pw.expect(row.locator(".generation-payload pre")).to_contain_text("audioInference")
        await pw.expect(studio.locator("#jobs")).to_contain_text("Runware")
        await pw.expect(studio.locator("#jobs progress")).to_have_count(0)
        assert json.loads(await row.locator(".generation-payload pre").inner_text()) == upstream.submissions
        assert upstream.submissions[0]["duration"] == 48
        await pw.expect(row.locator(".history-runware")).to_have_count(0)
    finally:
        upstream.finish.set()
    await pw.expect(row).to_have_attribute("data-status", "ready" if file_available else "failed", timeout=12000)
    await pw.expect(row.locator(".history-runware")).to_contain_text(upstream.audio_id)
    await pw.expect(row.locator(".history-runware")).to_contain_text("Стоимость Runware")
    await pw.expect(row.locator(".history-metrics")).to_contain_text("музыка $0,0012, ВСЕГО $0,0025")
    await pw.expect(row.locator(".generation-payload pre")).to_be_visible()
    if file_available:
        download = row.locator(".history-download")
        await pw.expect(download).to_be_visible()
        response = await studio.request.get(await download.get_attribute("href"))
        assert response.headers["content-type"] == "audio/flac"
        assert (await response.body()).startswith(b"fLaC")
    else:
        await pw.expect(row.locator(".history-download")).to_be_hidden()
    assert len(upstream.submissions) == 1
