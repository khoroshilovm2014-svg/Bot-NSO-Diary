"""Точка сборки FastAPI: API, мини-приложение и webhook бота."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import api
from config import get_settings
from db import build_store
from miniapp import MINIAPP_HTML  # noqa: E402,F401

settings = get_settings()
store = build_store(settings)
api._store = store
api._settings = settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    import os as _os

    _key = _os.environ.get("AI_API_KEY", "")
    _base = _os.environ.get("AI_BASE_URL", "")

    print(
        f"[ai] ключ: {'ЕСТЬ (' + str(len(_key)) + ' симв.)' if _key else 'НЕТ'}"
        f" | база: {_base or 'по умолчанию'}",
        flush=True,
    )
    app.state.bot = None
    app.state.dispatcher = None
    app.state.poller = None

    api.ensure_demo_student()

    if _os.environ.get("BOT_DISABLED") == "1":
        print("[bot] выключен переменной BOT_DISABLED=1", flush=True)
        settings.bot_enabled = False

    if settings.bot_enabled:
        from bot import build_bot, setup_bot

        bot, dispatcher = build_bot(settings, store)
        app.state.bot = bot
        app.state.dispatcher = dispatcher

        await setup_bot(bot, settings)

        webhook_ok = False

        if settings.public_base.startswith("https://"):
            try:
                # Без таймаута старт зависает, если Telegram недоступен.
                await asyncio.wait_for(
                    bot.set_webhook(settings.webhook_url, drop_pending_updates=False),
                    timeout=15,
                )
                print(f"[bot] webhook установлен: {settings.public_base}/tg/webhook/***", flush=True)
                webhook_ok = True
            except Exception as exc:  # noqa: BLE001 — Telegram может быть недоступен
                webhook_ok = False
                print(f"[bot] webhook НЕ установлен: {exc}", flush=True)

        # Если webhook не встал (Render не виден Telegram, неверный адрес),
        # бот не получит ни одного сообщения. Тогда запускаем опрос —
        # так бот работает даже без публичного webhook.
        if not webhook_ok:
            try:
                await bot.delete_webhook(drop_pending_updates=False)
            except Exception:  # noqa: BLE001
                pass

            async def _poll() -> None:
                try:
                    await dispatcher.start_polling(
                        bot, handle_signals=False, drop_pending_updates=False
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    print(f"[bot] polling остановлен: {exc}", flush=True)

            app.state.poller = asyncio.create_task(_poll())
            print("[bot] запущен режим опроса (polling)", flush=True)

    yield

    poller = getattr(app.state, "poller", None)
    if poller is not None:
        poller.cancel()
        try:
            await poller
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    if app.state.bot is not None:
        await app.state.bot.session.close()


app = FastAPI(
    title="NSO Diary API",
    description="Вход через логин/пароль или Госуслуги + подтверждение в Telegram.",
    version="1.0.0",
    docs_url=("/docs" if __import__("os").environ.get("DEBUG") == "1" else None),
    openapi_url=("/openapi.json"
                 if __import__("os").environ.get("DEBUG") == "1" else None),
    redoc_url=None,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins) or ["*"],
    allow_origin_regex=settings.cors_origin_regex or None,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=3600,
)

app.include_router(api.router)

# --------------------------------------------------------------------------
# Журнал действий: кто зашёл, что открыл, кто нагружает сервер
# --------------------------------------------------------------------------


# Служебные пути не пишем — иначе журнал забьётся проверками здоровья.
SKIP_LOG = (
    "/api/health",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/tg/webhook",
)


def _student_from_token(request: Request) -> dict | None:
    """Достаёт ученика по токену, чтобы подписать запись именем."""
    header = request.headers.get("authorization") or ""

    if not header.lower().startswith("bearer "):
        return None

    token = header[7:].strip()

    if not token:
        return None

    try:
        from security import verify_token

        payload = verify_token(token, settings.jwt_secret) or {}
    except Exception:  # noqa: BLE001
        return None

    student_id = payload.get("sub")

    if not student_id:
        return None

    try:
        return api.get_store().get_student(student_id)
    except Exception:  # noqa: BLE001
        return None


@app.middleware("http")
async def hardening_middleware(request: Request, call_next):
    """Заголовки безопасности, лимиты запросов и скрытие служебных файлов."""
    import hardening
    from fastapi.responses import JSONResponse

    path = request.url.path

    # Служебные файлы наружу не отдаём вообще.
    if hardening.blocked_path(path):
        return JSONResponse(status_code=404, content={"detail": "Не найдено"})

    ip = hardening.client_ip(request)
    limited, wait = hardening.rate_limited(path, ip)

    if limited:
        return JSONResponse(
            status_code=429,
            content={"detail": "Слишком много попыток. Подождите немного."},
            headers={"Retry-After": str(wait)},
        )

    # Сессия в cookie → проверяем, что изменяющий запрос пришёл со своего сайта.
    if not hardening.origin_ok(
        request,
        set(settings.cors_origins or []),
        settings.site_origin,
        getattr(settings, "cors_origin_regex", "") or "",
    ):
        return JSONResponse(
            status_code=403,
            content={"detail": "Запрос с чужого сайта отклонён"},
        )

    response = await call_next(request)

    for name, value in hardening.SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)

    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers.setdefault("Strict-Transport-Security", hardening.HSTS)

    return response


@app.middleware("http")
async def activity_middleware(request: Request, call_next):
    """Пишет каждый запрос в журнал — с именем, путём и длительностью."""
    import time

    path = request.url.path

    if not path.startswith("/api/") or path.startswith(SKIP_LOG):
        return await call_next(request)

    started = time.perf_counter()

    status = 500

    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception:
        raise
    finally:
        try:
            import logs

            student = _student_from_token(request)

            logs.write(
                student=student,
                action=logs._action_for(path),
                method=request.method,
                path=path,
                status=status,
                duration_ms=int((time.perf_counter() - started) * 1000),
                request=request,
            )
        except Exception:  # noqa: BLE001
            # Журнал не должен ломать запрос.
            pass




@app.exception_handler(RuntimeError)
async def db_error_handler(_: Request, exc: RuntimeError) -> JSONResponse:
    """Наружу — только понятный текст. Детали ошибки не показываем."""
    import os

    payload = {"detail": "Ошибка базы данных"}

    if os.environ.get("DEBUG") == "1":
        payload["error"] = str(exc)[:300]

    return JSONResponse(status_code=502, content=payload)


@app.post("/tg/webhook/{secret}", include_in_schema=False)
async def telegram_webhook(secret: str, request: Request) -> dict:
    if secret != settings.webhook_secret:
        raise HTTPException(status_code=403, detail="Forbidden")

    bot = getattr(request.app.state, "bot", None)
    dispatcher = getattr(request.app.state, "dispatcher", None)
    if bot is None or dispatcher is None:
        raise HTTPException(status_code=503, detail="Bot disabled")

    from aiogram.types import Update

    payload = await request.json()
    update = Update.model_validate(payload, context={"bot": bot})
    await dispatcher.feed_update(bot, update)
    return {"ok": True}


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/tg-app/")


from miniapp import render as render_miniapp  # noqa: E402


@app.get("/tg-app/", include_in_schema=False)
@app.get("/tg-app/index.html", include_in_schema=False)
async def miniapp_page() -> HTMLResponse:
    """Мини-приложение «Получить код» отдаётся прямо из кода."""
    return HTMLResponse(render_miniapp(settings.site_origin))
