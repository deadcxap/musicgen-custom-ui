import asyncio
import hashlib
import logging
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass
from decimal import Decimal
from functools import cache, reduce
from pathlib import Path
from typing import Annotated, Literal
from weakref import WeakValueDictionary
from urllib.parse import parse_qsl, urlsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StrictBool
from starlette.types import Receive, Scope, Send

from app.accounts import attach_account_routes
from app.briefs import Brief, EditableBrief, Lyrics
from app.clients.openrouter import OpenRouterError
from app.login_throttle import LoginThrottle
from app.lyric_review import LyricEdit
from app.references import References
from app.sources import STREAMERBOT_EVENTS, TWITCH_CALLBACK, TWITCH_EVENTS
from app.sources.manual import ManualRequest
from app.storage import AccountConflict, SESSION_SECONDS, SessionExpired, StudioStorage
from app.usage import add_usage, empty_usage, multiply_cost
from app.yue_score import edit_score, score_info


@cache
def static_asset(filename: str) -> str:
    asset = Path(__file__).with_name("static") / filename
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()[:16]
    return f"/static/{filename}?v={digest}"


templates = Jinja2Templates(directory=Path(__file__).parent / "templates", context_processors=[
    lambda request: {"branding": request.app.state.presentation.branding()},
])
templates.env.globals["static_asset"] = static_asset
COOKIE = "ace_session"
MAX_LOGIN_BYTES = 8 * 1024
TWITCH_HOOK = re.compile(re.escape(TWITCH_EVENTS) + r"/[0-9a-f]{32}")
logger = logging.getLogger("uvicorn.error.panel.drafts")


@dataclass(frozen=True)
class Studio:
    owner: str
    store: StudioStorage
    refs: References
    is_admin: bool
    cost_multiplier: Decimal

    @property
    def history_owner(self) -> str | None:
        return None if self.is_admin else self.owner

    def display_costs(self, record: dict) -> dict:
        if self.cost_multiplier == 1:
            return record
        displayed = dict(record)
        for key in ("costs", "preparation_costs"):
            if (costs := record.get(key)) is not None:
                displayed[key] = {kind: multiply_cost(amount, self.cost_multiplier) for kind, amount in costs.items()}
        if (usage := record.get("usage")) is not None:
            displayed["usage"] = {**usage, "cost_usd": multiply_cost(usage.get("cost_usd"), self.cost_multiplier)}
        return displayed


async def current_studio(request: Request) -> Studio:
    user = request.state.user
    owner = user["id"]
    state = request.app.state
    is_admin = user["is_admin"]
    multiplier = Decimal(1 if is_admin else state.runtime.values["COST_MULTIPLIER"])
    return Studio(owner, state.store.for_user(owner), state.refs.for_user(owner), is_admin, multiplier)


SignedInStudio = Annotated[Studio, Depends(current_studio)]


class DraftEdit(BaseModel):
    brief: EditableBrief
    reference_id: str | None = None


class ScoreSelection(BaseModel):
    id: str = Field(max_length=64)
    # The saved score can retain its original tempo; edit_score validates any new value.
    tempo: int = Field(strict=True, gt=0)
    meter: str | None = Field(default=None, max_length=32, pattern=r"^[1-9][0-9]*/[1-9][0-9]*$")
    trim_intro_blocks: int = Field(default=0, strict=True, ge=0)


class GenerationRequest(DraftEdit):
    brief: Brief
    expected_engine: Literal["ace_step", "yue2", "runware"] | None = None


class DraftApproval(GenerationRequest):
    score: ScoreSelection | None = None


class DraftAutosave(DraftEdit):
    review_edits: list[LyricEdit] | None = Field(default=None, max_length=256)


class DraftRegeneration(BaseModel):
    instrumental: StrictBool


class ReviewRequest(BaseModel):
    lyrics: Lyrics
    revision: int | None = None


class PlaybackSettings(BaseModel):
    autoplay: bool
    sound: Literal["chime", "bell", "off"]


class ViewerDecision(BaseModel):
    revision: int = Field(strict=True, ge=0)


class ViewerEdit(ManualRequest, ViewerDecision):
    pass


async def read_login_credentials(request: Request) -> tuple[str, str]:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Для входа используйте форму логина и пароля.")

    try:
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(400, "Некорректный размер формы входа.") from None
    if declared_size < 0:
        raise HTTPException(400, "Некорректный размер формы входа.")
    if declared_size > MAX_LOGIN_BYTES:
        raise HTTPException(413, "Форма входа слишком велика.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_LOGIN_BYTES:
            raise HTTPException(413, "Форма входа слишком велика.")
        body.extend(chunk)

    try:
        fields = dict(parse_qsl(body.decode("utf-8"), strict_parsing=True, errors="strict", max_num_fields=2))
        return fields["username"], fields["password"]
    except (KeyError, ValueError):
        raise HTTPException(422, "Заполните поля логина и пароля.") from None


class TrackResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            track = open(self.path, "rb")
        except FileNotFoundError:
            raise HTTPException(404, "Трек не найден.") from None
        with track:
            # Keep the Linux inode readable across an unlink, including range requests.
            self.path = f"/proc/self/fd/{track.fileno()}"
            # Only this process can reopen its descriptor for the response body.
            extensions = {k: v for k, v in scope.get("extensions", {}).items() if k != "http.response.pathsend"}
            await super().__call__({**scope, "extensions": extensions}, receive, send)


def attach_routes(app: FastAPI):
    state = app.state
    login_throttle = LoginThrottle()
    login_lock = asyncio.Lock()
    attach_account_routes(app, COOKIE)
    # An approval must include charges from any regeneration already in flight.
    draft_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @app.middleware("http")
    async def access(request: Request, call_next):
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if (request.headers.get("sec-fetch-site") == "cross-site" or
                    (origin and urlsplit(origin).netloc != request.headers.get("host"))):
                return JSONResponse({"detail": "Откройте панель и повторите действие."}, status_code=403)
        external = ((request.method == "POST" and (path == STREAMERBOT_EVENTS or TWITCH_HOOK.fullmatch(path)))
                    or (request.method == "GET" and path == TWITCH_CALLBACK))
        if not external and path not in {"/login", "/robots.txt"} and not path.startswith("/static/"):
            user = state.store.session_user(request.cookies.get(COOKIE))
            if not user:
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Войдите в панель."}, status_code=401)
                return RedirectResponse("/login", status_code=303)
            if request.headers.get("x-studio-id", user["id"]) != user["id"]:
                return JSONResponse({"detail": "Активная студия изменилась. Обновите страницу."},
                                    status_code=409, headers={"X-Studio-Changed": "1"})
            if not user["is_admin"] and (path in {"/admin", "/api/admin"} or path.startswith(("/admin/", "/api/admin/"))):
                return JSONResponse({"detail": "Требуются права администратора."}, status_code=403)
            request.state.user = user
        response = await call_next(request)
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "private, no-store"
        if path == "/login":
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_fields(request, exc):
        path = request.url.path
        if path.startswith("/api/admin/users"):
            return JSONResponse({"detail": "Проверьте логин и пароль. Новый пароль должен содержать не менее 8 символов."},
                                status_code=422)
        if path.startswith("/api/viewer-requests/"):
            return JSONResponse({"detail": "Проверьте описание заявки. Допустимо до 4000 символов."}, status_code=422)
        if path == "/api/integrations/twitch/reward":
            return JSONResponse({"detail": "Проверьте название, описание, цену и ограничения награды Twitch."},
                                status_code=422)
        return JSONResponse({"detail": "Проверьте заполненные поля, темп и длительность."}, status_code=422)

    @app.exception_handler(AccountConflict)
    async def account_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(SessionExpired)
    async def session_expired(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=401)

    @app.exception_handler(ValueError)
    async def business_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    async def robots():
        return "User-agent: *\nDisallow: /\nAllow: /login$\n"

    @app.get("/login")
    async def login_page(request: Request):
        if state.store.session_user(request.cookies.get(COOKIE)):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request=request, name="login.html", context={"error": None})

    @app.post("/login")
    async def login(request: Request):
        username, password = await read_login_credentials(request)
        source = request.client.host if request.client else "unknown"
        # Serialize admission and recording while password verification runs off the event loop.
        async with login_lock:
            retry_after = login_throttle.retry_after(source)
            if retry_after:
                return templates.TemplateResponse(
                    request=request, name="login.html", status_code=429, headers={"Retry-After": str(retry_after)},
                    context={"error": f"Слишком много попыток входа. Повторите через {retry_after} с."},
                )
            token = await asyncio.to_thread(state.store.login, username, password)
            if token is None:
                login_throttle.record_failure(source)
                return templates.TemplateResponse(request=request, name="login.html", status_code=401,
                                                  context={"error": "Проверьте логин и пароль."})
            login_throttle.record_success(source)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        state.store.logout(request.cookies.get(COOKIE))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/")
    async def panel(request: Request):
        return templates.TemplateResponse(request=request, name="index.html",
                                          context={"song_catalog": state.presentation.catalog()})

    @app.get("/admin")
    async def global_settings(request: Request):
        return templates.TemplateResponse(request=request, name="admin.html")

    @app.get("/api/state")
    async def current_state(studio: SignedInStudio, request: Request, viewer_page: Annotated[int, Query(ge=1)] = 1):
        jobs = [studio.display_costs(job) for job in state.queue.state(studio.history_owner)]
        drafts = [studio.display_costs(draft) for draft in studio.store.drafts()]
        result = {"drafts": drafts, "jobs": jobs, "presets": studio.refs.presets(),
                  "engine": state.queue.engine_name, "settings": studio.store.settings(),
                  "viewer_requests": state.viewers.snapshot(studio.owner, drafts, viewer_page),
                  "model_error": state.model_error, "health": state.health.snapshot()}
        if studio.is_admin:
            names = {user["id"]: user["username"] for user in state.store.users(request.cookies.get(COOKIE))}
            for job in jobs:
                owner = job.pop("owner")
                job["is_own"] = owner == studio.owner
                job["owner_name"] = names.get(owner, "Удалённый пользователь")
                job["deletable"] = job["is_own"] and job["deletable"]
            result["history"] = jobs
            result["jobs"] = [job for job in jobs if job["is_own"]]
        return result

    @app.get("/api/health")
    async def service_health():
        return state.health.snapshot()

    async def generate(text, on_usage, draft_id=None, instrumental=None):
        engine = state.queue.engine_name
        operation = "Создание черновика" if draft_id is None else f"Пересоздание черновика {draft_id}"
        logger.info("%s через OpenRouter.", operation)
        try:
            await state.ensure_model()
            with state.health.drafting():
                return (await state.llm.generate(text, on_usage=on_usage, instrumental=instrumental,
                                                 engine=engine)).model_dump()
        except OpenRouterError as exc:
            logger.warning("%s не удалось. %s", operation, exc)
            raise

    def draft_or_404(studio, key):
        draft = studio.store.draft(key)
        if draft is None:
            raise HTTPException(404, "Черновик уже закрыт.")
        return draft

    def review_new_words(studio, draft):
        brief = draft["brief"]
        if not brief["instrumental"] and brief["lyrics"].strip():
            state.reviews.start(studio.store, draft["id"], brief["lyrics"])
            draft["review"] = {"status": "pending", "findings": []}
        return draft

    def selected_reference(studio, key):
        if key is None:
            return None
        path = studio.refs.path(key)
        if path is None:
            raise HTTPException(404, "Аудиореференс не найден. Выберите фрагмент заново.")
        return path

    def check_yue_fields(payload):
        if payload.brief.instrumental:
            raise HTTPException(422, "Для генерации в YuE2 нужен вокальный черновик с текстом.")
        if payload.reference_id is not None:
            raise HTTPException(422, "YuE2 не принимает аудиореференсы. Снимите референс перед отправкой.")

    async def prepare_draft(studio, text, save):
        samples = []
        brief = await generate(text, samples.append)
        usage = reduce(add_usage, samples, empty_usage()) if samples else None
        draft = save(text, brief, usage)
        if draft is None:
            raise HTTPException(409, "Заявка изменилась во время подготовки черновика.")
        logger.info("Создан черновик %s.", draft["id"])
        return studio.display_costs(review_new_words(studio, draft))

    @app.post("/api/drafts", status_code=201)
    async def new_draft(studio: SignedInStudio, payload: ManualRequest):
        return await prepare_draft(studio, payload.request, studio.store.create_draft)

    def viewer_or_404(studio, id):
        row = state.viewers.get(studio.owner, id)
        if row is None:
            raise HTTPException(404, "Заявка зрителя не найдена.")
        return row

    @app.patch("/api/viewer-requests/{id}")
    async def edit_viewer(studio: SignedInStudio, id: str, payload: ViewerEdit):
        viewer_or_404(studio, id)
        if not state.viewers.edit(studio.owner, id, payload.revision, payload.request):
            raise HTTPException(409, "Заявка изменилась. Откройте её снова.")
        return {"ok": True}

    @app.post("/api/viewer-requests/{id}/accept")
    async def accept_viewer(studio: SignedInStudio, id: str, payload: ViewerDecision):
        row = viewer_or_404(studio, id)
        status = state.viewers.status(row, studio.store)
        if status == "draft" and (draft := studio.store.draft(row["draft_id"])):
            return studio.display_costs(draft)
        if status not in {"pending", "preparing", "retry", "failed"} or row["revision"] != payload.revision:
            raise HTTPException(409, "Заявка изменилась. Откройте её снова.")
        if not row["request"]:
            raise HTTPException(422, "Добавьте описание трека.")
        attempt = state.viewers.begin(studio.owner, id, payload.revision, row["draft_id"])
        if attempt is None:
            raise HTTPException(409, "Заявка уже обрабатывается или изменилась.")
        try:
            return await prepare_draft(studio, attempt["request"], lambda text, brief, usage:
                                       state.viewers.create_draft(studio.store, id, attempt["attempt"],
                                                                  text, brief, usage))
        finally:
            state.viewers.release(studio.owner, id, attempt["attempt"])

    @app.post("/api/viewer-requests/{id}/reject")
    async def reject_viewer(studio: SignedInStudio, id: str, payload: ViewerDecision):
        row = viewer_or_404(studio, id)
        if row["state"] == "rejected":
            return {"ok": True}
        if (row["revision"] != payload.revision
                or state.viewers.status(row, studio.store) not in {"pending", "retry", "draft", "failed"}
                or not state.viewers.reject(studio.owner, row)):
            raise HTTPException(409, "Заявка изменилась. Откройте её снова.")
        if row["source"] == "twitch":
            state.twitch.schedule(studio.owner)
        return {"ok": True}

    @app.post("/api/drafts/{key}/regenerate")
    async def regenerate(studio: SignedInStudio, key: str, payload: DraftRegeneration | None = None):
        async with draft_locks.setdefault(key, asyncio.Lock()):
            draft = draft_or_404(studio, key)
            saved = draft["brief"]
            instrumental = payload.instrumental if payload is not None else saved.get("instrumental", False)
            brief = await generate(draft["request"], lambda sample: studio.store.add_usage(key, sample),
                                   key, instrumental=instrumental)
            if brief["instrumental"]:
                # Regenerate the arrangement while retaining words hidden by the editor.
                brief["lyrics"] = saved["lyrics"]
                brief["language"] = saved.get("language", brief["language"])
            updated = studio.store.update_draft(key, brief, draft["reference_id"], draft["revision"])
            if updated is None:
                logger.warning("Черновик %s успели изменить или закрыть во время пересоздания.", draft["id"])
                raise HTTPException(409, "Черновик изменился во время генерации. Откройте его снова.")
            logger.info("Черновик %s пересоздан.", draft["id"])
            return studio.display_costs(review_new_words(studio, updated))

    @app.post("/api/drafts/{key}/review")
    async def review(studio: SignedInStudio, key: str, payload: ReviewRequest):
        revision = payload.revision
        if revision is None:
            revision = draft_or_404(studio, key)["revision"]
        async with draft_locks.setdefault(key, asyncio.Lock()):
            draft = draft_or_404(studio, key)
            if draft["revision"] != revision and draft["brief"]["lyrics"] != payload.lyrics:
                raise HTTPException(409, "Сохранённый черновик изменился. Откройте его снова.")
            if not payload.lyrics.strip():
                raise HTTPException(422, "Добавьте текст для проверки.")
            task = state.reviews.start(studio.store, key, payload.lyrics)
        result = await asyncio.shield(task) if task is not None else None
        if result is None:
            raise HTTPException(409, "Текст изменился или черновик уже закрыт.")
        return result

    @app.put("/api/drafts/{key}")
    async def update(studio: SignedInStudio, key: str, payload: DraftAutosave):
        selected_reference(studio, payload.reference_id)
        draft = studio.store.update_draft(key, payload.brief.model_dump(), payload.reference_id,
                                         review_edits=payload.review_edits)
        if draft is None:
            raise HTTPException(404, "Черновик уже закрыт.")
        return studio.display_costs(draft)

    @app.post("/api/drafts/{key}/score")
    async def plan_score(studio: SignedInStudio, key: str, payload: GenerationRequest):
        brief = payload.brief.model_dump()
        async with draft_locks.setdefault(key, asyncio.Lock()), AsyncExitStack() as slot:
            draft = draft_or_404(studio, key)
            if studio.store.score_inputs(brief) != studio.store.score_inputs(draft["brief"]):
                raise HTTPException(409, "Сохраните изменения перед подготовкой партитуры.")
            async with state.runtime.lock:
                if state.queue.engine_name != "yue2" or payload.expected_engine not in (None, "yue2"):
                    raise HTTPException(409, "Подготовка партитуры доступна в YuE2.")
                check_yue_fields(payload)
                if draft["reference_id"]:
                    raise HTTPException(409, "Уберите аудиореференс из черновика.")
                if draft.get("score"):
                    return draft["score"]
                await state.runtime.require_engine(payload.expected_engine)
                try:
                    await slot.enter_async_context(state.queue.plan_slot())
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                client = state.queue.engine_client
            logger.info("Черновик %s: подготовка партитуры YuE2.", key)
            abc = await client.plan(brief)
            saved = studio.store.save_score(key, brief, abc, score_info(abc))
            if saved is None:
                raise HTTPException(409, "Черновик изменился во время подготовки партитуры.")
            return saved

    @app.post("/api/drafts/{key}/approve")
    async def approve(studio: SignedInStudio, key: str, payload: DraftApproval):
        async with draft_locks.setdefault(key, asyncio.Lock()):
            draft = studio.store.draft(key)
            if draft is None:
                if any(job["id"] == key for job in state.queue.state(studio.owner)):
                    return {"ok": True, "id": key}
                raise HTTPException(404, "Черновик уже закрыт.")
            approved = payload.brief.model_dump()
            if approved["instrumental"]:
                approved["lyrics"] = ""
            await state.reviews.wait_for_active(key)
            latest = draft_or_404(studio, key)
            if latest["revision"] != draft["revision"]:
                raise HTTPException(409, "Черновик изменился во время проверки. Откройте его снова.")
            async with state.runtime.lock:
                await state.runtime.require_engine(payload.expected_engine)
                latest = draft_or_404(studio, key)
                if latest["revision"] != draft["revision"]:
                    raise HTTPException(409, "Черновик изменился. Проверьте его и подтвердите ещё раз.")
                abc = None
                selection = {}
                if state.queue.engine_name == "yue2":
                    check_yue_fields(payload)
                elif state.queue.engine_name == "runware" and payload.reference_id is not None:
                    raise HTTPException(422, "Runware не принимает аудиореференсы. Снимите референс перед отправкой.")
                if payload.score:
                    if state.queue.engine_name != "yue2":
                        raise HTTPException(409, "Выбранный генератор не принимает партитуры YuE2.")
                    original = studio.store.score_for_render(key, payload.score.id, approved)
                    if original is None:
                        raise HTTPException(409, "Партитура устарела. Подготовьте её для текущего черновика.")
                    trim = payload.score.trim_intro_blocks
                    abc = edit_score(original["abc"], bpm=payload.score.tempo, meter=payload.score.meter,
                                     trim_intro_blocks=trim)
                    selection = {"trim_intro_blocks": trim,
                                 "trimmed_bars": sum(original["info"]["bars_per_intro_block"][:trim])}
                reference = selected_reference(studio, payload.reference_id)
                if reference is not None and (name := studio.refs.preset_name(payload.reference_id)):
                    selection["reference_name"] = name
                if state.viewers.canceled(studio.owner, key):
                    raise HTTPException(409, "Зрителю уже вернули баллы на Twitch.")
                state.queue.enqueue(key, draft["request"], approved, reference, usage=latest["usage"],
                                    preparation_costs=latest["preparation_costs"],
                                    owner=studio.owner, abc=abc, selection=selection)
                studio.store.remove_draft(key)
            return {"ok": True, "id": key}

    @app.delete("/api/drafts/{key}")
    async def discard(studio: SignedInStudio, key: str):
        studio.store.remove_draft(key)
        return {"ok": True}

    @app.delete("/api/queue/{key}")
    async def withdraw(studio: SignedInStudio, key: str):
        state.queue.withdraw(key, studio.owner)
        return {"ok": True}

    @app.get("/api/history/{key}")
    async def history_detail(studio: SignedInStudio, key: str):
        detail = await state.queue.history_detail(key, studio.history_owner, include_runware_cost=studio.is_admin)
        if detail is None:
            raise HTTPException(404, "Запись истории не найдена.")
        return studio.display_costs(detail)

    def copy_variant(studio, key):
        with state.queue.variant_source(key, studio.owner) as source:
            if source is None:
                raise HTTPException(404, "Запись истории не найдена.")
            request, brief, clip, missing_reference = source
            try:
                reference_id = studio.refs.copy_approved_clip(clip) if clip is not None else None
            except OSError as exc:
                raise ValueError("Не удалось скопировать аудиореференс.") from exc
        draft = studio.store.create_draft(request, brief, usage=empty_usage(), reference_id=reference_id,
                                         missing_reference=missing_reference)
        logger.info("Создан черновик варианта %s.", draft["id"])
        return draft

    @app.post("/api/history/{key}/variant", status_code=201)
    async def new_variant(studio: SignedInStudio, key: str):
        draft = await asyncio.to_thread(copy_variant, studio, key)
        return studio.display_costs(review_new_words(studio, draft))

    @app.delete("/api/history/{key}")
    async def delete_result(studio: SignedInStudio, key: str):
        state.queue.delete(key, studio.owner)
        return {"ok": True}

    @app.delete("/api/history")
    async def clear_history(studio: SignedInStudio):
        state.queue.clear_history(studio.owner)
        return {"ok": True}

    @app.get("/api/audio/{key}")
    async def audio(studio: SignedInStudio, key: str, download: bool = False):
        path = state.queue.media(key, studio.history_owner)
        if path is None:
            raise HTTPException(404, "Трек не найден.")
        media_type = "audio/flac" if path.suffix == ".flac" else "audio/mpeg"
        return TrackResponse(path, media_type=media_type, filename=f"song-{key}{path.suffix}" if download else None)

    @app.get("/api/history/{key}/score")
    async def download_score(studio: SignedInStudio, key: str):
        path = state.queue.score(key, studio.history_owner)
        if path is None:
            raise HTTPException(404, "Партитура не найдена.")
        return TrackResponse(path, media_type="text/plain", filename=f"song-{key}.abc")

    @app.put("/api/settings")
    async def save_settings(studio: SignedInStudio, payload: PlaybackSettings):
        studio.store.save_settings(payload.autoplay, payload.sound)
        return {"ok": True}

    @app.post("/api/references", status_code=201)
    async def save_reference(studio: SignedInStudio, start: float = Form(...), end: float = Form(...), name: str | None = Form(None),
                             file: UploadFile | None = File(None), source_id: str | None = Form(None),
                             long_confirmed: bool = Form(False)):
        return await studio.refs.save(file, source_id, start, end, name, long_confirmed)

    @app.get("/api/references/{key}/audio")
    async def preview_reference(studio: SignedInStudio, key: str):
        return FileResponse(selected_reference(studio, key), media_type="audio/wav")
