"""Browser regressions for editing and dismissing the streamer's panels."""

import io
import wave

import pytest

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def test_song_duration_can_be_overridden_and_returned_to_auto(studio):
    page = studio
    await page.locator("#request").fill("Песня для эфира")
    await page.locator("#create-draft").click()
    duration = page.get_by_label("Длина, с", exact=True)
    await pw.expect(duration).to_be_visible()
    await pw.expect(duration).to_have_value("")

    await duration.fill("210")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await page.reload()
    await pw.expect(duration).to_have_value("210")
    approve = page.locator("#approve-draft")
    await duration.fill("0")
    await approve.click()
    await pw.expect(duration).to_have_attribute("aria-invalid", "true")

    await duration.fill("")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await page.reload()
    await pw.expect(duration).to_be_visible()
    await pw.expect(duration).to_have_value("")
    async with page.expect_request("**/approve") as submitted:
        await approve.click()
    assert (await submitted.value).post_data_json["brief"]["duration"] is None
    await pw.expect(page.locator("#draft-panel")).to_be_hidden()


async def test_status_popover_and_click_outside_dirty_settings(studio):
    page = studio
    await page.locator("#connection").click()
    await pw.expect(page.locator("#health-popover:popover-open")).to_be_visible()
    await pw.expect(page.locator("dialog:modal")).to_have_count(0)
    # The same outside click dismisses the popover and opens the chosen control.
    await page.locator("#open-settings").click()
    await pw.expect(page.locator("#health-popover")).to_be_hidden()
    editor = page.locator("#settings-dialog")
    await page.mouse.click(2, 2)
    await pw.expect(editor).to_be_hidden()

    await page.locator("#open-settings").click()
    await page.locator("#setting-autoplay").check()
    twitch_tab = editor.get_by_role("tab", name="Twitch", exact=True)
    await twitch_tab.click()
    await page.mouse.click(2, 2)
    warning = page.get_by_role("dialog", name="Изменения не сохранятся")
    await pw.expect(warning).to_be_visible()
    await page.mouse.click(2, 2)
    await pw.expect(warning).to_be_hidden()
    await pw.expect(editor).to_be_visible()
    await pw.expect(twitch_tab).to_have_attribute("aria-selected", "true")
    await editor.get_by_role("tab", name="Звук").click()
    await pw.expect(page.locator("#setting-autoplay")).to_be_checked()
    await page.keyboard.press("Escape")
    await warning.locator("#confirm-accept").click()
    await pw.expect(editor).to_be_hidden()
    await page.locator("#open-settings").click()
    await pw.expect(page.locator("#setting-autoplay")).not_to_be_checked()


@pytest.mark.parametrize("outcome", ["connected", "denied"])
async def test_twitch_oauth_opens_the_twitch_tab_and_keeps_settings_edits(studio, outcome):
    page = studio
    reads = []

    async def load_twitch(route):
        reads.append(route.request.url)
        await route.fulfill(json={"configured": True, "connected": True, "login": "test_channel"})

    await page.route("**/api/integrations/twitch", load_twitch)
    settings = page.get_by_role("dialog", name="Настройки", exact=True)
    sound_tab = settings.get_by_role("tab", name="Звук", exact=True)
    twitch_tab = settings.get_by_role("tab", name="Twitch", exact=True)
    bot_tab = settings.get_by_role("tab", name="Streamer.bot", exact=True)

    await page.get_by_role("button", name="Настройки", exact=True).click()
    await pw.expect(sound_tab).to_have_attribute("aria-selected", "true")
    assert not reads
    await page.goto("/?twitch=" + outcome)
    await pw.expect(settings).to_be_visible()
    await pw.expect(twitch_tab).to_have_attribute("aria-selected", "true")
    await pw.expect(twitch_tab).to_be_focused()
    assert page.url.endswith("/")
    panel = settings.get_by_role("tabpanel", name="Twitch", exact=True)
    await pw.expect(panel.get_by_text("Канал test_channel подключён. Настройте награду.")).to_be_visible()
    if outcome == "denied":
        await pw.expect(panel.get_by_text("Подключение Twitch отменено.")).to_be_visible()
    title = panel.get_by_label("Название награды")
    await title.fill("Песня для эфира")

    await twitch_tab.press("ArrowRight")
    await pw.expect(bot_tab).to_be_focused()
    await pw.expect(settings.get_by_label("Адрес приёма событий")).to_be_visible()
    await pw.expect(panel).to_be_hidden()
    await bot_tab.press("Home")
    await pw.expect(sound_tab).to_be_focused()
    await pw.expect(settings.get_by_label("Сигнал готовности")).to_be_visible()
    await sound_tab.press("ArrowRight")
    await pw.expect(title).to_have_value("Песня для эфира")
    assert len(reads) == 1


async def open_editor_with_file(page):
    await page.locator("#request").fill("Песня про кота")
    await page.locator("#create-draft").click()
    await page.locator("#open-reference").click()
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(3 * 8000 * 2))
    await page.locator("#reference-title").evaluate("""(title, bytes) => {
        const transfer = new DataTransfer();
        transfer.items.add(new File([new Uint8Array(bytes)], "sample.wav", {type: "audio/wav"}));
        title.dispatchEvent(new DragEvent("dragover", {bubbles: true, cancelable: true, dataTransfer: transfer}));
        title.dispatchEvent(new DragEvent("drop", {bubbles: true, cancelable: true, dataTransfer: transfer}));
    }""", list(audio.getvalue()))
    return page


@pytest.fixture
async def editor_with_file(studio):
    return await open_editor_with_file(studio)


async def test_waveform_redraws_accent_when_system_palette_changes(studio):
    response = await studio.request.patch("/api/admin/settings", data={"changes": {
        "THEME": "system", "ACCENT_COLOR_DARK": "#aaccee", "ACCENT_COLOR_LIGHT": "#114466",
    }})
    assert response.ok
    await studio.emulate_media(color_scheme="dark")
    await studio.reload()
    await open_editor_with_file(studio)
    # Read a selection handle from the actual bitmap, which CSS alone cannot recolor.
    handle_matches = """rgb => {
        const ctx = document.querySelector('#waveform').getContext('2d');
        const pixel = ctx.getImageData(1, 1, 1, 1).data;
        return rgb.every((value, i) => pixel[i] === value) && pixel[3] === 255;
    }"""
    await studio.wait_for_function(handle_matches, arg=[170, 204, 238])
    await studio.emulate_media(color_scheme="light")
    await studio.wait_for_function(handle_matches, arg=[17, 68, 102])


async def test_reference_drop_on_heading_and_return_to_unsaved_selection(editor_with_file):
    page = editor_with_file
    play = page.get_by_role("button", name="Воспроизвести выделенный фрагмент")
    stop = page.get_by_role("button", name="Остановить прослушивание")
    await pw.expect(play).to_be_enabled()
    await pw.expect(stop).to_be_disabled()
    await play.click()
    await pw.expect(stop).to_be_enabled()
    await stop.click()
    await pw.expect(stop).to_be_disabled()
    await page.locator("#clip-start").fill("0,5")
    await page.locator("#clip-end").fill("2.8")
    await page.locator("#clip-end").press("Tab")
    await page.mouse.click(2, 2)
    warning = page.get_by_role("dialog", name="Изменения не сохранятся")
    await pw.expect(warning).to_be_visible()
    await page.keyboard.press("Escape")
    await pw.expect(warning).to_be_hidden()
    await pw.expect(page.locator("#clip-start")).to_have_value("0,5")
    await pw.expect(page.locator("#clip-end")).to_have_value("2,8")
    await pw.expect(page.locator("#clip-duration")).to_contain_text("2,3")
    await page.locator("#apply-reference").click()
    await pw.expect(page.locator("#reference-dialog")).to_be_hidden()
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "true")
    await page.locator("#open-reference").click()
    await pw.expect(play).to_be_enabled()
    await pw.expect(page.locator("#clip-duration")).to_have_text("2,3")
    await page.locator("#waveform").click()
    await pw.expect(stop).to_be_enabled()
    await pw.expect(page.locator("#ref-playhead")).to_be_visible()
    # Auditioning the attached clip leaves its selection unchanged.
    await page.mouse.click(2, 2)
    await pw.expect(page.locator("#reference-dialog")).to_be_hidden()
    await page.locator("#open-reference").click()
    await pw.expect(play).to_be_enabled()
    await page.locator("#clip-end").fill("1,0")
    await page.mouse.click(2, 2)
    await warning.get_by_role("button", name="Закрыть без сохранения").click()
    await page.locator("#open-reference").click()
    await pw.expect(page.locator("#clip-end")).to_have_value("2,3")
    await page.keyboard.press("Escape")
    await page.locator("#remove-reference").click()
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "false")


async def test_yue_hides_reference_controls_and_preserves_ace_selection(editor_with_file):
    page = editor_with_file
    opener = page.locator("#open-reference")
    apply = page.locator("#apply-reference")
    await page.locator("#preset-name").fill("Вальс")

    async def switch(engine):
        response = await page.request.patch("/api/admin/settings", data={"changes": {"MUSIC_ENGINE": engine}})
        assert response.ok, await response.text()
        await pw.expect(page.locator("#active-engine")).to_contain_text("YuE2" if engine == "yue2" else "ACE-Step")

    # A switch in another tab cannot discard a pending selection or attach it to YuE2.
    await switch("yue2")
    await pw.expect(opener).to_be_hidden()
    await pw.expect(page.locator("#reference-row")).to_be_hidden()
    await pw.expect(page.locator("#ref-engine-hint")).to_be_visible()
    await pw.expect(apply).to_be_hidden()
    await switch("ace_step")
    await pw.expect(page.locator("#preset-name")).to_have_value("Вальс")
    await apply.click()
    await pw.expect(page.locator("#reference-dialog")).to_be_hidden()
    await switch("yue2")
    await pw.expect(opener).to_be_hidden()
    await pw.expect(page.locator("#ref-label")).to_have_text("Аудиореференс ACE-Step «Вальс»")
    await switch("ace_step")
    await pw.expect(opener).to_be_visible()
    await pw.expect(opener).to_have_attribute("data-selected", "true")
    await switch("yue2")
    await page.get_by_role("button", name="Убрать аудиореференс").click()
    await pw.expect(page.locator("#reference-row")).to_be_hidden()
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    state = await (await page.request.get("/api/state")).json()
    assert state["drafts"][0]["reference_id"] is None


async def test_retry_attaching_a_preset_after_draft_save_fails(editor_with_file):
    page = editor_with_file
    await page.locator("#preset-name").fill("Пример")
    await page.route("**/api/drafts/*", lambda route: route.fulfill(
        status=503, json={"detail": "Не удалось сохранить черновик."}
    ), times=1)
    await page.locator("#apply-reference").click()
    await pw.expect(page.locator("#ref-error")).to_be_visible()
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "false")
    await page.locator("#apply-reference").click()
    await pw.expect(page.locator("#reference-dialog")).to_be_hidden()
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "true")
    state = await (await page.request.get("/api/state")).json()
    assert [preset["id"] for preset in state["presets"]] == [state["drafts"][0]["reference_id"]]


async def test_failed_regeneration_preserves_lyrics_edited_just_before_confirmation(studio, upstream):
    page = studio
    await page.locator("#request").fill("Песня для эфира")
    await page.locator("#create-draft").click()
    lyrics = "[Verse]\nСтример исправил этот куплет"
    await page.locator("#brief-lyrics").fill(lyrics)
    upstream.reject = True
    await page.locator("#regen-draft").click()
    await page.locator("#confirm-accept").click()
    await pw.expect(page.locator("#error")).to_contain_text("Запрос отклонён")
    await pw.expect(page.locator("#brief-lyrics")).to_have_value(lyrics)
    state = await (await page.request.get("/api/state")).json()
    assert state["drafts"][0]["brief"]["lyrics"] == lyrics
    assert state["jobs"] == [] and not upstream.submissions


async def test_regenerate_keeps_reference_detached_with_an_incomplete_brief(editor_with_file):
    page = editor_with_file
    await page.locator("#apply-reference").click()
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "true")
    await page.locator("#brief-bpm").fill("")
    await page.locator("#remove-reference").click()
    await page.locator("#regen-draft").click()
    await page.locator("#confirm-accept").click()
    await pw.expect(page.locator("#brief-bpm")).to_have_value("115")
    await pw.expect(page.locator("#open-reference")).to_have_attribute("data-selected", "false")
    state = await (await page.request.get("/api/state")).json()
    assert state["drafts"][0]["reference_id"] is None
