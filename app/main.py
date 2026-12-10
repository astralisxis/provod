from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .bot.main import create_bot, create_log_bot, shutdown_bot
from .config import BASE_DIR, ensure_dirs, settings
from .db import init_db
from .services import ai_dialog, group_sender, importer, parser
from .services.notifier import log_notifier, notifier
from .services.scheduler import Scheduler
from .services.telegram import manager
from .web.routes import auth_router, protected

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)-24s | %(message)s",
)
# httpx на INFO печатает полный URL запроса, а там бывают API-ключи
# (TronGrid, OpenAI-совместимые endpoint-ы). Не даём им попадать в логи.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("provod")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_dirs()
    init_db()
    log.info("Provod запускается. Часовой пояс: %s", settings.timezone)

    bot, bot_task = await create_bot()
    notifier.configure(bot, settings.admin_ids)

    log_bot = await create_log_bot()
    if log_bot is not None:
        log_notifier.configure(
            log_bot, settings.log_chat_ids or settings.admin_ids
        )

    await manager.restore_all()
    scheduler = Scheduler()
    scheduler_task = asyncio.create_task(scheduler.run())
    group_sender_task = asyncio.create_task(group_sender.run_loop())

    # Даём юзерботам подняться, затем доотвечаем там, где последним
    # писал продавец, а ИИ остался должен ответ.
    async def _resume_after_startup() -> None:
        await asyncio.sleep(15)
        try:
            ai_dialog.resume_unanswered()
        except Exception:  # noqa: BLE001 - старт не должен падать из-за этого
            log.exception("Не удалось доответить на пропущенные диалоги")

    resume_task = asyncio.create_task(_resume_after_startup())

    try:
        yield
    finally:
        resume_task.cancel()
        scheduler_task.cancel()
        group_sender_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await resume_task
        with suppress(asyncio.CancelledError, Exception):
            await scheduler_task
        with suppress(asyncio.CancelledError, Exception):
            await group_sender_task
        await parser.shutdown()
        await importer.shutdown()
        await manager.stop_all()
        await shutdown_bot(bot, bot_task)
        await shutdown_bot(log_bot, None)
        log.info("Provod остановлен")


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret_key,
    session_cookie="provod_session",
    same_site="lax",
    https_only=settings.cookie_secure,
    max_age=14 * 24 * 3600,
)

static_dir = Path(BASE_DIR) / "app" / "web" / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

app.include_router(auth_router)
app.include_router(protected)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
