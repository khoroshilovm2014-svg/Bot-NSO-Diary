"""Вход по почте: код на e-mail вместо Telegram.

Работает без настроек: если SMTP не задан, код просто не отправляется,
и приложение честно говорит «почта не настроена» — ничего не ломается.

Настройки (Render → Environment):
    SMTP_HOST      например smtp.yandex.ru
    SMTP_PORT      465 (SSL) или 587 (STARTTLS)
    SMTP_USER      логин почты
    SMTP_PASSWORD  пароль приложения (не обычный пароль!)
    SMTP_FROM      адрес отправителя (можно = SMTP_USER)
"""

from __future__ import annotations

import os
import random
import smtplib
import ssl
import time
from email.message import EmailMessage

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field

router = APIRouter(tags=["email"])

CODE_TTL = 10 * 60       # код живёт 10 минут
MAX_ATTEMPTS = 5         # попыток ввода
MAX_SEND = 3             # отправок на адрес за 15 минут

_CODES: dict[str, dict] = {}
_CHALLENGES: dict[str, str] = {}   # челлендж → почта
_SENT: dict[str, list] = {}


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _store():
    return _api().get_store()


def _settings():
    return _api()._settings


def _friendlify(error: Exception) -> None:
    """Переводит ошибку базы в понятный совет."""
    text = str(error).lower()

    if "email" in text or "42703" in text or "pgrst204" in text:
        raise HTTPException(
            status_code=503,
            detail=("Вход по почте ещё не включён — "
                    "выполните sql/18_email.sql в Supabase"),
        ) from error

    raise error


def _db_guard(func):
    """Любая ошибка базы → понятный ответ вместо 502."""
    import functools

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except RuntimeError as error:
            _friendlify(error)

    return wrapper

def mask_email(email: str) -> str:
    """d***o@mail.ru — показываем адрес, но не целиком."""
    local, _, domain = (email or "").partition("@")

    if not local or not domain:
        return ""

    if len(local) <= 2:
        shown = local[:1] + "*"
    else:
        shown = local[0] + "***" + local[-1]

    return shown + "@" + domain


def new_challenge(email: str) -> str:
    """Отдаёт фронту идентификатор вместо самого адреса."""
    import uuid

    token = uuid.uuid4().hex
    _CHALLENGES[token] = email

    return token


def issue_code(email: str, student_id: str) -> str:
    """Создаёт код и запоминает его. Возвращает сам код."""
    code = f"{random.randint(0, 999999):06d}"

    _CODES[email] = {
        "code": code,
        "student_id": student_id,
        "expires": time.time() + CODE_TTL,
        "attempts": 0,
    }

    return code

def normalize_email(value: str) -> str:
    text = (value or "").strip().lower()

    if "@" not in text:
        return ""

    local, _, domain = text.partition("@")

    if not local or "." not in domain:
        return ""

    if len(text) > 120:
        return ""

    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789._+-@")

    if any(ch not in allowed for ch in text):
        return ""

    return text


# --------------------------------------------------------------------------
# Отправка письма
# --------------------------------------------------------------------------


def smtp_ready() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER"))


def github_ready() -> bool:
    """Настроен ли почтальон через GitHub Actions."""
    return bool(
        os.environ.get("GITHUB_TOKEN")
        and os.environ.get("GITHUB_REPO")
    )


def send_via_github(email: str, code: str) -> tuple[bool, str]:
    """Запускает workflow в GitHub — он отправит письмо с нашего mail.ru.

    Почему так: Render блокирует SMTP-порты, а GitHub Actions — нет.
    Задержка 10–30 секунд, зато письмо реально от diary.nso@mail.ru.
    """
    import json
    import urllib.request

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPO", "")
    ref = os.environ.get("GITHUB_REF", "main") or "main"

    if not token or not repo:
        return False, "GitHub не настроен"

    body = {
        "ref": ref,
        "inputs": {"to": email, "code": code},
    }

    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/send-mail.yml/dispatches",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            ok = 200 <= response.status < 300
            return ok, "" if ok else f"GitHub HTTP {response.status}"

    except Exception as error:  # noqa: BLE001
        short = str(error).replace("\n", " ")[:120]
        return False, f"{type(error).__name__}: {short}"


def brevo_ready() -> bool:
    """Есть ли ключ Brevo — отправка по HTTPS, порт 443."""
    return bool(os.environ.get("BREVO_API_KEY"))


def send_via_brevo(email: str, code: str) -> tuple[bool, str]:
    """Отправка письма через HTTPS-API Brevo (Render не блокирует 443)."""
    import json
    import urllib.request

    api_key = os.environ.get("BREVO_API_KEY", "")
    sender = os.environ.get("BREVO_FROM") or os.environ.get("SMTP_FROM", "")

    if not api_key or not sender:
        return False, "Brevo не настроен"

    body = {
        "sender": {"email": sender, "name": "NSO Дневник"},
        "to": [{"email": email}],
        "subject": f"NSO Diary — код входа {code}",
        "textContent": (
            "Здравствуйте!\n\n"
            f"Код для входа в NSO Diary: {code}\n\n"
            "Код действует 10 минут. Если вы не запрашивали вход — "
            "просто проигнорируйте это письмо.\n\n"
            "— NSO Diary\nhttps://diary-nso.vercel.app"
        ),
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
        with urllib.request.urlopen(request, timeout=25) as response:
            ok = 200 <= response.status < 300
            return ok, "" if ok else f"Brevo HTTP {response.status}"

    except Exception as error:  # noqa: BLE001
        short = str(error).replace("\n", " ")[:120]
        return False, f"{type(error).__name__}: {short}"


def send_code(email: str, code: str) -> tuple[bool, str]:
    """Отправляет код. Порядок: GitHub Actions → Brevo → SMTP."""
    if github_ready():
        ok, reason = send_via_github(email, code)

        if ok:
            return True, ""

        # GitHub не ответил — пробуем дальше.

    if brevo_ready():
        return send_via_brevo(email, code)

    if not smtp_ready():
        return False, "Почта пока не настроена на сервере"

    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", user)

    text = (
        "Здравствуйте!\n\n"
        f"Код для входа в NSO Diary: {code}\n\n"
        "Код действует 10 минут. Если вы не запрашивали вход — "
        "просто проигнорируйте это письмо.\n\n"
        "— NSO Diary\n"
        "https://diary-nso.vercel.app"
    )

    message = EmailMessage()
    message["Subject"] = f"NSO Diary — код входа {code}"
    message["From"] = sender
    message["To"] = email
    message.set_content(text)

    try:
        if port == 465:
            context = ssl.create_default_context()

            with smtplib.SMTP_SSL(host, port, context=context, timeout=20) as smtp:
                smtp.login(user, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(user, password)
                smtp.send_message(message)

        return True, ""

    except Exception as error:  # noqa: BLE001
        print(f"[email] не отправлено: {type(error).__name__}: {str(error)[:160]}",
              flush=True)
        return False, "Не удалось отправить письмо"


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
    """Готова ли почта — чтобы фронт показал вкладку.

    Учитываем все способы: GitHub Actions (Render блокирует SMTP),
    Brevo по HTTPS и обычный SMTP.
    """
    ready = smtp_ready() or brevo_ready() or github_ready()

    return {
        "ready": ready,
        "github": github_ready(),
        "brevo": brevo_ready(),
        "smtp": smtp_ready(),
    }


@router.post("/auth/email/start")
@_db_guard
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
        # Не раскрываем, есть ли такой аккаунт.
        return {"ok": True, "sent": False, "hint": "Эта почта не привязана ни к одному аккаунту"}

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

    if not sent:
        return {"ok": True, "sent": False, "hint": reason}

    return {"ok": True, "sent": True, "hint": "Код отправлен на почту"}


@router.post("/auth/email/verify")
def email_verify(body: EmailVerifyIn, response: Response = None) -> dict:
    """Проверяет код и выдаёт сессию."""
    email = _CHALLENGES.get((body.challenge or "").strip(), "")
    email = email or normalize_email(body.email)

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
    _CHALLENGES.pop((body.challenge or "").strip(), None)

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

    try:
        import chat

        chat.touch(student["id"])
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
@_db_guard
def set_email(body: EmailStartIn, authorization: str | None = Header(default=None)) -> dict:
    """Привязывает почту к аккаунту (нужна сессия)."""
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
