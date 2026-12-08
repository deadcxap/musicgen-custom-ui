"""Browser coverage for global settings, private studios and account management."""

import io
from urllib.parse import urlsplit

import pytest
from PIL import Image

from app.runtime_settings import DEFAULTS

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def test_admin_edits_branding_catalog_and_external_override(studio):
    page = studio
    await page.goto("/admin")
    await page.get_by_role("tab", name="Подключения").click()
    key = page.get_by_label("Ключ API ACE-Step")
    model = page.get_by_label("Модель для черновиков")
    for field in (key, model):
        await pw.expect(field).to_have_value("")
        await pw.expect(field).to_have_attribute("placeholder", "Внешнее значение")
    await model.fill("demo/alternative")
    await page.get_by_role("link", name="Вернуться в пульт").click()
    await pw.expect(page.get_by_role("dialog", name="Покинуть настройки?")).to_be_visible()
    await page.get_by_role("button", name="Отмена", exact=True).click()
    async with page.expect_request(lambda r: r.url.endswith("/api/admin/settings") and r.method == "PATCH") as request:
        await page.get_by_role("button", name="Сохранить настройки").click()
    assert (await request.value).post_data_json == {"changes": {"OPENROUTER_MODEL": "demo/alternative"}}
    await pw.expect(page.locator("#save-status")).to_have_text("Настройки сохранены")
    await page.locator('[data-reset="OPENROUTER_MODEL"]').click()
    await page.get_by_role("button", name="Сохранить настройки").click()
    await pw.expect(page.locator("#source-OPENROUTER_MODEL")).to_have_text("Внешнее значение")

    await page.get_by_role("tab", name="Оформление").click()
    await page.get_by_label("Название проекта").fill("Вечернее радио")
    await page.get_by_label("Подпись проекта").fill("Музыкальная редакция")
    await page.get_by_label("Цветовая тема").select_option("light")
    logo = io.BytesIO()
    Image.new("RGB", (4, 4), (80, 120, 40)).save(logo, "PNG")
    await page.get_by_label("Логотип", exact=True).set_input_files({
        "name": "radio.png", "mimeType": "image/png", "buffer": logo.getvalue(),
    })
    await pw.expect(page.get_by_alt_text("Предпросмотр логотипа")).to_be_visible()
    await page.get_by_role("tab", name="Каталог").click()
    await page.get_by_label("По одной подсказке в строке").fill("Песня о лесном фестивале")
    await page.get_by_role("button", name="Добавить жанр").click()
    await page.get_by_label("Название жанра", exact=True).fill("Редакция")
    await page.get_by_label("Название поджанра", exact=True).fill("Эфирный вальс")
    await page.get_by_label("Темп, BPM").fill("96")
    await page.get_by_label("Размер", exact=True).select_option("3")
    await page.get_by_label("Описание звучания для генератора").fill("studio waltz, gentle piano, cello")
    await page.get_by_role("button", name="Сохранить настройки").click()
    await pw.expect(page.locator("html")).to_have_attribute("data-theme", "light")
    await pw.expect(page.locator("#save-status")).to_have_text("Настройки сохранены")
    await page.get_by_role("link", name="Вернуться в пульт").click()
    await pw.expect(page.locator(".brand")).to_contain_text("Вечернее радио")
    await pw.expect(page.locator(".brand")).to_contain_text("Музыкальная редакция")
    await pw.expect(page.locator(".brand img")).to_be_visible()
    assert (await page.locator("#song-catalog").evaluate("s => JSON.parse(s.textContent)"))["examples"] == [
        "Песня о лесном фестивале",
    ]
    await page.locator("#request").fill("Тестовая песня")
    await page.locator("#create-draft").click()
    await page.get_by_label("Жанр", exact=True).select_option(label="Редакция")
    await page.get_by_label("Поджанр", exact=True).select_option(label="Эфирный вальс")
    await page.get_by_role("button", name="Подставить стиль").click()
    await pw.expect(page.get_by_label("Темп, BPM")).to_have_value("96")
    await pw.expect(page.locator("#brief-time")).to_have_value("3")


async def test_admin_can_change_and_reset_lyric_review_settings_independently(studio):
    await studio.goto("/admin#connections")
    model = studio.get_by_label("Модель для проверки текста", exact=True)
    effort = studio.get_by_label("Глубина рассуждения для проверки текста", exact=True)
    save = studio.get_by_role("button", name="Сохранить настройки")
    await pw.expect(model).to_have_value(DEFAULTS["OPENROUTER_REVIEW_MODEL"])
    await pw.expect(effort).to_have_value(DEFAULTS["OPENROUTER_REVIEW_REASONING_EFFORT"])
    await pw.expect(studio.locator("#source-OPENROUTER_REVIEW_MODEL")).to_have_text("По умолчанию")
    await model.fill("demo/reviewer")
    await effort.select_option("minimal")
    async with studio.expect_request(lambda r: r.url.endswith("/api/admin/settings") and r.method == "PATCH") as request:
        await save.click()
    assert (await request.value).post_data_json == {"changes": {
        "OPENROUTER_REVIEW_MODEL": "demo/reviewer", "OPENROUTER_REVIEW_REASONING_EFFORT": "minimal",
    }}
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await studio.reload()
    await pw.expect(model).to_have_value("demo/reviewer")
    await pw.expect(effort).to_have_value("minimal")
    await pw.expect(studio.get_by_label("Модель для черновиков", exact=True)).to_have_attribute("placeholder", "Внешнее значение")
    await pw.expect(studio.get_by_label("Глубина рассуждения для черновиков", exact=True)).to_have_value("low")

    await studio.locator('[data-reset="OPENROUTER_REVIEW_REASONING_EFFORT"]').click()
    await save.click()
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await pw.expect(model).to_have_value("demo/reviewer")
    await pw.expect(effort).to_have_value(DEFAULTS["OPENROUTER_REVIEW_REASONING_EFFORT"])
    await pw.expect(studio.locator("#source-OPENROUTER_REVIEW_REASONING_EFFORT")).to_have_text("По умолчанию")
    await model.fill("")
    async with studio.expect_request(lambda r: r.url.endswith("/api/admin/settings") and r.method == "PATCH") as reset:
        await save.click()
    assert (await reset.value).post_data_json == {"changes": {"OPENROUTER_REVIEW_MODEL": None}}
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await pw.expect(model).to_have_value(DEFAULTS["OPENROUTER_REVIEW_MODEL"])


async def test_admin_can_save_and_reset_the_cost_multiplier(studio):
    await studio.goto("/admin#connections")
    multiplier = studio.get_by_label("Множитель стоимости", exact=True)
    save = studio.get_by_role("button", name="Сохранить настройки")
    await pw.expect(multiplier).to_have_value("1")
    await multiplier.fill("2,5")
    await save.click()
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await studio.reload()
    await pw.expect(multiplier).to_have_value("2.5")
    await studio.locator('[data-reset="COST_MULTIPLIER"]').click()
    await save.click()
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await pw.expect(multiplier).to_have_value("1")


async def test_custom_accents_follow_the_system_theme_across_pages(studio):
    await studio.goto("/admin")
    await studio.get_by_label("Цветовая тема").select_option("system")
    await studio.locator("[data-setting=ACCENT_COLOR_DARK] button[data-color='#b3a5ff']").click()
    assert (await studio.locator("#ACCENT_COLOR_DARK").input_value()).lower() == "#b3a5ff"
    await studio.locator("#ACCENT_COLOR_LIGHT").fill("#ffffff")
    await studio.locator("#ACCENT_COLOR_DARK").fill("#112233")
    await studio.get_by_role("button", name="Сохранить настройки").click()
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await studio.mouse.move(0, 0)

    async def check_button(button):
        for scheme, background, foreground in [
            ("light", "rgb(255, 255, 255)", "rgb(0, 0, 0)"),
            ("dark", "rgb(17, 34, 51)", "rgb(255, 255, 255)"),
        ]:
            await studio.emulate_media(color_scheme=scheme)
            await pw.expect(button).to_have_css("background-color", background)
            await pw.expect(button).to_have_css("color", foreground)

    await check_button(studio.get_by_role("button", name="Сохранить настройки"))
    await studio.get_by_role("link", name="Вернуться в пульт").click()
    create = studio.get_by_role("button", name="Создать черновик")
    await check_button(create)
    await studio.locator("#request").focus()
    await pw.expect(studio.locator("#request")).to_have_css("outline-style", "solid")
    for scheme in ("light", "dark"):
        await studio.emulate_media(color_scheme=scheme)
        fill, edge = await create.evaluate(
            "b => [getComputedStyle(b).backgroundColor, getComputedStyle(b).borderTopColor]")
        assert edge != fill
        await pw.expect(studio.locator("#request")).to_have_css("outline-color", edge)
        await pw.expect(studio.locator("#player-lyrics summary")).to_have_css("color", edge)
    await studio.get_by_role("button", name="Выйти").click()
    await check_button(studio.get_by_role("button", name="Войти"))


async def test_admin_manages_user_in_dialogs(studio):
    page = studio
    await page.goto("/admin#users")
    await page.get_by_role("button", name="Создать пользователя").click()
    dialog = page.locator("#account-dialog")
    await dialog.get_by_label("Логин").fill("radio")
    await dialog.get_by_role("button", name="Закрыть").click()
    await pw.expect(page.locator("#admin-confirm")).to_be_visible()
    await page.get_by_role("button", name="Отмена", exact=True).click()
    await dialog.get_by_label("Новый пароль").fill("first-password")
    await dialog.get_by_role("button", name="Создать", exact=True).click()
    row = page.locator("#account-list li").filter(has_text="radio")
    await pw.expect(row).to_be_visible()

    origin = urlsplit(page.url)
    operator = await page.context.browser.new_page(base_url=f"{origin.scheme}://{origin.netloc}")
    try:
        await operator.goto("/login")
        await operator.get_by_label("Логин").fill("radio")
        await operator.get_by_label("Пароль").fill("first-password")
        await operator.get_by_role("button", name="Войти").click()
        await pw.expect(operator.get_by_role("heading", name="Пульт эфира")).to_be_visible()
        assert (await operator.request.get("/api/admin/settings")).status == 403
        await pw.expect(operator.get_by_text("Глобальные настройки", exact=True)).to_have_count(0)
        await row.get_by_role("button", name="Сменить пароль").click()
        await dialog.get_by_label("Новый пароль").fill("second-password")
        await dialog.get_by_role("button", name="Сменить пароль").click()
        await pw.expect(page.locator("#accounts-status")).to_have_text("Пароль изменён")
        assert (await operator.request.get("/api/state")).status == 401
        await row.get_by_role("button", name="Удалить").click()
        await page.get_by_role("button", name="Удалить пользователя", exact=True).click()
        await pw.expect(row).to_have_count(0)
    finally:
        await operator.close()


async def test_switching_accounts_isolates_request_text_in_open_tabs(studio):
    credentials = {"username": "radio", "password": "first-password"}
    created = await studio.request.post("/api/admin/users", data=credentials)
    assert created.status == 201
    operator_id = (await created.json())["id"]
    await studio.locator("#request").fill("Личная заявка из первой вкладки")
    await studio.reload()
    await pw.expect(studio.locator("#request")).to_have_value("Личная заявка из первой вкладки")

    async with studio.expect_popup() as popup:
        await studio.evaluate("window.open('/', '_blank') !== null")
    switcher = await popup.value
    try:
        await switcher.locator("#request").fill("Личная заявка из второй вкладки")
        # Both tabs share the login cookie, but each retains its own browser session storage.
        async with studio.expect_response(lambda r: r.url.endswith("/api/state") and r.status == 409):
            logged_in = await switcher.request.post("/login", form=credentials, max_redirects=0)
            assert logged_in.status == 303
            await switcher.reload()
        for page in (studio, switcher):
            await pw.expect(page.locator("html")).to_have_attribute("data-studio", operator_id)
            await pw.expect(page.locator("#request")).to_have_value("")
            assert not await page.evaluate("Object.values(sessionStorage).some(v => v.includes('Личная заявка'))")
            await pw.expect(page.get_by_role("link", name="Глобальные настройки")).to_have_count(0)

        await switcher.locator("#request").fill("Личная заявка второго пользователя")
        await switcher.get_by_role("button", name="Выйти").click()
        await switcher.get_by_label("Логин").fill("demo")
        await switcher.get_by_label("Пароль").fill("demo")
        await switcher.get_by_role("button", name="Войти").click()
        await pw.expect(switcher.get_by_role("link", name="Глобальные настройки")).to_be_visible()
        await pw.expect(switcher.locator("#request")).to_have_value("")
    finally:
        await switcher.close()


async def test_empty_catalog_allows_vocal_and_instrumental_drafts(studio):
    page_errors = []
    studio.on("pageerror", lambda error: page_errors.append(str(error)))
    result = await studio.request.patch("/api/admin/settings", data={"changes": {
        "REQUEST_EXAMPLES": [], "STYLE_CATALOG": {"vocal": [], "instrumental": []},
    }})
    assert result.ok
    await studio.reload()
    request = studio.locator("#request")
    assert await request.evaluate("input => input.placeholder") == ""
    await request.fill("Тихий вальс о космосе")
    await studio.locator("#create-draft").click()
    await pw.expect(studio.locator("#brief-lyrics")).to_be_visible()
    await pw.expect(studio.locator("#style-picker")).to_be_hidden()
    await studio.locator("#brief-style").fill("solo piano, space waltz")
    await studio.locator("#brief-instrumental").check()
    await pw.expect(studio.locator("#style-picker")).to_be_hidden()
    await pw.expect(studio.locator("#brief-lyrics")).to_be_hidden()
    async with studio.expect_request("**/approve") as submission:
        await studio.locator("#approve-draft").click()
    brief = (await submission.value).post_data_json["brief"]
    assert brief["instrumental"] and brief["style"] == "solo piano, space waltz"
    await pw.expect(studio.locator("#draft-panel")).to_be_hidden()
    assert not page_errors
