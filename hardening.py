"""Защита API: заголовки, лимиты, cookie-сессии, проверка источника.

Всё в одном месте, чтобы не размазывать по коду.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque

# ---------------------------------------------------------------------------
# Заголовки безопасности
# ---------------------------------------------------------------------------

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(self), camera=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-site",
    # API отдаёт только JSON — скрипты тут не нужны вовсе.
    "Content-Security-Policy": (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"
    ),
}

HSTS = "max-age=31536000; includeSubDomains"


# ---------------------------------------------------------------------------
# IP клиента
# ---------------------------------------------------------------------------


def client_ip(request) -> str:
    """Реальный IP: за прокси Render адрес приходит в X-Forwarded-For."""
    forwarded = request.headers.get("x-forwarded-for") or ""

    if forwarded:
        return forwarded.split(",")[0].strip()

    if request.client:
        return request.client.host

    return "unknown"


# ---------------------------------------------------------------------------
# Лимиты запросов
# ---------------------------------------------------------------------------

# path -> (сколько запросов, за сколько секунд)
LIMITS = {
    "/api/auth/login": (10, 300),      # 10 попыток за 5 минут на IP
    "/api/auth/direct": (10, 300),
    "/api/auth/device": (30, 300),
    "/api/auth/register": (10, 3600),
    "/api/auth/token": (20, 300),
    "/api/auth/verify": (15, 300),
    "/api/auth/confirm": (20, 300),
    "/api/admin/login": (5, 600),      # админ: 5 попыток за 10 минут
    "/api/ingest/bookmarklet": (60, 300),
    "/api/support/ticket": (5, 600),
}

_BUCKETS: dict[tuple[str, str], deque] = defaultdict(deque)


def rate_limited(path: str, ip: str) -> tuple[bool, int]:
    """Превышен ли лимит. Возвращает (заблокировано, сколько ждать секунд)."""
    rule = LIMITS.get(path)

    if not rule:
        return False, 0

    limit, window = rule
    key = (path, ip)
    bucket = _BUCKETS[key]
    now = time.time()

    while bucket and now - bucket[0] > window:
        bucket.popleft()

    if len(bucket) >= limit:
        wait = int(window - (now - bucket[0])) + 1
        return True, max(wait, 1)

    bucket.append(now)
    return False, 0


# ---------------------------------------------------------------------------
# Проверка источника запроса (защита от CSRF)
# ---------------------------------------------------------------------------

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _host_matches(source: str, pattern: str) -> bool:
    """Грубое сравнение по шаблону вида https://.*\\.vercel\\.app."""
    import re

    try:
        return re.match(pattern.replace("\\", "\\\\") if False else pattern,
                        source) is not None
    except Exception:  # noqa: BLE001
        return False


def origin_ok(
    request,
    allowed_origins: set[str],
    site_origin: str,
    origin_regex: str = "",
) -> bool:
    """Для изменяющих запросов: свой ли Origin.

    Нужно, потому что сессия теперь может лежать в cookie — а cookie
    браузер отправляет и с чужих сайтов.
    """
    if request.method in SAFE_METHODS:
        return True

    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()

    # Не браузер (curl, мобильное приложение, скрипт) — Origin не приходит.
    if not origin and not referer:
        return True

    source = origin or referer

    if source.rstrip("/") == site_origin.rstrip("/"):
        return True

    for allowed in allowed_origins:
        if source.rstrip("/") == allowed.rstrip("/"):
            return True

    # Свои домены по шаблону: vercel-превью, локальные порты и т.п.
    if origin_regex:
        try:
            import re

            if re.fullmatch(origin_regex, source.rstrip("/")):
                return True
        except Exception:  # noqa: BLE001
            pass

    return False


# ---------------------------------------------------------------------------
# Cookie-сессия
# ---------------------------------------------------------------------------

COOKIE_NAME = "nso_session"


def set_session_cookie(response, token: str, ttl: int) -> None:
    """Кладём токен в httpOnly-cookie: JS его не прочитает."""
    secure = os.environ.get("COOKIE_INSECURE", "0") != "1"

    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=ttl,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


# ---------------------------------------------------------------------------
# Скрытые пути
# ---------------------------------------------------------------------------

# Отдаём 404 на служебные файлы, даже если они случайно попали в деплой.
BLOCKED_SUFFIXES = (
    ".env", ".sql", ".zip", ".log", ".bak", ".old", ".py", ".pyc",
    ".git", ".htaccess", ".ini", ".cfg", ".yml", ".yaml",
)


def blocked_path(path: str) -> bool:
    clean = (path or "").lower()

    if "/." in clean or clean.startswith("/."):
        return True

    return clean.endswith(BLOCKED_SUFFIXES)
