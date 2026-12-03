"""Чаты: личные переписки, группы (чат класса, общий чат), «в сети».

Модель данных (см. sql/12_chat.sql и sql/15_group_chat.sql):
    students.last_seen        — когда был на сайте (статус «в сети»)
    chat_messages             — личные сообщения один-на-один
    chat_groups               — группы: чат класса и общий чат
    chat_group_messages       — сообщения в группах
    chat_group_reads          — докуда дочитал каждый ученик

Работает и с Supabase, и без него (в памяти процесса).
"""

from __future__ import annotations

import hashlib
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

# Префикс /api задан в api.py — здесь только пути.
router = APIRouter(tags=["chat"])

# Человек считается в сети, если был на сайте последние 3 минуты.
ONLINE_MINUTES = 3

# Основатель проекта — его сообщения подсвечиваются голубым.
# Можно переопределить переменной окружения OWNER_IDS (через запятую).
OWNER_IDS = {
    item.strip()
    for item in (
        __import__("os").environ.get("OWNER_IDS")
        or "7bd86473-6cb6-4579-8ecb-8dff07375be1"
    ).split(",")
    if item.strip()
}

# Дополнительно узнаём основателя по имени — если он зашёл с нового
# устройства, у него другой id, но имя то же.
OWNER_NAMES = {
    "хорошилов михаил",
    "михаил хорошилов",
}


def _is_owner(student_id) -> bool:
    """Это основатель проекта?"""
    if not student_id:
        return False

    return str(student_id) in OWNER_IDS or _owner_by_name(str(student_id))


def _owner_by_name(student_id: str) -> bool:
    try:
        row = _lookup_row(student_id)
    except Exception:  # noqa: BLE001
        return False

    if not row:
        return False

    name = " ".join((row.get("full_name") or "").lower().split())

    return name in OWNER_NAMES


def _lookup_row(student_id: str) -> dict:
    """Строка ученика по id — с коротким кешем на время запроса."""
    key = str(student_id)
    now = time.time()

    cached = _LOOKUP_CACHE.get(key)

    # Кеш на минуту: имя и аватар могут поменяться.
    if cached and now - cached[0] < 60:
        return cached[1]

    found = {}

    for row in _students():
        if str(row.get("id")) == key:
            found = row
            break

    _LOOKUP_CACHE[key] = (now, found)
    return found


_LOOKUP_CACHE: dict[str, tuple] = {}

# Ограничения
MAX_MESSAGE = 4000
MAX_SEARCH = 30


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class MessageIn(BaseModel):
    """Личное сообщение."""

    to: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=MAX_MESSAGE)


class ReadIn(BaseModel):
    of: str = Field(min_length=1, max_length=64)


class GroupMessageIn(BaseModel):
    """Сообщение в группу."""

    group: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=MAX_MESSAGE)


class GroupReadIn(BaseModel):
    group: str = Field(min_length=1, max_length=64)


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


def _upsert(table: str, body: dict) -> dict:
    """Вставляет или обновляет строку по первичному ключу."""
    if not _has_supabase():
        key = body.get("id") or (
            str(body.get("group_id")) + "|" + str(body.get("student_id"))
        )

        for row in _MEMORY.setdefault(table, []):
            existing = row.get("id") or (
                str(row.get("group_id")) + "|" + str(row.get("student_id"))
            )
            if existing == key:
                row.update(body)
                return body

        _MEMORY[table].append(dict(body))
        return body

    try:
        _store()._request(
            "POST",
            table,
            body=body,
            prefer="return=minimal,resolution=merge-duplicates",
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Таблица групп недоступна — выполните sql/15_group_chat.sql",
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
                "select": "id,full_name,class_name,avatar_url,avatar_color,last_seen,login",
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
        "is_owner": _is_owner(row.get("id")),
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


# --------------------------------------------------------------------------
# Группы: чат класса и общий чат
# --------------------------------------------------------------------------

GENERAL_GROUP = "all"
GENERAL_NAME = "Все ученики"


def _class_group_id(class_name: str) -> str:
    """Стабильный id чата класса: «9 «А»» → «class-<хеш>»."""
    digest = hashlib.md5(
        (class_name or "").strip().lower().encode("utf-8")
    ).hexdigest()[:12]
    return "class-" + digest


def _group_title(class_name: str) -> str:
    clean = (class_name or "").strip()
    return "Класс " + clean if clean else "Мой класс"


def _ensure_group(group_id: str, name: str, kind: str,
                  class_name: str = "") -> None:
    """Создаёт группу, если её ещё нет."""
    found = _rows("chat_groups", {"id": f"eq.{group_id}", "limit": "1"})

    if found:
        return

    try:
        _insert(
            "chat_groups",
            {
                "id": group_id,
                "name": name,
                "kind": kind,
                "class_name": class_name,
                "created_at": _now(),
            },
        )
    except HTTPException:
        # Уже создал кто-то другой — это нормально.
        pass


def _my_groups(student: dict) -> list[dict]:
    """Группы ученика. Сейчас есть только общий чат — без чатов классов."""
    _ensure_group(GENERAL_GROUP, GENERAL_NAME, "general")

    return [
        row
        for row in _rows("chat_groups", {"select": "*", "limit": "100"})
        if str(row.get("id")) == GENERAL_GROUP
    ]


def _allowed_group(group_id: str, student: dict) -> dict:
    """Проверяет, что ученик состоит в группе, и отдаёт её."""
    for row in _my_groups(student):
        if str(row.get("id")) == group_id:
            return row

    raise HTTPException(status_code=404, detail="Группа не найдена")


def _class_members(class_name: str) -> int:
    if not (class_name or "").strip():
        return 0

    return sum(
        1
        for row in _students()
        if (row.get("class_name") or "").strip() == class_name.strip()
    )


def _last_read(group_id: str, student_id: str) -> str:
    """Докуда ученик дочитал группу."""
    rows = _rows(
        "chat_group_reads",
        {"group_id": f"eq.{group_id}", "student_id": f"eq.{student_id}",
         "limit": "1"},
    )

    return str(rows[0].get("last_read_at")) if rows else ""


def _set_last_read(group_id: str, student_id: str) -> None:
    try:
        _upsert(
            "chat_group_reads",
            {
                "group_id": group_id,
                "student_id": student_id,
                "last_read_at": _now(),
            },
        )
    except HTTPException:
        pass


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
                "last_text": (last.get("text") or "").strip(),
                "last_time": _iso(last.get("created_at")),
                "last_from_me": str(last.get("sender_id")) == me,
                "unread": info["unread"],
            }
        )

    items.sort(key=lambda i: i["last_time"], reverse=True)

    total = sum(i["unread"] for i in items)

    return {"items": items, "unread": total}


@router.get("/chat/person/{person_id}")
def person_card(
    person_id: str,
    student: dict = Depends(_current),
) -> dict:
    """Карточка ученика — открывается по нажатию на имя в чате."""
    lookup = {row.get("id"): row for row in _students()}
    row = lookup.get(person_id)

    if not row:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    data = _person(row)

    # Немного статистики для карточки.
    marks: list[dict] = []

    try:
        marks = getattr(_store(), "list_marks", lambda _: [])(person_id) or []
    except Exception:  # noqa: BLE001
        marks = []

    numbers = []

    for item in marks:
        try:
            numbers.append(float(str(item.get("mark") or "").replace(",", ".")))
        except ValueError:
            continue

    data["marks"] = len(numbers)
    data["average"] = (
        round(sum(numbers) / len(numbers), 2) if numbers else None
    )
    data["bio"] = row.get("bio") or ""

    return {"person": data}


@router.get("/chat/with/{person_id}")
def conversation(
    person_id: str,
    student: dict = Depends(_current),
) -> dict:
    """Переписка с одним человеком."""
    me = student["id"]

    lookup = {row.get("id"): row for row in _students()}
    person = lookup.get(person_id)
    me_row = lookup.get(me) or {}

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
                "sender_id": sender,
                "name": (
                    (me_row.get("full_name") if sender == me
                     else person.get("full_name")) or ""
                ),
                "avatar_url": (
                    (me_row.get("avatar_url") if sender == me
                     else person.get("avatar_url")) or ""
                ),
                "avatar_color": (
                    (me_row.get("avatar_color") if sender == me
                     else person.get("avatar_color")) or "blue"
                ),
                "is_owner": _is_owner(sender),
                "text": row.get("text") or "",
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
    """Отправляет личное сообщение."""
    me = student["id"]
    text = body.text.strip()

    if not text:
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


# --------------------------------------------------------------------------
# Групповые чаты
# --------------------------------------------------------------------------


@router.get("/chat/groups")
def group_chats(student: dict = Depends(_current)) -> dict:
    """Группы ученика с последним сообщением и непрочитанными."""
    me = student["id"]

    rows = _rows(
        "chat_group_messages",
        {"select": "*", "order": "created_at.desc", "limit": "1000"},
    )

    names = {row.get("id"): row.get("full_name") or "" for row in _students()}

    by_group: dict[str, dict] = {}

    for row in rows:
        gid = str(row.get("group_id") or "")

        info = by_group.setdefault(gid, {"last": None, "unread": 0})

        if info["last"] is None:
            info["last"] = row

    items = []

    for group in _my_groups(student):
        gid = str(group.get("id"))
        info = by_group.get(gid) or {"last": None, "unread": 0}
        last = info["last"] or {}

        read_at = _last_read(gid, me)

        unread = 0

        for row in rows:
            if str(row.get("group_id")) != gid:
                continue

            if str(row.get("sender_id")) == me:
                continue

            created = str(row.get("created_at") or "")

            if not read_at or created > read_at:
                unread += 1

        kind = str(group.get("kind") or "class")
        class_name = str(group.get("class_name") or "")

        items.append(
            {
                "id": gid,
                "name": group.get("name") or "Группа",
                "kind": kind,
                "class_name": class_name,
                "is_group": True,
                "members": (
                    _class_members(class_name) if kind == "class"
                    else len(_students())
                ),
                "last_text": (last.get("text") or "").strip(),
                "last_time": _iso(last.get("created_at")),
                "last_from": (
                    "Вы" if str(last.get("sender_id")) == me
                    else names.get(str(last.get("sender_id")), "")
                ),
                "unread": unread,
            }
        )

    # Общий чат — первым, потом чат класса.
    items.sort(key=lambda i: (i["kind"] != "general", i["name"]))

    return {"items": items, "unread": sum(i["unread"] for i in items)}


@router.get("/chat/group/{group_id}")
def group_messages(
    group_id: str,
    student: dict = Depends(_current),
) -> dict:
    """Сообщения группы."""
    me = student["id"]

    group = _allowed_group(group_id, student)

    touch(me)

    lookup = {row.get("id"): row for row in _students()}

    rows = _rows(
        "chat_group_messages",
        {"select": "*", "order": "created_at.asc", "limit": "500"},
    )

    items = []

    for row in rows:
        if str(row.get("group_id")) != str(group.get("id")):
            continue

        sender = str(row.get("sender_id") or "")
        author = lookup.get(sender) or {}

        items.append(
            {
                "id": row.get("id"),
                "from_me": sender == me,
                "sender_id": sender,
                "name": author.get("full_name") or "Ученик",
                "avatar_url": author.get("avatar_url") or "",
                "avatar_color": author.get("avatar_color") or "blue",
                "is_owner": _is_owner(sender),
                "text": row.get("text") or "",
                "time": _iso(row.get("created_at")),
            }
        )

    kind = str(group.get("kind") or "class")
    class_name = str(group.get("class_name") or "")

    return {
        "group": {
            "id": group.get("id"),
            "name": group.get("name") or "Группа",
            "kind": kind,
            "class_name": class_name,
            "members": (
                _class_members(class_name) if kind == "class"
                else len(_students())
            ),
        },
        "items": items,
    }


@router.post("/chat/group/send")
def group_send(
    body: GroupMessageIn,
    student: dict = Depends(_current),
) -> dict:
    """Отправляет сообщение в группу."""
    me = student["id"]
    text = body.text.strip()

    if not text:
        raise HTTPException(status_code=422, detail="Пустое сообщение")

    group = _allowed_group(body.group, student)

    message = {
        "id": str(uuid.uuid4()),
        "group_id": str(group.get("id")),
        "sender_id": me,
        "text": text,
        "created_at": _now(),
    }

    _insert("chat_group_messages", message)

    _set_last_read(str(group.get("id")), me)
    touch(me)

    return {"ok": True, "id": message["id"]}


@router.post("/chat/group/read")
def group_read(
    body: GroupReadIn,
    student: dict = Depends(_current),
) -> dict:
    """Отмечает группу прочитанной."""
    group = _allowed_group(body.group, student)

    _set_last_read(str(group.get("id")), student["id"])

    return {"ok": True}


@router.get("/chat/unread")
def unread(student: dict = Depends(_current)) -> dict:
    """Сколько непрочитанных — для значка в меню."""
    me = student["id"]

    rows = _rows(
        "chat_messages",
        {"select": "*", "receiver_id": f"eq.{me}", "limit": "1000"},
    )

    personal = sum(1 for row in rows if not row.get("read_at"))

    group_rows = _rows(
        "chat_group_messages",
        {"select": "*", "limit": "1000"},
    )

    groups = 0

    for group in _my_groups(student):
        gid = str(group.get("id"))
        read_at = _last_read(gid, me)

        for row in group_rows:
            if str(row.get("group_id")) != gid:
                continue

            if str(row.get("sender_id")) == me:
                continue

            if not read_at or str(row.get("created_at") or "") > read_at:
                groups += 1

    return {"count": personal + groups}
