"""Browser regressions for wordless drafts, playback and variants."""

import pytest

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def test_editor_restores_words_and_regenerates_in_the_selected_mode(studio, upstream):
    page = studio
    upstream.instrumental = True
    await page.locator("#request").fill("Техно без слов")
    await page.locator("#create-draft").click()
    mode = page.locator("#brief-instrumental")
    words = page.locator("#brief-lyrics")
    language = page.locator("#brief-language")
    await pw.expect(mode).to_be_checked()
    await pw.expect(words).to_be_hidden()
    await pw.expect(language).to_be_hidden()

    # A vocal draft without words is editable and survives a reload, but cannot be approved.
    async with page.expect_response(lambda r: r.request.method == "PUT" and "/api/drafts/" in r.url):
        await mode.uncheck()
    await page.reload()
    await pw.expect(mode).not_to_be_checked()
    await pw.expect(words).to_be_visible()
    await pw.expect(words).to_have_value("")
    await page.locator("#approve-draft").click()
    assert not upstream.submissions
    assert upstream.drafts == 1

    await page.locator("#regen-draft").click()
    await page.locator("#confirm-accept").click()
    await pw.expect(words).not_to_have_value("")
    await pw.expect(mode).not_to_be_checked()
    assert upstream.drafts == 2

    await words.fill("Строка стримера")
    await language.select_option("en")
    async with page.expect_response(lambda r: r.request.method == "PUT" and "/api/drafts/" in r.url
                                    and r.request.post_data_json["brief"]["instrumental"]):
        await mode.check()
    await pw.expect(words).to_be_hidden()
    await page.reload()
    await pw.expect(mode).to_be_checked()
    await mode.uncheck()
    await pw.expect(words).to_have_value("Строка стримера")
    await pw.expect(language).to_have_value("en")
    assert upstream.drafts == 2 and not upstream.submissions


async def test_instrumental_track_switches_player_content_and_clones_its_mode(studio, upstream):
    page = studio
    title = page.locator("#request")
    create = page.locator("#create-draft")
    approve = page.locator("#approve-draft")
    words = page.locator("#brief-lyrics")
    await title.fill("Песня ожидания")
    await create.click()
    await words.fill("[Verse]\nЭто текст первой песни")
    await approve.click()
    await pw.expect(page.locator("#player-lyrics-content")).to_have_text("Это текст первой песни", timeout=10000)
    await page.locator("#player-lyrics summary").click()
    await pw.expect(page.locator("#player-lyrics-content")).to_be_visible()

    await title.fill("Вторая тема")
    await create.click()
    await words.fill("Эта строка предназначалась только для черновика")
    await page.locator("#brief-instrumental").check()
    await approve.click()
    row = page.locator(".history-row").filter(has_text="Вторая тема")
    await row.get_by_role("button", name="Слушать").click(timeout=10000)
    await pw.expect(page.locator("#player-title")).to_have_text("Вторая тема")
    await pw.expect(page.locator("#player-instrumental")).to_be_visible()
    await pw.expect(page.locator("#player-lyrics")).to_be_hidden()
    assert upstream.submissions[-1]["lyrics"] == "[Instrumental]"
    assert upstream.submissions[-1]["vocal_language"] == "unknown"

    await row.get_by_role("button", name="Ещё вариант").click()
    await pw.expect(page.locator("#brief-instrumental")).to_be_checked()
    await pw.expect(words).to_be_hidden()
    await pw.expect(page.locator("#draft-request")).to_have_text("Вторая тема")
    assert upstream.drafts == 2 and len(upstream.submissions) == 2

    await page.locator(".history-row").filter(has_text="Песня ожидания").get_by_role("button", name="Слушать").click()
    await pw.expect(page.locator("#player-instrumental")).to_be_hidden()
    await pw.expect(page.locator("#player-lyrics-content")).to_be_visible()
    await pw.expect(page.locator("#player-lyrics-content")).to_have_text("Это текст первой песни")
