"""Вход по почте: код на e-mail вместо Telegram.

Отправка по трём путям, по порядку:
    1. GitHub Actions (Render блокирует SMTP, GitHub — нет)
    2. Brevo по HTTPS
    3. SMTP напрямую (только если MAIL_FORCE_SMTP=1)

Переменные окружения:
    GITHUB_TOKEN, GITHUB_REPO, GITHUB_REF   — почтальон через GitHub
    BREVO_API_KEY, BREVO_FROM               — отправка через Brevo
    SMTP_HOST, SMTP_PORT, SMTP_USER,
    SMTP_PASSWORD, SMTP_FROM                — обычный SMTP
"""

from __future__ import annotations

import json
import os
import random
import smtplib
import ssl
import time
from email.message import EmailMessage

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field

router = APIRouter(tags=["email"])

CODE_TTL = 10 * 60
MAX_ATTEMPTS = 5
MAX_SEND = 3

_CODES: dict[str, dict] = {}
_CHALLENGES: dict[str, str] = {}
_SENT: dict[str, list] = {}


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _store():
    return _api().get_store()


def _guard_db(func):
    """Ошибки базы → понятный ответ вместо 502."""
    import functools

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except RuntimeError as error:
            text = str(error).lower()

            if "email" in text or "42703" in text or "pgrst204" in text:
                raise HTTPException(
                    status_code=503,
                    detail=("Почта ещё не включена — выполните "
                            "sql/18_email.sql в Supabase"),
                ) from error

            raise

    return wrapper


# --------------------------------------------------------------------------
# Почта и коды
# --------------------------------------------------------------------------


def normalize_email(value: str) -> str:
    text = (value or "").strip().lower()

    if "@" not in text or len(text) > 120:
        return ""

    local, _, domain = text.partition("@")

    if not local or "." not in domain:
        return ""

    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789._+-@")

    if any(ch not in allowed for ch in text):
        return ""

    return text


def mask_email(email: str) -> str:
    """d***o@mail.ru — адрес виден, но не целиком."""
    local, _, domain = (email or "").partition("@")

    if not local or not domain:
        return ""

    shown = local[:1] + "*" if len(local) <= 2 else local[0] + "***" + local[-1]

    return shown + "@" + domain


def issue_code(email: str, student_id: str) -> str:
    code = f"{random.randint(0, 999999):06d}"

    _CODES[email] = {
        "code": code,
        "student_id": student_id,
        "expires": time.time() + CODE_TTL,
        "attempts": 0,
    }

    return code


# --------------------------------------------------------------------------
# 1. GitHub Actions
# --------------------------------------------------------------------------


def github_ready() -> bool:
    return bool(os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPO"))


def send_via_github(email: str, code: str) -> tuple[bool, str]:
    """Дёргает workflow — он отправит письмо с нашего mail.ru."""
    import urllib.request

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPO", "")
    ref = os.environ.get("GITHUB_REF", "main") or "main"

    body = json.dumps({"ref": ref, "inputs": {"to": email, "code": code}})

    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        "send-mail.yml/dispatches",
        data=body.encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            ok = 200 <= response.status < 300
            return ok, "" if ok else f"GitHub HTTP {response.status}"

    except Exception as error:  # noqa: BLE001
        short = str(error).replace("\n", " ")[:120]

        return False, f"GitHub: {type(error).__name__}: {short}"


# --------------------------------------------------------------------------
# 2. Brevo по HTTPS
# --------------------------------------------------------------------------


def brevo_ready() -> bool:
    return bool(os.environ.get("BREVO_API_KEY"))


def send_via_brevo(email: str, code: str) -> tuple[bool, str]:
    import urllib.request

    api_key = os.environ.get("BREVO_API_KEY", "")
    sender = os.environ.get("BREVO_FROM") or os.environ.get("SMTP_FROM", "")

    if not api_key or not sender:
        return False, "Brevo не настроен"

    body = {
        "sender": {"email": sender, "name": "NSO Дневник"},
        "to": [{"email": email}],
        "subject": f"NSO Diary — код входа {code}",
        "textContent": _text(code),
    }

    request = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "api-key": api_key,
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            ok = 200 <= response.status < 300
            return ok, "" if ok else f"Brevo HTTP {response.status}"

    except Exception as error:  # noqa: BLE001
        short = str(error).replace("\n", " ")[:120]

        return False, f"Brevo: {type(error).__name__}: {short}"


# --------------------------------------------------------------------------
# 3. SMTP (на Render не работает)
# --------------------------------------------------------------------------


def smtp_ready() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER"))


def _text(code: str) -> str:
    return (
        "NSO Diary — код входа\n\n"
        f"Ваш код: {code}\n\n"
        "Введите его на сайте diary-nso.vercel.app.\n"
        "Код действует 10 минут и срабатывает один раз.\n\n"
        "Если вы не запрашивали вход — проигнорируйте письмо.\n\n"
        "— NSO Diary\n"
        "Не является официальным приложением Минобразования НСО"
    )


def send_via_smtp(email: str, code: str) -> tuple[bool, str]:
    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", user)

    message = EmailMessage()
    message["Subject"] = f"NSO Diary — код входа {code}"
    message["From"] = f"NSO Дневник <{sender}>"
    message["To"] = email
    message.set_content(_text(code))

    try:
        context = ssl.create_default_context()

        with smtplib.SMTP_SSL(host, port, context=context, timeout=15) as smtp:
            smtp.login(user, password)
            smtp.send_message(message)

        return True, ""

    except Exception as error:  # noqa: BLE001
        short = str(error).replace("\n", " ")[:120]

        return False, f"SMTP: {type(error).__name__}: {short}"


# --------------------------------------------------------------------------
# Общая отправка
# --------------------------------------------------------------------------


def send_code(email: str, code: str) -> tuple[bool, str]:
    """Порядок: GitHub → Brevo → (SMTP только по флагу)."""
    if github_ready():
        return send_via_github(email, code)

    if brevo_ready():
        return send_via_brevo(email, code)

    if os.environ.get("MAIL_FORCE_SMTP") == "1" and smtp_ready():
        return send_via_smtp(email, code)

    return False, (
        "Почта не настроена: добавьте GITHUB_TOKEN и GITHUB_REPO "
        "в переменные Render"
    )


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class EmailStartIn(BaseModel):
    email: str = Field(min_length=5, max_length=120)


class EmailVerifyIn(BaseModel):
    email: str = Field(default="", max_length=120)
    challenge: str = Field(default="", max_length=64)
    code: str = Field(min_length=4, max_length=8)


# --------------------------------------------------------------------------
# Эндпоинты
# --------------------------------------------------------------------------


@router.get("/auth/email/status")
def email_status() -> dict:
    """Готова ли почта — фронт показывает вкладку по этому ответу."""
    return {
        "ready": github_ready() or brevo_ready() or smtp_ready(),
        "github": github_ready(),
        "brevo": brevo_ready(),
        "smtp": smtp_ready(),
    }


@router.post("/auth/email/start")
@_guard_db
def email_start(body: EmailStartIn) -> dict:
    """Отправляет код на почту, привязанную к аккаунту."""
    email = normalize_email(body.email)

    if not email:
        raise HTTPException(status_code=422, detail="Неверный адрес почты")

    store = _store()
    finder = getattr(store, "find_student_by_email", None)

    if not callable(finder):
        raise HTTPException(status_code=503, detail="Вход по почте недоступен")

    student = finder(email)

    if not student:
        return {
            "ok": True,
            "sent": False,
            "hint": "Эта почта не привязана ни к одному аккаунту",
        }

    flags = _api().student_flags(student["id"])

    if flags.get("blocked"):
        raise HTTPException(status_code=403, detail="Доступ ограничен")

    now = time.time()
    history = [t for t in _SENT.get(email, []) if now - t < 15 * 60]

    if len(history) >= MAX_SEND:
        raise HTTPException(
            status_code=429,
            detail="Слишком много писем. Подождите 15 минут.",
        )

    history.append(now)
    _SENT[email] = history

    code = issue_code(email, student["id"])
    sent, reason = send_code(email, code)

    return {
        "ok": True,
        "sent": sent,
        "hint": "Код отправлен на почту" if sent else (reason or "Не отправлено"),
    }


@router.post("/auth/email/verify")
def email_verify(body: EmailVerifyIn, response: Response = None) -> dict:
    """Проверяет код и выдаёт сессию."""
    challenge = (body.challenge or "").strip()
    email = _CHALLENGES.get(challenge, "") or normalize_email(body.email)

    if not email:
        raise HTTPException(status_code=422, detail="Неверный адрес почты")

    data = _CODES.get(email)

    if not data:
        raise HTTPException(status_code=401, detail="Код не запрашивался")

    if time.time() > data["expires"]:
        _CODES.pop(email, None)
        raise HTTPException(status_code=401, detail="Код истёк — запросите новый")

    data["attempts"] += 1

    if data["attempts"] > MAX_ATTEMPTS:
        _CODES.pop(email, None)
        raise HTTPException(status_code=429, detail="Слишком много попыток")

    if (body.code or "").strip() != data["code"]:
        raise HTTPException(status_code=401, detail="Неверный код")

    store = _store()
    student = store.get_student(data["student_id"])

    if not student:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    _CODES.pop(email, None)
    _CHALLENGES.pop(challenge, None)

    api = _api()
    ttl = 60 * 60 * 24 * 90

    from security import issue_token

    token = issue_token(
        {"sub": student["id"], "scope": "session"},
        api._settings.jwt_secret,
        ttl,
    )

    try:
        api._with_cookie(response, token, ttl)
    except Exception:  # noqa: BLE001
        pass

    return {
        "token": token,
        "expires_in": ttl,
        "student": {
            "id": student["id"],
            "name": student.get("full_name") or "",
            "class_name": student.get("class_name") or "",
        },
    }


@router.post("/profile/email")
@_guard_db
def set_email(body: EmailStartIn, authorization: str | None = Header(default=None)) -> dict:
    """Привязывает почту (нужна сессия)."""
    api = _api()

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Нужна авторизация")

    current = api.current_student(authorization, None)

    email = normalize_email(body.email)

    if not email:
        raise HTTPException(status_code=422, detail="Неверный адрес почты")

    store = _store()
    setter = getattr(store, "set_email", None)

    if not callable(setter):
        raise HTTPException(
            status_code=503,
            detail="Выполните sql/18_email.sql в Supabase",
        )

    setter(current["id"], email)

    return {"ok": True, "email": email}
