import asyncio
import errno
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.admin_settings import router as admin_settings
from app.clients.balances import Balances
from app.config import Settings
from app.draft_reviews import DraftReviews
from app.health import Health, ServiceClient
from app.logs import log_startup, log_task_failure
from app.presentation import Presentation
from app.queue import Queue
from app.references import References
from app.runtime_settings import RuntimeProxyHeaders, RuntimeSettings
from app.sources.streamerbot import StreamerBot, router as streamerbot_routes
from app.sources.twitch import Twitch
from app.sources.twitch_routes import router as twitch_routes
from app.sources.viewers import ViewerRequests
from app.storage import Storage
from app.web import attach_routes


logger = logging.getLogger("uvicorn.error.panel")


def create_app(settings: Settings | None = None, *, transport=None, poll_interval=2.5, deadline=180):
    log_startup()
    config = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        health = Health()
        async with (
            ServiceClient(health, transport=transport, timeout=httpx.Timeout(30, connect=5),
                          follow_redirects=False, trust_env=False) as http,
            httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False) as twitch_http,
        ):
            state = app.state
            state.config = config
            state.health = health
            try:
                state.store = Storage(config.data_dir, config.username, config.password)
                state.presentation = Presentation(state.store)
                state.refs = References(config.data_dir)
                state.queue = Queue(config.data_dir, None, poll_interval=poll_interval, deadline=deadline,
                                    account_exists=state.store.account_exists, download_http=http)
                state.viewers = ViewerRequests(state.store, state.queue)
                state.streamerbot = StreamerBot(state.store)
                state.runtime = RuntimeSettings(state, config, http)
                state.twitch = Twitch(config, twitch_http, state.store, state.runtime, state.viewers, state.queue)
                state.balances = Balances(http)
                state.ensure_model = state.runtime.ensure_model
                state.reviews = DraftReviews(state)
            except (sqlite3.OperationalError, OSError) as exc:
                # Extended SQLite result codes store the primary code in the low byte.
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if (code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM}
                        or getattr(exc, "errno", None) in {errno.EACCES, errno.EPERM, errno.EROFS}):
                    exc.add_note(f"Проверьте хранилище DATA_DIR={config.data_dir}. "
                                 f"Процессу с UID {os.geteuid()} нужны права записи в каталог и файлы баз SQLite. "
                                 "Для каталога, подключённого с хоста, проверьте его права на хосте и режим rw.")
                raise
            # A crash can occur after durable enqueue and before the consumed draft is removed.
            state.store.remove_consumed_drafts(state.queue.consumed_ids())

            def prune_references():
                state.refs.prune_studios(state.store.all_draft_reference_ids())

            async def clean_unused_references():
                while True:
                    await asyncio.sleep(3600)
                    prune_references()

            prune_references()
            logger.info("Хранилище открыто.")
            if state.llm:
                try:
                    await state.ensure_model()
                except ValueError as exc:
                    health.observe("openrouter", str(exc))
                    logger.warning("%s", exc)
            worker = asyncio.create_task(state.queue.run(), name="song-queue")
            cleaner = asyncio.create_task(clean_unused_references(), name="reference-cleanup")
            tasks = [worker, cleaner]
            if state.twitch.configured:
                tasks.append(asyncio.create_task(state.twitch.run(), name="twitch"))
            for task in tasks:
                task.add_done_callback(log_task_failure)
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await state.reviews.close()
                await health.close()
                for task in tasks:
                    with suppress(asyncio.CancelledError):
                        await task
                state.runtime.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    app.include_router(admin_settings)
    app.include_router(streamerbot_routes)
    app.include_router(twitch_routes)
    attach_routes(app)
    app.add_middleware(RuntimeProxyHeaders, state=app.state)
    return app
