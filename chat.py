"""Чаты между учениками: поиск людей, переписка, «в сети».

Модель данных (см. sql/12_chat.sql):
    students.last_seen      — когда был на сайте (статус «в сети»)
    chat_messages           — сообщения один-на-один

Работает и с Supabase, и без него (в памяти процесса).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

# Префикс /api задан в api.py — здесь только пути.
router = APIRouter(tags=["chat"])

# Человек считается в сети, если был на сайте последние 3 минуты.
ONLINE_MINUTES = 3

# Ограничения
MAX_MESSAGE = 4000
MAX_SEARCH = 30


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class MessageIn(BaseModel):
    """Сообщение: текст, голосовое — или и то и другое."""

    to: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=MAX_MESSAGE)
    audio: str = Field(default="", max_length=12_000_000)
    audio_mime: str = Field(default="", max_length=80)
    audio_duration: int = Field(default=0, ge=0, le=600)


class ReadIn(BaseModel):
    of: str = Field(min_length=1, max_length=64)


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _store():
    return _api()._store


def _current(authorization: str | None = Header(default=None)):
    """FastAPI-зависимость: ученик из заголовка Authorization."""
    return _api().current_student(authorization)


def student_guard(authorization: str | None = Header(default=None)):  # noqa: ANN001
    """Зависимость для роутеров: проверяет ученика, возвращает его данные."""
    return _api().current_student(authorization)


# --------------------------------------------------------------------------
# Утилиты
# --------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse(value) -> datetime | None:
    text = _iso(value).replace("Z", "+00:00")

    if not text:
        return None

    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    return moment


def _has_supabase() -> bool:
    return hasattr(_store(), "_request")


_MEMORY: dict[str, list[dict]] = {"messages": []}


def _rows(table: str, params: dict) -> list[dict]:
    if not _has_supabase():
        rows = [dict(r) for r in _MEMORY.get(table, [])]

        for key, raw in params.items():
            if key in {"select", "order", "limit", "offset"}:
                continue

            value = str(raw)
            if not value.startswith("eq."):
                continue

            expected = value[3:]
            rows = [r for r in rows if str(r.get(key) or "") == expected]

        order = params.get("order") or ""
        if order:
            field, _, direction = order.partition(".")
            rows.sort(key=lambda r: str(r.get(field) or ""),
                      reverse=(direction == "desc"))

        limit = params.get("limit")
        if limit:
            try:
                rows = rows[: int(limit)]
            except ValueError:
                pass

        return rows

    try:
        return _store()._request("GET", table, params=params) or []
    except RuntimeError:
        return []


def _insert(table: str, body: dict) -> dict:
    if not _has_supabase():
        _MEMORY.setdefault(table, []).append(dict(body))
        return body

    try:
        _store()._request("POST", table, body=body, prefer="return=minimal")
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Таблица чата недоступна — выполните sql/12_chat.sql",
        ) from error

    return body


def _patch(table: str, params: dict, body: dict) -> None:
    if not _has_supabase():
        for row in _MEMORY.get(table, []):
            if all(str(row.get(k) or "") == str(v)[3:]
                   for k, v in params.items() if str(v).startswith("eq.")):
                row.update(body)
        return

    try:
        _store()._request("PATCH", table, params=params, body=body,
                          prefer="return=minimal")
    except RuntimeError:
        pass


# --------------------------------------------------------------------------
# Люди
# --------------------------------------------------------------------------


def _students() -> list[dict]:
    """Все ученики простым списком."""
    if not _has_supabase():
        store = _store()
        return [dict(row) for row in getattr(store, "students", {}).values()]

    try:
        return _store()._request(
            "GET",
            "students",
            params={
                "select": "id,full_name,class_name,avatar_url,avatar_color,last_seen",
                "limit": "1000",
            },
        ) or []
    except RuntimeError:
        return []


def _online(row: dict) -> bool:
    moment = _parse(row.get("last_seen"))

    if not moment:
        return False

    return (datetime.now(timezone.utc) - moment) < timedelta(minutes=ONLINE_MINUTES)


def _person(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "name": row.get("full_name") or "",
        "class_name": row.get("class_name") or "",
        "avatar_url": row.get("avatar_url") or "",
        "avatar_color": row.get("avatar_color") or "blue",
        "online": _online(row),
        "last_seen": _iso(row.get("last_seen")),
    }


def touch(student_id: str) -> None:
    """Отмечает активность — по ней считается «в сети»."""
    if not _has_supabase():
        store = _store()
        row = getattr(store, "students", {}).get(student_id)
        if row is not None:
            row["last_seen"] = _now()
        return

    try:
        _store()._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={"last_seen": _now()},
            prefer="return=minimal",
        )
    except RuntimeError:
        pass


# --------------------------------------------------------------------------
# Эндпоинты
# --------------------------------------------------------------------------


@router.post("/chat/ping")
def ping(student: dict = Depends(_current)) -> dict:
    """Отметка «я на сайте» — обновляет статус «в сети»."""
    touch(student["id"])
    return {"ok": True}


@router.get("/chat/people")
def people(
    q: str = Query(default="", max_length=80),
    student: dict = Depends(_current),
) -> dict:
    """Поиск людей по имени или фамилии.

    Пустой запрос — все, кто в сети и с кем уже есть переписка.
    """
    query = q.strip().lower()
    me = student["id"]

    found = []

    for row in _students():
        if row.get("id") == me:
            continue

        name = (row.get("full_name") or "").strip()
        if not name:
            continue

        if query and query not in name.lower():
            # Ищем и по отдельным словам: «миша хорошилов».
            words = query.split()
            low = name.lower()
            if not all(word in low for word in words):
                continue

        found.append(_person(row))

    # Сначала в сети, потом по алфавиту.
    found.sort(key=lambda p: (not p["online"], p["name"].lower()))

    return {"items": found[:MAX_SEARCH]}


@router.get("/chat/threads")
def threads(student: dict = Depends(_current)) -> dict:
    """Список переписок: собеседник, последнее сообщение, непрочитанные."""
    me = student["id"]

    messages = _rows(
        "chat_messages",
        {"select": "*", "order": "created_at.desc", "limit": "1000"},
    )

    by_person: dict[str, dict] = {}

    for row in messages:
        sender = str(row.get("sender_id") or "")
        receiver = str(row.get("receiver_id") or "")

        if me not in (sender, receiver):
            continue

        other = receiver if sender == me else sender
        info = by_person.setdefault(
            other,
            {"last": None, "unread": 0},
        )

        if info["last"] is None:
            info["last"] = row

        if receiver == me and not row.get("read_at"):
            info["unread"] += 1

    lookup = {row.get("id"): row for row in _students()}

    items = []

    for person_id, info in by_person.items():
        person = lookup.get(person_id)

        if not person:
            continue

        last = info["last"] or {}

        items.append(
            {
                **_person(person),
                "last_text": (
                    (last.get("text") or "").strip()
                    or ("Голосовое сообщение" if last.get("audio") else "")
                ),
                "last_time": _iso(last.get("created_at")),
                "last_from_me": str(last.get("sender_id")) == me,
                "unread": info["unread"],
            }
        )

    items.sort(key=lambda i: i["last_time"], reverse=True)

    total = sum(i["unread"] for i in items)

    return {"items": items, "unread": total}


@router.get("/chat/with/{person_id}")
def conversation(
    person_id: str,
    student: dict = Depends(_current),
) -> dict:
    """Переписка с одним человеком."""
    me = student["id"]

    lookup = {row.get("id"): row for row in _students()}
    person = lookup.get(person_id)

    if not person:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    touch(me)

    rows = _rows(
        "chat_messages",
        {"select": "*", "order": "created_at.asc", "limit": "500"},
    )

    items = []

    for row in rows:
        sender = str(row.get("sender_id") or "")
        receiver = str(row.get("receiver_id") or "")

        if {sender, receiver} != {me, person_id}:
            continue

        items.append(
            {
                "id": row.get("id"),
                "from_me": sender == me,
                "text": row.get("text") or "",
                "audio": row.get("audio") or "",
                "audio_mime": row.get("audio_mime") or "",
                "audio_duration": row.get("audio_duration") or 0,
                "time": _iso(row.get("created_at")),
                "read": bool(row.get("read_at")),
            }
        )

    return {"person": _person(person), "items": items}


@router.post("/chat/send")
def send(
    body: MessageIn,
    student: dict = Depends(_current),
) -> dict:
    """Отправляет сообщение: текст или голосовое."""
    me = student["id"]
    text = body.text.strip()
    audio = (body.audio or "").strip()

    if not text and not audio:
        raise HTTPException(status_code=422, detail="Пустое сообщение")

    if body.to == me:
        raise HTTPException(status_code=422, detail="Нельзя писать себе")

    lookup = {row.get("id"): row for row in _students()}

    if body.to not in lookup:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    message = {
        "id": str(uuid.uuid4()),
        "sender_id": me,
        "receiver_id": body.to,
        "text": text,
        "audio": audio,
        "audio_mime": (body.audio_mime or "audio/webm") if audio else "",
        "audio_duration": body.audio_duration if audio else 0,
        "read_at": None,
        "created_at": _now(),
    }

    _insert("chat_messages", message)

    touch(me)

    return {"ok": True, "id": message["id"]}


@router.post("/chat/read")
def mark_read(
    body: ReadIn,
    student: dict = Depends(_current),
) -> dict:
    """Отмечает сообщения от человека прочитанными."""
    me = student["id"]

    _patch(
        "chat_messages",
        {"receiver_id": f"eq.{me}", "sender_id": f"eq.{body.of}"},
        {"read_at": _now()},
    )

    return {"ok": True}


@router.get("/chat/unread")
def unread(student: dict = Depends(_current)) -> dict:
    """Сколько непрочитанных — для значка в меню."""
    me = student["id"]

    rows = _rows(
        "chat_messages",
        {"select": "*", "receiver_id": f"eq.{me}", "limit": "1000"},
    )

    return {"count": sum(1 for row in rows if not row.get("read_at"))}
