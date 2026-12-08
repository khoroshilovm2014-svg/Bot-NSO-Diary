"""ИИ-агент в чате NSO Diary.

Поддерживает двух провайдеров:

1. GigaChat (Сбер) — российский, работает без VPN.
   Переменные: GIGACHAT_CLIENT_ID, GIGACHAT_CLIENT_SECRET,
               GIGACHAT_MODEL (по умолчанию GigaChat).

2. Любой OpenAI-совместимый API (OpenRouter, TokenRouter, …).
   Переменные: AI_BASE_URL, AI_API_KEY, AI_MODEL.

Если задан GIGACHAT_CLIENT_ID — используется GigaChat.
"""

from __future__ import annotations

import base64
import os
import time
import uuid

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(tags=["ai"])

MAX_MESSAGES = 30
WINDOW = 10 * 60

_USAGE: dict[str, list[float]] = {}
_TOKEN: dict[str, object] = {"value": "", "expires": 0.0}

GIGA_OAUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGA_API = "https://gigachat.devices.sberbank.ru/api/v1"

SYSTEM_PROMPT = """Ты — ИИ-агент внутри школьного дневника NSO Diary
(Новосибирская область, проект ученика 6 «Б» класса).

Ты помогаешь школьнику: объясняешь темы, разбираешь домашние задания,
подсказываешь, как пользоваться приложением.

Правила:
- отвечай по-русски, коротко и по делу;
- не выдумывай оценки и расписание — если просят данные, скажи,
  что они на странице «Дневник» и «Оценки»;
- не проси личные данные, пароли, cookies;
- если вопрос не про учёбу и не про приложение — мягко верни к теме;
- говори как помощник дневника, не упоминай языковые модели."""


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _student(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Нужна авторизация")

    return _api().current_student(authorization, None)


# --------------------------------------------------------------------------
# Провайдеры
# --------------------------------------------------------------------------


def gigachat_ready() -> bool:
    if os.environ.get("GIGACHAT_AUTH_KEY"):
        return True

    return bool(
        os.environ.get("GIGACHAT_CLIENT_ID")
        and os.environ.get("GIGACHAT_CLIENT_SECRET")
    )


def openai_ready() -> bool:
    return bool(os.environ.get("AI_API_KEY"))


def ai_ready() -> bool:
    return gigachat_ready() or openai_ready()


def provider() -> str:
    return "gigachat" if gigachat_ready() else "openai"


def current_model() -> str:
    if gigachat_ready():
        return os.environ.get("GIGACHAT_MODEL") or "GigaChat"

    value = (os.environ.get("AI_MODEL") or "").strip()

    if not value or " " in value:
        return "deepseek-chat"

    return value


def _verify() -> bool:
    """У GigaChat сертификат Минцифры — без него httpx не доверяет."""
    return os.environ.get("GIGACHAT_VERIFY", "0") == "1"


# --------------------------------------------------------------------------
# GigaChat: токен по OAuth, живёт 30 минут
# --------------------------------------------------------------------------


def giga_token() -> str:
    now = time.time()

    if _TOKEN["value"] and float(_TOKEN["expires"] or 0) > now + 60:
        return str(_TOKEN["value"])

    # Сбер выдаёт готовую base64-строку — используем её как есть.
    auth_key = os.environ.get("GIGACHAT_AUTH_KEY", "").strip()

    if auth_key:
        basic = auth_key
    else:
        client_id = os.environ.get("GIGACHAT_CLIENT_ID", "")
        secret = os.environ.get("GIGACHAT_CLIENT_SECRET", "")
        basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()

    try:
        with httpx.Client(timeout=30, verify=_verify()) as client:
            response = client.post(
                GIGA_OAUTH,
                headers={
                    "Authorization": f"Basic {basic}",
                    "RqUID": str(uuid.uuid4()),
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data={"scope": os.environ.get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")},
            )
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=502,
            detail=f"GigaChat не отвечает: {type(error).__name__}",
        ) from error

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"GigaChat отклонил ключи ({response.status_code}): "
                   f"{(response.text or '')[:160]}",
        )

    try:
        data = response.json()
        token = data["access_token"]
    except Exception as error:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail="GigaChat вернул непонятный ответ"
        ) from error

    _TOKEN["value"] = token
    _TOKEN["expires"] = float(data.get("expires_at") or 0) / 1000 or (now + 1500)

    return token


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class Message(BaseModel):
    role: str = Field(default="user", max_length=16)
    content: str = Field(default="", max_length=4000)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    history: list[Message] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Проверки
# --------------------------------------------------------------------------


@router.get("/ai/status")
def ai_status() -> dict:
    return {
        "ready": ai_ready(),
        "provider": provider(),
        "model": current_model(),
    }


@router.get("/ai/diag")
def ai_diag() -> dict:
    key = os.environ.get("AI_API_KEY", "")

    return {
        "provider": provider(),
        "gigachat": gigachat_ready(),
        "gigachat_auth_key": bool(os.environ.get("GIGACHAT_AUTH_KEY")),
        "gigachat_id_len": len(os.environ.get("GIGACHAT_CLIENT_ID", "")),
        "gigachat_secret_len": len(os.environ.get("GIGACHAT_CLIENT_SECRET", "")),
        "key_present": bool(key),
        "key_len": len(key),
        "base": os.environ.get("AI_BASE_URL", ""),
        "model": current_model(),
        "tls_verify": _verify(),
    }


@router.get("/ai/probe")
def ai_probe(model: str = "") -> dict:
    """Живая проверка: один короткий запрос к провайдеру."""
    if not ai_ready():
        return {"ok": False, "step": "env", "detail": "Ключи не заданы"}

    chosen = (model or current_model()).strip()

    try:
        reply = _complete(
            [{"role": "user", "content": "ответь одним словом: ок"}],
            chosen,
        )
    except HTTPException as error:
        return {
            "ok": False,
            "step": "gateway",
            "provider": provider(),
            "model": chosen,
            "detail": error.detail,
        }

    return {
        "ok": True,
        "provider": provider(),
        "model": chosen,
        "reply": reply[:200],
    }


@router.get("/ai/models")
def ai_models() -> dict:
    """Какие модели доступны ключу."""
    if not ai_ready():
        return {"ok": False, "detail": "Ключи не заданы"}

    try:
        if gigachat_ready():
            token = giga_token()

            with httpx.Client(timeout=30, verify=_verify()) as client:
                response = client.get(
                    f"{GIGA_API}/models",
                    headers={"Authorization": f"Bearer {token}"},
                )
        else:
            base = (os.environ.get("AI_BASE_URL")
                    or "https://api.openai.com/v1").rstrip("/")

            with httpx.Client(timeout=30) as client:
                response = client.get(
                    f"{base}/models",
                    headers={"Authorization": f"Bearer {os.environ.get('AI_API_KEY', '')}"},
                )
    except httpx.HTTPError as error:
        return {"ok": False, "step": "network", "detail": type(error).__name__}

    if response.status_code >= 400:
        return {
            "ok": False,
            "step": "gateway",
            "status": response.status_code,
            "body": (response.text or "")[:400],
        }

    try:
        payload = response.json()
        rows = payload.get("data") if isinstance(payload, dict) else payload
        ids = [
            row.get("id")
            for row in (rows or [])
            if isinstance(row, dict) and row.get("id")
        ]
    except Exception:  # noqa: BLE001
        return {"ok": False, "step": "parse", "body": (response.text or "")[:300]}

    return {"ok": True, "count": len(ids), "models": sorted(ids)[:200]}


# --------------------------------------------------------------------------
# Запрос к модели
# --------------------------------------------------------------------------


def _complete(messages: list[dict], model: str) -> str:
    if gigachat_ready():
        token = giga_token()
        base = GIGA_API
    else:
        token = os.environ.get("AI_API_KEY", "")
        base = (os.environ.get("AI_BASE_URL")
                or "https://api.openai.com/v1").rstrip("/")

    try:
        with httpx.Client(timeout=90, verify=_verify()) as client:
            response = client.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": messages,
                    "temperature": 0.6,
                    "max_tokens": 900,
                },
            )
    except httpx.TimeoutException as error:
        raise HTTPException(
            status_code=504, detail="ИИ не успел ответить"
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=502, detail=f"Нет связи с ИИ: {type(error).__name__}"
        ) from error

    if response.status_code == 401:
        raise HTTPException(
            status_code=503, detail="Ключи ИИ неверные (401)"
        )

    if response.status_code == 403:
        raise HTTPException(
            status_code=503,
            detail="Провайдер запретил запрос (403): проверьте IP-ограничения ключа",
        )

    if response.status_code == 429:
        raise HTTPException(
            status_code=429, detail="ИИ перегружен, попробуйте позже"
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"Ошибка {response.status_code}: {(response.text or '')[:160]}",
        )

    try:
        data = response.json()
        return (data["choices"][0]["message"]["content"] or "").strip()
    except Exception as error:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail="Непонятный ответ от ИИ"
        ) from error


# --------------------------------------------------------------------------
# Сам чат
# --------------------------------------------------------------------------


@router.post("/ai/chat")
def ai_chat(body: ChatIn, authorization: str | None = Header(default=None)) -> dict:
    student = _student(authorization)

    if not ai_ready():
        raise HTTPException(
            status_code=503,
            detail="ИИ не настроен: добавьте GIGACHAT_CLIENT_ID и "
                   "GIGACHAT_CLIENT_SECRET в переменные Render",
        )

    now = time.time()
    history = [t for t in _USAGE.get(student["id"], []) if now - t < WINDOW]

    if len(history) >= MAX_MESSAGES:
        raise HTTPException(
            status_code=429,
            detail="Слишком много сообщений. Подождите немного.",
        )

    history.append(now)
    _USAGE[student["id"]] = history

    # GigaChat разрешает только одно system-сообщение — склеиваем в одно.
    about = (
        f"Ученик: {student.get('full_name') or 'ученик'}, "
        f"класс: {student.get('class_name') or 'не указан'}."
    )

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + about},
    ]

    for item in body.history[-10:]:
        role = item.role if item.role in {"user", "assistant"} else "user"

        if item.content.strip():
            messages.append({"role": role, "content": item.content[:4000]})

    messages.append({"role": "user", "content": body.message})

    model = current_model()
    reply = _complete(messages, model)

    return {
        "reply": reply[:8000],
        "model": model,
        "provider": provider(),
    }
