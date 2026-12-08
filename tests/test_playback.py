"""Browser acceptance for notification sounds and playback of completed songs."""

import asyncio
import json
import re

import pytest

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def submit_song(page, title, lyrics=None):
    await page.locator("#request").fill(title)
    await page.locator("#create-draft").click()
    if lyrics is not None:
        await pw.expect(page.locator("#lyric-review-status")).to_have_text("Рисков в тексте не найдено")
        await page.locator("#brief-lyrics").fill(lyrics)
    await page.locator("#approve-draft").click()
    await pw.expect(page.locator("#draft-panel")).to_be_hidden()


async def configure_audio(page, sound, autoplay):
    await page.locator("#open-settings").click()
    await page.locator("#setting-sound").select_option(sound)
    await page.locator("#setting-autoplay").set_checked(autoplay)
    await page.get_by_role("button", name="Сохранить", exact=True).click()
    await pw.expect(page.locator("#settings-dialog")).to_be_hidden()


# Observe the native player and Web Audio graph while letting both produce audio.
AUDIO_OBSERVER = """() => {
    window.heard = {notes: [], tracks: []};
    const player = document.querySelector("#player");
    player.addEventListener("play", () => heard.tracks.push(document.querySelector("#player-title").textContent));
    const start = OscillatorNode.prototype.start;
    OscillatorNode.prototype.start = function(...args) {
        heard.notes.push(this.frequency.value);
        return start.apply(this, args);
    };
}"""


async def test_admin_can_listen_to_another_studio_without_announcing_its_completion(studio, upstream):
    settings = await studio.request.patch("/api/admin/settings", data={"changes": {"COST_MULTIPLIER": "2.5"}})
    assert settings.ok
    credentials = {"username": "radio", "password": "radio-password"}
    assert (await studio.request.post("/api/admin/users", data=credentials)).status == 201
    artist = await studio.context.browser.new_page(base_url=studio.url)
    title = "Заявка слушателя"
    lyrics = "Первый снег летит"
    upstream.held_tasks.add(1)
    try:
        assert (await artist.request.post("/login", form=credentials)).ok
        await artist.goto("/")
        await configure_audio(studio, "bell", True)
        await studio.evaluate(AUDIO_OBSERVER)
        await submit_song(artist, title, "[Verse]\n" + lyrics)
        row = studio.locator(".history-row").filter(has_text=title)
        own_row = artist.locator(".history-row").filter(has_text=title)
        costs = "Стоимость: текст $0,0012, проверки $0,0001, музыка $0,00, ВСЕГО $0,0013"
        marked_costs = "Стоимость: текст $0,003, проверки $0,00025, музыка $0,00, ВСЕГО $0,00325"
        await pw.expect(row.locator(".history-owner")).to_contain_text("radio")
        for track, expected in ((row, costs), (own_row, marked_costs)):
            await pw.expect(track.locator(".history-metrics")).to_contain_text(expected)
            await pw.expect(track.locator(".history-metrics")).not_to_contain_text("Токены")
        await pw.expect(studio.locator("#queue-count")).to_have_text("0")
        await pw.expect(artist.locator("#queue-count")).to_have_text("1")
        await row.locator(".history-details > summary").click()
        await pw.expect(row.locator(".history-lyrics")).to_contain_text(lyrics)
        await pw.expect(row.locator(".history-tokens")).to_have_text("Токены OpenRouter — 230")
        await own_row.locator(".history-details > summary").click()
        await pw.expect(own_row.locator(".history-lyrics")).to_contain_text(lyrics)
        await pw.expect(own_row.locator(".history-tokens")).to_have_count(0)
        upstream.held_tasks.remove(1)
        listen = row.get_by_role("button", name="Слушать")
        await pw.expect(listen).to_be_visible(timeout=10000)
        await pw.expect(row.get_by_role("link", name="Скачать")).to_be_visible()
        await pw.expect(row.get_by_role("button", name="Ещё вариант")).to_have_count(0)
        await pw.expect(row.get_by_role("button", name="Удалить")).to_have_count(0)
        await pw.expect(studio.locator("#ready-notice")).to_be_hidden()
        await pw.expect(studio.locator("#clear-history")).to_be_hidden()
        assert await studio.evaluate("heard") == {"notes": [], "tracks": []}

        await listen.click()
        await pw.expect(studio.locator("#player-lyrics-content")).to_have_text(lyrics)
        await studio.evaluate("refresh()")
        await pw.expect(studio.locator("#player-title")).to_have_text(title)
        assert await studio.evaluate("heard.tracks") == [title]

        await submit_song(studio, "Своя заявка")
        await pw.expect(studio.locator("#history-count")).to_have_text("2")
        await pw.expect(artist.locator("#history-count")).to_have_text("1")
        await studio.locator("#clear-history").click()
        await studio.locator("#confirm-accept").click()
        await pw.expect(studio.locator("#history-count")).to_have_text("1")
        await pw.expect(row).to_be_visible()
        await pw.expect(artist.locator(".history-row")).to_contain_text(title)
    finally:
        upstream.held_tasks.discard(1)
        await artist.close()


async def test_manual_playback_keeps_three_completions_in_order_across_mode_changes(studio, upstream):
    page = studio
    upstream.held_tasks.update({1, 2, 3})
    await configure_audio(page, "bell", False)
    await page.evaluate(AUDIO_OBSERVER)
    await submit_song(page, "Первая")
    await submit_song(page, "Вторая")
    await submit_song(page, "Третья")
    # A browser can suspend the audio context between approval and completion.
    await page.evaluate("audioEngine().suspend()")
    upstream.held_tasks.remove(1)
    player = page.locator("#player")
    title = page.locator("#player-title")
    await pw.expect(title).to_have_text("Первая", timeout=10000)
    assert await player.evaluate("p => p.paused")
    await page.wait_for_function("heard.notes.length === 1", timeout=3000)
    assert await page.evaluate("heard") == {"notes": [880], "tracks": []}

    upstream.held_tasks.remove(2)
    await page.wait_for_function("heard.notes.length === 2", timeout=10000)
    await pw.expect(title).to_have_text("Первая")
    assert await page.evaluate("heard") == {"notes": [880, 880], "tracks": []}

    await player.evaluate("p => {p.defaultPlaybackRate = 0.25; p.playbackRate = 0.25}")
    await player.press("Space")
    await page.wait_for_function("document.querySelector('#player').currentTime > 0")
    await player.evaluate("p => p.pause()")
    upstream.held_tasks.remove(3)
    await page.wait_for_function("heard.notes.length === 3", timeout=10000)
    await pw.expect(title).to_have_text("Первая")
    assert await player.evaluate("p => p.paused")
    assert await page.evaluate("heard") == {"notes": [880, 880, 880], "tracks": ["Первая"]}

    await player.press("Space")
    await player.evaluate("p => {p.currentTime = p.duration - 0.05; p.playbackRate = 1}")
    await pw.expect(title).to_have_text("Вторая")
    assert await player.evaluate("p => p.paused")
    await configure_audio(page, "bell", True)
    await page.wait_for_function("heard.tracks.at(-1) === 'Вторая'")
    await configure_audio(page, "bell", False)
    await player.evaluate("p => {p.currentTime = p.duration - 0.05; p.playbackRate = 1}")
    await pw.expect(title).to_have_text("Третья")
    assert await player.evaluate("p => p.paused")
    assert await page.evaluate("heard") == {"notes": [880, 880, 880], "tracks": ["Первая", "Первая", "Вторая"]}


async def test_autoplay_notifies_and_starts_new_song_when_previous_song_is_paused(studio, upstream):
    page = studio
    upstream.held_tasks.add(2)
    await configure_audio(page, "bell", True)
    player = page.locator("#player")
    await player.evaluate("p => {p.defaultPlaybackRate = 0.25; p.playbackRate = 0.25}")
    await submit_song(page, "Прошлый трек")
    await page.wait_for_function("document.querySelector('#player').currentTime > 0", timeout=10000)
    await player.evaluate("p => p.pause()")
    assert await player.evaluate("p => p.paused && !p.ended")
    await page.evaluate(AUDIO_OBSERVER)

    await page.evaluate("audioEngine().suspend()")
    await page.locator("#player-title").click()
    await page.wait_for_function("audioEngine().state === 'running'")
    await submit_song(page, "Новая песня")
    upstream.held_tasks.remove(2)
    await page.wait_for_function("heard.notes.length > 0", timeout=10000)
    await page.wait_for_function("heard.tracks.includes('Новая песня')", timeout=5000)
    await pw.expect(page.locator("#ready-notice")).to_have_text("Готов трек «Новая песня».")
    assert await page.evaluate("heard") == {"notes": [880], "tracks": ["Новая песня"]}


async def test_autoplay_keeps_pause_until_new_completion_then_plays_oldest_waiting(studio, upstream):
    page = studio
    upstream.held_tasks.add(3)
    await configure_audio(page, "bell", True)
    await page.evaluate(AUDIO_OBSERVER)
    player = page.locator("#player")
    await player.evaluate("p => { p.loop = true; }")
    await submit_song(page, "Играет")
    await page.wait_for_function("heard.tracks.length === 1", timeout=10000)
    await submit_song(page, "Первая в очереди")
    await pw.expect(page.locator("#ready-notice")).to_have_text("Готов трек «Первая в очереди».", timeout=10000)
    await player.evaluate("p => p.pause()")
    await submit_song(page, "Вторая в очереди")
    await page.evaluate("refresh()")
    assert await player.evaluate("p => p.paused")
    assert await page.evaluate("heard.tracks") == ["Играет"]

    # A browser can deny Web Audio while allowing the native player to run.
    await page.evaluate("""async () => {
        const context = audioEngine();
        await context.suspend();
        context.resume = async () => { throw new DOMException("Sound blocked", "NotAllowedError"); };
    }""")
    upstream.held_tasks.remove(3)
    notice = page.locator("#ready-notice")
    await pw.expect(notice).to_have_text("Готов трек «Вторая в очереди».", timeout=10000)
    await pw.expect(notice).to_be_visible()
    await page.wait_for_function("heard.tracks.length === 2")
    assert await page.evaluate("heard") == {"notes": [880, 880], "tracks": ["Играет", "Первая в очереди"]}


async def test_autoplay_preserves_fifo_when_completion_times_go_backwards(studio):
    page = studio
    await configure_audio(page, "off", True)
    await page.evaluate(AUDIO_OBSERVER)

    async def report_completions_together(route):
        state = await (await route.fetch()).json()
        ready = [job for job in state["jobs"] if job["status"] == "ready"]
        if len(ready) == 2:
            # The clock moved back between songs, while the server kept FIFO order.
            ready[1]["ready_at"] = ready[0]["ready_at"] - 1
        else:
            # Simulate a poll that sees both completions for the first time.
            state["jobs"] = [job for job in state["jobs"] if job["status"] != "ready"]
        state["history"] = state["jobs"]
        await route.fulfill(json=state)

    await page.route("**/api/state", report_completions_together)
    await submit_song(page, "Первая")
    await submit_song(page, "Вторая")
    await page.wait_for_function(
        "heard.tracks.length === 2 && document.querySelector('#player').ended", timeout=15000
    )
    assert await page.evaluate("heard") == {"notes": [], "tracks": ["Первая", "Вторая"]}


async def test_reload_recovers_a_completion_without_replaying_history(studio, upstream):
    page = studio
    await configure_audio(page, "bell", True)
    upstream.held_tasks.add(1)
    await submit_song(page, "Во время перезагрузки")
    await pw.expect(page.locator("#queue-count")).to_have_text("1")
    await page.goto("about:blank")
    upstream.held_tasks.clear()
    async with asyncio.timeout(10):
        while True:
            state = await (await page.request.get("/api/state")).json()
            if state["jobs"][0]["status"] == "ready":
                break
            await asyncio.sleep(0.05)
    await page.add_init_script(f'document.addEventListener("DOMContentLoaded", {AUDIO_OBSERVER})')
    await page.goto("/")
    await pw.expect(page.locator("#player-title")).to_have_text("Во время перезагрузки")
    # A fresh document may need a user gesture before the browser allows audio.
    await page.locator("#player-title").click()
    await page.wait_for_function("heard.notes.length === 1", timeout=3000)
    assert await page.evaluate("heard.notes") == [880]
    # A second reload sees the same completed job as history.
    await page.reload()
    await pw.expect(page.locator("#history-count")).to_have_text("1")
    await pw.expect(page.locator("#ready-notice")).to_be_hidden()
    await pw.expect(page.locator("#player")).not_to_have_attribute("src", re.compile(".+"))
    assert await page.evaluate("heard") == {"notes": [], "tracks": []}


async def test_history_and_player_share_approved_lyrics_across_track_changes(studio, upstream):
    page = studio
    await configure_audio(page, "off", False)
    lyrics = "[Verse - quiet]\nЛапы в руки (пора)\n\n[Chorus]\n[shout] Вместе!"
    first_read = asyncio.Event()
    release = asyncio.Event()
    reads = []

    async def delay_first_detail(route):
        reads.append(route.request.url)
        if len(reads) == 1:
            first_read.set()
            await release.wait()
        await route.continue_()

    await page.route("**/api/history/*", delay_first_detail)
    try:
        await submit_song(page, "Авторский текст", lyrics)
        await asyncio.wait_for(first_read.wait(), timeout=15)
        first = page.locator(".history-row").filter(has_text="Авторский текст")
        await first.locator(".history-details > summary").click()
        await submit_song(page, "Другой трек", "[Intro]\nПесня льётся")
        second = page.locator(".history-row").filter(has_text="Другой трек")
        await second.get_by_role("button", name="Слушать").click()
        display = page.locator("#player-lyrics-content")
        await pw.expect(display).to_have_text("Песня льётся")
        release.set()
        await pw.expect(first.get_by_text("Текст для ACE-Step", exact=True)).to_be_visible()
        assert await first.locator(".history-lyrics .song-text").text_content() == lyrics
        await pw.expect(display).to_have_text("Песня льётся")
        await pw.expect(first.locator(".history-content")).to_contain_text("vocal_language")
        brief = first.locator(".history-brief")
        for label, value in (("Темп черновика", "115 BPM"), ("Длительность", "Авто"), ("Язык вокала", "Русский"),
                             ("Режим", "Вокал")):
            await pw.expect(brief.get_by_text(label, exact=True).locator("+ dd")).to_have_text(value)
        await first.locator(".generation-payload > summary").click()
        payload = json.loads(await first.locator(".generation-payload pre").inner_text())
        assert payload == upstream.submissions[0]
        assert payload["time_signature"] == "4" and "audio_duration" not in payload
        await pw.expect(first.locator(".history-metrics")).to_contain_text("Трек 0:02")
        # Only the draft and its initial lyric review were requested.
        await pw.expect(first.locator(".history-tokens")).to_have_text("Токены OpenRouter — 230")
        await pw.expect(first.locator(".history-metrics")).to_contain_text(
            "Стоимость: текст $0,0012, проверки $0,0001, музыка $0,00, ВСЕГО $0,0013")
        await first.get_by_role("button", name="Слушать").click()
        await pw.expect(page.locator("#player-title")).to_have_text("Авторский текст")
        assert await display.text_content() == "Лапы в руки (пора)\n\nВместе!"
        assert len(reads) == len(set(reads)) == 2
        await first.get_by_role("button", name="Удалить").click()
        await page.locator("#confirm-accept").click()
        await pw.expect(first).to_have_count(0)
        await pw.expect(display).to_have_text("Песня льётся")
    finally:
        release.set()


async def test_history_distinguishes_free_tiny_and_unreported_costs(studio):
    page = studio
    initial = await (await page.request.get("/api/state")).json()
    job = {"status": "failed", "created_at": 1700000000, "deletable": True, "elapsed_seconds": 3}
    initial["history"] = [
        {**job, "id": "legacy", "request": "Старая заявка",
         "costs": {"text": None, "reviews": None, "music": "0", "total": "0.0013"}},
        {**job, "id": "free", "request": "Бесплатная модель",
         "costs": {"text": "0", "reviews": "0", "music": "0", "total": "0"}},
        {**job, "id": "tiny", "request": "Малая стоимость",
         "costs": {"text": "0.000000001", "reviews": "0", "music": "0", "total": "0.000000001"}},
    ]
    await page.route("**/api/state", lambda route: route.fulfill(json=initial))
    await page.reload()
    metrics = page.locator(".history-metrics")
    await pw.expect(metrics.nth(2)).to_contain_text(
        "Стоимость: текст нет данных, проверки нет данных, музыка $0,00, ВСЕГО $0,0013")
    await pw.expect(metrics.nth(1)).to_contain_text("Стоимость: текст $0,00, проверки $0,00, музыка $0,00, ВСЕГО $0,00")
    await pw.expect(metrics.nth(0)).to_contain_text("Стоимость: текст < $0,00000001")


async def test_history_keeps_open_entry_and_focus_while_job_finishes(studio, upstream):
    page = studio
    upstream.held_tasks.add(1)
    await submit_song(page, "Уже в истории", "[Verse]\nСтрока до подтверждения")
    row = page.locator(".history-row").filter(has_text="Уже в истории")
    await pw.expect(page.locator("#history-count")).to_have_text("1")
    await pw.expect(row.get_by_role("button", name="Удалить")).to_have_count(0)
    summary = row.locator(".history-details > summary")
    await summary.click()
    await pw.expect(row.locator(".history-lyrics .song-text")).to_have_text("[Verse]\nСтрока до подтверждения")
    upstream.held_tasks.remove(1)
    await pw.expect(row.get_by_role("link", name="Скачать")).to_be_visible(timeout=10000)
    await pw.expect(row.locator(".history-status")).to_have_text("Готово")
    await pw.expect(summary).to_be_focused()
    await pw.expect(row.locator(".history-details")).to_have_attribute("open", "")


async def test_history_variant_opens_editable_copy_without_ordering_audio(studio, upstream):
    page = studio
    upstream.held_tasks.add(1)
    await submit_song(page, "Разные припевы", "[Chorus]\nПервый")
    original = page.locator(".history-row").first
    await original.get_by_role("button", name="Ещё вариант").click()
    await pw.expect(page.locator("#brief-lyrics")).to_have_value("[Chorus]\nПервый")
    assert upstream.drafts == 1
    await pw.expect(page.locator("#history-count")).to_have_text("1")
    await page.locator("#brief-lyrics").fill("[Chorus]\nДругой")
    await page.locator("#approve-draft").click()
    await pw.expect(page.locator("#history-count")).to_have_text("2")
    assert upstream.drafts == 1
    rows = page.locator(".history-row")
    for index, lyrics in enumerate(("[Chorus]\nДругой", "[Chorus]\nПервый")):
        await rows.nth(index).locator(".history-details > summary").click()
        await pw.expect(rows.nth(index).locator(".history-lyrics .song-text")).to_have_text(lyrics)


async def test_instrumental_history_keeps_chosen_meter_and_fixed_duration(studio, upstream):
    upstream.instrumental = True
    await studio.locator("#request").fill("Джазовое соло")
    await studio.locator("#create-draft").click()
    await studio.locator("#brief-duration").fill("75")
    await studio.locator("#brief-time").select_option("3")
    await studio.locator("#approve-draft").click()
    await studio.locator(".history-details > summary").click()
    brief = studio.locator(".history-brief")
    await pw.expect(brief).to_contain_text("Инструментал")
    await pw.expect(brief.get_by_text("Размер", exact=True).locator("+ dd")).to_contain_text("3")
    await pw.expect(brief.get_by_text("Длительность", exact=True).locator("+ dd")).to_contain_text("75")
    await studio.locator(".generation-payload > summary").click()
    payload = json.loads(await studio.locator(".generation-payload pre").inner_text())
    await pw.expect(studio.locator(".history-listen")).to_be_visible(timeout=10000)
    assert upstream.submissions == [payload]
    assert payload["lyrics"] == "[Instrumental]" and payload["vocal_language"] == "unknown"


async def test_player_lyrics_start_collapsed_and_stay_collapsed_across_songs(studio):
    page = studio
    await submit_song(page, "Первый трек", "[Verse]\nПервый куплет")
    text = page.locator("#player-lyrics-content")
    toggle = page.locator("#player-lyrics summary")
    await pw.expect(text).to_have_text("Первый куплет")
    await pw.expect(toggle).to_be_visible()
    await pw.expect(text).to_be_hidden()
    player = page.locator("#player")
    await player.evaluate("p => { p.currentTime = 0.5; }")
    await toggle.click()
    await pw.expect(text).to_be_visible()
    await toggle.click()
    await pw.expect(text).to_be_hidden()
    assert await player.evaluate("p => p.paused && p.currentTime >= 0.49")
    await submit_song(page, "Второй трек", "[Verse]\nДругой куплет")
    row = page.locator(".history-row").filter(has_text="Второй трек")
    await row.get_by_role("button", name="Слушать").click()
    await pw.expect(text).to_be_hidden()
    await toggle.press("Enter")
    await pw.expect(text).to_be_visible()
    await pw.expect(text).to_have_text("Другой куплет")


async def test_history_play_button_stops_and_tracks_the_current_song(studio):
    page = studio
    await configure_audio(page, "off", False)
    await submit_song(page, "Первый трек")
    await submit_song(page, "Второй трек")
    player = page.locator("#player")
    await player.evaluate("p => { p.loop = true; }")
    first = page.locator(".history-row").filter(has_text="Первый трек")
    second = page.locator(".history-row").filter(has_text="Второй трек")
    play_first = first.get_by_role("button", name="Слушать", exact=True)
    stop_first = first.get_by_role("button", name="Остановить", exact=True)
    play_second = second.get_by_role("button", name="Слушать", exact=True)
    stop_second = second.get_by_role("button", name="Остановить", exact=True)

    await play_first.click(timeout=10000)
    await pw.expect(stop_first).to_be_visible()
    await pw.expect(stop_first.locator(".stop-icon")).to_be_visible()
    await pw.expect(stop_first).to_be_focused()
    await page.evaluate("refresh()")
    await pw.expect(stop_first).to_be_visible()
    await page.wait_for_function("document.querySelector('#player').currentTime > 0.1")
    await stop_first.click()
    await pw.expect(play_first).to_be_visible()
    assert await player.evaluate("p => p.paused && p.currentTime === 0")

    await play_first.click()
    await pw.expect(stop_first).to_be_visible()
    await play_second.click(timeout=10000)
    await pw.expect(play_first).to_be_visible()
    await pw.expect(stop_second).to_be_visible()
    await pw.expect(page.locator("#player-title")).to_have_text("Второй трек")

    await player.evaluate("p => p.pause()")
    await pw.expect(play_second).to_be_visible()
    await player.evaluate("p => p.play()")
    await pw.expect(stop_second).to_be_visible()
    await player.evaluate("p => { p.loop = false; p.currentTime = p.duration - 0.05; }")
    await pw.expect(play_second).to_be_visible()
    assert await player.evaluate("p => p.ended")
