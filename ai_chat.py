"""ИИ-агент в чате: прокси к любому OpenAI-совместимому API.

Настройка (Render → Environment):
    AI_BASE_URL  = https://api.openai.com/v1   (или свой адрес)
    AI_API_KEY   = ключ
    AI_MODEL     = gpt-4o-mini   (необязательно)

Без ключа вкладка честно говорит, что ИИ не настроен.
"""

from __future__ import annotations

import os
import time

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(tags=["ai"])

# Сколько сообщений можно отправить за окно времени
MAX_MESSAGES = 30
WINDOW = 10 * 60

_USAGE: dict[str, list[float]] = {}

SYSTEM_PROMPT = """Ты — ИИ-агент внутри школьного дневника NSO Diary
(Новосибирская область, проект ученика 6 «Б» класса Михаила Хорошилова).

Ты помогаешь школьнику: объясняешь темы, разбираешь домашние задания,
подсказываешь, как пользоваться приложением.

Правила:
- отвечай по-русски, коротко и по делу;
- не выдумывай оценки и расписание — если просят данные, скажи,
  что они на странице «Дневник» и «Оценки»;
- не проси личные данные, пароли, cookies;
- если вопрос не про учёбу и не про приложение — мягко верни к теме;
- не упоминай, что ты языковая модель, говори как помощник дневника."""


def _api():
    import api

    return api


def ai_ready() -> bool:
    return bool(os.environ.get("AI_API_KEY"))


def _clean(value: str, fallback: str) -> str:
    """Названия вида «GPT 4 mini» не годятся — нужен id модели."""
    text = (value or "").strip()

    if not text or " " in text:
        return fallback

    return text


def models() -> dict[str, str]:
    """Три уровня: дешёвый, умный, максимальный.

    Переопределяются переменными AI_MODEL_FAST / SMART / DEEP.
    """
    base = os.environ.get("AI_MODEL") or ""

    return {
        "fast": _clean(os.environ.get("AI_MODEL_FAST", ""), base or "gpt-4o-mini"),
        "smart": _clean(os.environ.get("AI_MODEL_SMART", ""), base or "deepseek-chat"),
        "deep": _clean(os.environ.get("AI_MODEL_DEEP", ""), "deepseek-reasoner"),
    }


def _student(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Нужна авторизация")

    return _api().current_student(authorization, None)


class Message(BaseModel):
    role: str = Field(default="user", max_length=16)
    content: str = Field(default="", max_length=4000)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    history: list[Message] = Field(default_factory=list)
    # fast — быстро и дёшево, smart — обычный, deep — думает дольше
    mode: str = Field(default="smart", max_length=12)


@router.get("/ai/probe")
def ai_probe(mode: str = "fast") -> dict:
    """Проверяет шлюз живым запросом. Тратит 5 токенов."""
    key = os.environ.get("AI_API_KEY", "")
    base = (os.environ.get("AI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")

    if not key:
        return {"ok": False, "step": "env", "detail": "AI_API_KEY не задан"}

    table = models()
    model = table.get(mode, table["smart"])

    try:
        with httpx.Client(timeout=40) as client:
            response = client.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "ок"}],
                    "max_tokens": 5,
                },
            )
    except Exception as error:  # noqa: BLE001
        return {
            "ok": False,
            "step": "network",
            "detail": f"{type(error).__name__}: {str(error)[:120]}",
        }

    text = (response.text or "")[:300]

    return {
        "ok": response.status_code < 400,
        "step": "gateway",
        "model": model,
        "status": response.status_code,
        "body": text,
    }


@router.get("/ai/diag")
def ai_diag() -> dict:
    """Самопроверка: видит ли сервер ключ и базовый адрес."""
    key = os.environ.get("AI_API_KEY", "")
    base = os.environ.get("AI_BASE_URL", "")

    return {
        "key_present": bool(key),
        "key_len": len(key),
        "key_start": key[:6],
        "base": base,
        "models": models(),
    }


@router.get("/ai/status")
def ai_status() -> dict:
    return {
        "ready": ai_ready(),
        "models": models(),
    }


@router.post("/ai/chat")
def ai_chat(body: ChatIn, authorization: str | None = Header(default=None)) -> dict:
    student = _student(authorization)

    if not ai_ready():
        raise HTTPException(
            status_code=503,
            detail="ИИ не настроен: добавьте AI_API_KEY в переменные Render",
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

    base = (os.environ.get("AI_BASE_URL") or "https://api.openai.com/v1")
    base = base.rstrip("/")

    table = models()
    mode = body.mode if body.mode in table else "smart"
    model = table[mode]

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "system",
            "content": (
                f"Ученик: {student.get('full_name') or 'ученик'}, "
                f"класс: {student.get('class_name') or 'не указан'}."
            ),
        },
    ]

    for item in body.history[-10:]:
        role = item.role if item.role in {"user", "assistant"} else "user"

        if item.content.strip():
            messages.append({"role": role, "content": item.content[:4000]})

    messages.append({"role": "user", "content": body.message})

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.6 if mode != "deep" else 0.4,
        "max_tokens": 700 if mode != "deep" else 1600,
    }

    try:
        with httpx.Client(timeout=60) as client:
            response = client.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {os.environ['AI_API_KEY']}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )

    except httpx.TimeoutException as error:
        raise HTTPException(
            status_code=504, detail="ИИ не успел ответить, попробуйте ещё раз"
        ) from error

    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=502, detail=f"Нет связи с ИИ: {type(error).__name__}"
        ) from error

    if response.status_code == 401:
        raise HTTPException(status_code=503, detail="Ключ ИИ неверный")

    if response.status_code == 429:
        raise HTTPException(
            status_code=429, detail="ИИ перегружен, попробуйте позже"
        )

    if response.status_code >= 400:
        text = response.text[:200]

        raise HTTPException(
            status_code=502,
            detail=f"ИИ ответил ошибкой {response.status_code}: {text}",
        )

    try:
        data = response.json()
        reply = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, ValueError) as error:
        raise HTTPException(
            status_code=502, detail="Непонятный ответ от ИИ"
        ) from error

    return {
        "reply": (reply or "").strip()[:8000],
        "model": model,
        "mode": mode,
    }
