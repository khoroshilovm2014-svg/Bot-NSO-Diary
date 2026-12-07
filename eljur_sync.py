"""Синхронизация дневника напрямую с портала (без Selenium).

    1. Приложение один раз отдаёт cookies → POST /api/eljur/session
    2. Сервер хранит их зашифрованными в students.eljur_cookies
    3. POST /api/eljur/sync качает недели параллельно и пишет
       оценки и домашку в базу

Нужна миграция sql/19_eljur.sql.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import json
import re

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

import eljur

router = APIRouter(tags=["eljur"])


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _store():
    return _api().get_store()


def _current(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Нужна авторизация")

    return _api().current_student(authorization, None)


# --------------------------------------------------------------------------
# Шифрование cookies (ключ из jwt_secret, отдельная переменная не нужна)
# --------------------------------------------------------------------------


def _fernet():
    from cryptography.fernet import Fernet

    secret = _api()._settings.jwt_secret.encode()
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())

    return Fernet(key)


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(blob: str) -> str:
    try:
        return _fernet().decrypt(blob.encode()).decode()
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class SessionIn(BaseModel):
    cookies: str = Field(default="", max_length=8000)
    jar: dict[str, str] = Field(default_factory=dict)
    user_id: str = Field(default="u.20", max_length=40)


class SyncIn(BaseModel):
    weeks: int = Field(default=20, ge=1, le=60)


# --------------------------------------------------------------------------
# Даты недель
# --------------------------------------------------------------------------


def monday_of_week(offset: int) -> datetime.date:
    """offset 0 — текущая неделя, 1 — прошлая."""
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday())

    return monday - datetime.timedelta(weeks=offset)


def day_date(week: int, day_index: int) -> str:
    """Понедельник недели + номер дня (0 — понедельник)."""
    monday = monday_of_week(max(week, 0))

    return (monday + datetime.timedelta(days=day_index)).isoformat()


# --------------------------------------------------------------------------
# Эндпоинты
# --------------------------------------------------------------------------


@router.post("/eljur/session")
def save_session(
    body: SessionIn,
    authorization: str | None = Header(default=None),
) -> dict:
    """Принимает cookies портала и проверяет, что они рабочие."""
    student = _current(authorization)

    jar = body.jar or eljur.cookies_from_string(body.cookies)

    if not jar:
        raise HTTPException(status_code=422, detail="Нет cookies")

    client = eljur.Eljur(jar, body.user_id)

    try:
        days = client.week(0)
    except eljur.SessionExpired as error:
        raise HTTPException(
            status_code=401, detail="Cookies не подходят — войдите заново"
        ) from error
    except eljur.PortalBlocked as error:
        raise HTTPException(
            status_code=503, detail="Портал временно блокирует запросы"
        ) from error
    except Exception as error:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=f"Портал не ответил: {type(error).__name__}",
        ) from error
    finally:
        client.close()

    store = _store()
    saver = getattr(store, "set_eljur", None)

    if not callable(saver):
        raise HTTPException(
            status_code=503,
            detail="Выполните sql/19_eljur.sql в Supabase",
        )

    saver(student["id"], encrypt(json.dumps(jar)), body.user_id)

    return {
        "ok": True,
        "days": len(days),
        "lessons": sum(len(d.lessons) for d in days),
        "user_id": body.user_id,
    }


@router.get("/eljur/status")
def eljur_status(authorization: str | None = Header(default=None)) -> dict:
    student = _current(authorization)
    blob = student.get("eljur_cookies") or ""

    return {
        "connected": bool(blob),
        "user_id": student.get("eljur_user") or "",
        "synced_at": student.get("eljur_synced_at") or "",
    }


@router.post("/eljur/sync")
def eljur_sync(
    body: SyncIn,
    authorization: str | None = Header(default=None),
) -> dict:
    """Параллельно качает недели, сохраняет оценки и домашку."""
    student = _current(authorization)

    blob = student.get("eljur_cookies") or ""

    if not blob:
        raise HTTPException(status_code=400, detail="Сначала привяжите портал")

    jar = json.loads(decrypt(blob) or "{}")

    if not jar:
        raise HTTPException(status_code=401, detail="Сессия портала испорчена")

    user_id = student.get("eljur_user") or "u.20"

    try:
        data = asyncio.run(
            eljur.weeks_async(jar, user_id, weeks=body.weeks, limit=6)
        )
    except eljur.SessionExpired as error:
        raise HTTPException(
            status_code=401, detail="Сессия протухла — войдите заново"
        ) from error
    except eljur.PortalBlocked as error:
        raise HTTPException(
            status_code=503, detail="Портал блокирует запросы, попробуйте позже"
        ) from error

    store = _store()

    # --- оценки ---
    existing = {
        (row.get("subject"), row.get("mark"), str(row.get("mark_date")))
        for row in (store.list_marks(student["id"]) or [])
    }

    marks_rows: list[dict] = []
    seen = set(existing)

    for week, days in data.items():
        for index, day in enumerate(days):
            iso = day_date(week, index)

            for lesson in day.lessons:
                for mark in lesson.marks:
                    key = (lesson.subject, mark, iso)

                    if key in seen:
                        continue

                    seen.add(key)
                    marks_rows.append(
                        {
                            "subject": lesson.subject,
                            "mark": mark,
                            "mark_date": iso,
                        }
                    )

    saved_marks = store.insert_marks(student["id"], marks_rows) \
        if marks_rows else 0

    # --- домашние задания ---
    class_name = student.get("class_name") or ""

    existing_hw = {
        (row.get("subject"), str(row.get("due_date")), row.get("task"))
        for row in (store.list_homework(class_name) or [])
    }

    hw_rows: list[dict] = []
    hw_seen = set(existing_hw)

    for week, days in data.items():
        for index, day in enumerate(days):
            iso = day_date(week, index)

            for lesson in day.lessons:
                if not lesson.homework:
                    continue

                key = (lesson.subject, iso, lesson.homework)

                if key in hw_seen:
                    continue

                hw_seen.add(key)
                hw_rows.append(
                    {
                        "class_name": class_name,
                        "subject": lesson.subject,
                        "day_of_week": index + 1,
                        "due_date": iso,
                        "task": lesson.homework,
                    }
                )

    saved_hw = store.insert_homework(hw_rows) if hw_rows else 0

    marker = getattr(store, "mark_eljur_synced", None)

    if callable(marker):
        marker(student["id"])

    return {
        "ok": True,
        "weeks": len(data),
        "days": sum(len(d) for d in data.values()),
        "marks_added": saved_marks,
        "homework_added": saved_hw,
    }
