"""Журнал действий: кто зашёл, что открыл, кто нагружает сервер.

Пишет в таблицу activity_log (см. sql/17_activity_log.sql).
Работает и без Supabase — тогда держит последние записи в памяти.
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request

router = APIRouter(tags=["log"])

# Сколько записей держим в памяти, когда базы нет.
MEMORY_LIMIT = 500

_MEMORY: deque[dict] = deque(maxlen=MEMORY_LIMIT)

# Создана ли таблица в базе (для подсказки в админке).
_STATE: dict[str, bool] = {"table_ok": True}

# Действия, которые стоит записывать отдельно (понятное имя для админа).
ACTIONS = {
    "auth/login": "Вход по логину",
    "auth/register": "Регистрация",
    "auth/device": "Вход по устройству",
    "auth/direct": "Вход из бота",
    "auth/confirm": "Подтверждение входа",
    "auth/token": "Обмен кода на сессию",
    "profile/password": "Смена пароля",
    "profile/link": "Ссылка на вход",
    "profile": "Изменение профиля",
    "ingest/bookmarklet": "Синхронизация дневника",
    "ingest/key": "Выдача ключа",
    "chat/send": "Отправка сообщения",
    "chat/group/send": "Сообщение в группу",
    "admin/login": "Вход админа",
    "admin/user": "Действие с учеником",
    "push/subscribe": "Включил уведомления",
    "support/ticket": "Обращение в поддержку",
    "notice": "Прочитал объявление",
    "marks": "Открыл оценки",
    "week": "Открыл дневник",
    "homework": "Открыл домашние задания",
    "files": "Открыл файлы",
    "schedule": "Открыл расписание",
}


def _api():
    import api

    return api


def _store():
    return _api().get_store()


def _has_supabase() -> bool:
    try:
        return hasattr(_store(), "_request")
    except Exception:  # noqa: BLE001
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _action_for(path: str) -> str:
    """Превращает /api/chat/group/send в понятное действие."""
    clean = (path or "").split("?")[0]

    if clean.startswith("/api/"):
        clean = clean[5:]

    # Точное совпадение — самое частое.
    if clean in ACTIONS:
        return clean

    # Убираем конкретные id, чтобы группировать: admin/user/<uuid> → admin/user
    parts = [p for p in clean.split("/") if p]

    trimmed: list[str] = []
    for index, part in enumerate(parts):
        # UUID и длинные хеши заменяем на «*»
        if len(part) >= 20 or part.count("-") == 4:
            trimmed.append("*")
        else:
            trimmed.append(part)

    return "/".join(trimmed)


def _label(action: str) -> str:
    return ACTIONS.get(action, action)


def write(
    *,
    student: dict | None = None,
    action: str = "",
    method: str = "",
    path: str = "",
    status: int = 0,
    duration_ms: int = 0,
    request: Request | None = None,
    detail: str = "",
    student_name: str = "",
    class_name: str = "",
) -> None:
    """Пишет одну запись в журнал. Никогда не ломает основной запрос."""
    try:
        ip = ""
        agent = ""

        if request is not None:
            forwarded = request.headers.get("x-forwarded-for") or ""
            ip = (forwarded.split(",")[0] if forwarded else "") or (
                request.client.host if request.client else ""
            )
            agent = (request.headers.get("user-agent") or "")[:300]

        row = {
            "id": str(uuid.uuid4()),
            "created_at": _now(),
            "student_id": (student or {}).get("id"),
            "student_name": (
                (student or {}).get("full_name") or student_name or ""
            )[:120],
            "class_name": (
                (student or {}).get("class_name") or class_name or ""
            )[:60],
            "action": (action or "other")[:80],
            "method": (method or "")[:10],
            "path": (path or "")[:300],
            "status": int(status or 0),
            "duration_ms": int(duration_ms or 0),
            "ip": (ip or "")[:60],
            "user_agent": agent,
            "detail": (detail or "")[:500],
        }

        # Дублируем в память ВСЕГДА: если таблицы нет или база легла,
        # админ всё равно увидит свежие записи.
        _MEMORY.append(row)

        if not _has_supabase():
            return

        # Колонка id — bigserial: номер выдаёт сама база. Если отправить
        # сюда uuid, Postgres ответит ошибкой и НИ ОДНА запись не сохранится.
        payload = dict(row)
        payload.pop("id", None)

        try:
            _store()._request(
                "POST", "activity_log", body=payload, prefer="return=minimal"
            )
            _STATE["table_ok"] = True
        except Exception as error:  # noqa: BLE001
            # Таблицы ещё нет или сеть отвалилась — не роняем запрос.
            _STATE["table_ok"] = False
            print(f"[log] не записано: {type(error).__name__}: {str(error)[:160]}",
                  flush=True)

    except Exception:  # noqa: BLE001
        # Журнал не должен мешать работе приложения.
        pass


def _memory_rows(limit: int, offset: int = 0, action: str = "",
                 student_id: str = "") -> list[dict]:
    """Записи из памяти процесса — запасной вариант без базы."""
    rows = list(reversed(_MEMORY))

    if action:
        rows = [r for r in rows if r.get("action") == action]

    if student_id:
        rows = [r for r in rows if str(r.get("student_id")) == student_id]

    return rows[offset: offset + limit]


def _rows(limit: int, offset: int = 0, action: str = "",
          student_id: str = "") -> list[dict]:
    if not _has_supabase():
        rows = list(reversed(_MEMORY))

        if action:
            rows = [r for r in rows if r.get("action") == action]

        if student_id:
            rows = [r for r in rows if str(r.get("student_id")) == student_id]

        return rows[offset: offset + limit]

    params: dict[str, str] = {
        "select": "*",
        "order": "created_at.desc",
        "limit": str(limit),
        "offset": str(offset),
    }

    if action:
        params["action"] = "eq." + action

    if student_id:
        params["student_id"] = "eq." + student_id

    try:
        rows = _store()._request("GET", "activity_log", params=params) or []
        _STATE["table_ok"] = True

        if rows:
            return rows

        # Пусто в базе — покажем то, что накопилось в памяти.
        return _memory_rows(limit, offset, action, student_id)

    except Exception:  # noqa: BLE001
        # Таблицы нет — работаем на памяти.
        _STATE["table_ok"] = False
        return _memory_rows(limit, offset, action, student_id)


def _admin_guard():
    return _api()._admin_guard_dep()


# --------------------------------------------------------------------------
# Эндпоинты админки
# --------------------------------------------------------------------------


@router.get("/admin/logs")
def admin_logs(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    action: str = Query(default=""),
    student_id: str = Query(default=""),
    _: dict = Depends(_admin_guard()),
) -> dict:
    """Журнал действий: последние записи, свежие сверху."""
    rows = _rows(limit, offset, action, student_id)

    items = []

    for row in rows:
        items.append(
            {
                "id": row.get("id"),
                "time": row.get("created_at"),
                "student_id": row.get("student_id"),
                "name": row.get("student_name") or "Гость",
                "class_name": row.get("class_name") or "",
                "action": row.get("action") or "",
                "action_label": _label(row.get("action") or ""),
                "method": row.get("method") or "",
                "path": row.get("path") or "",
                "status": row.get("status") or 0,
                "duration_ms": row.get("duration_ms") or 0,
                "ip": row.get("ip") or "",
                "user_agent": row.get("user_agent") or "",
                "detail": row.get("detail") or "",
            }
        )

    return {
        "items": items,
        "actions": ACTIONS,
        "table_ok": _STATE.get("table_ok", True),
        "memory": len(_MEMORY),
    }


@router.delete("/admin/logs")
def admin_clear_logs(
    _: dict = Depends(_admin_guard()),
) -> dict:
    """Полностью очищает журнал — и в базе, и в памяти."""
    _MEMORY.clear()

    if _has_supabase():
        try:
            # Удаляем все строки: фильтр по id >= 0 покрывает всю таблицу.
            _store()._request(
                "DELETE",
                "activity_log",
                params={"id": "gt.0"},
                prefer="return=minimal",
            )
        except Exception:  # noqa: BLE001
            pass

    return {"ok": True, "cleared": True}


@router.get("/admin/logs/summary")
def admin_logs_summary(
    hours: int = Query(default=24, ge=1, le=720),
    _: dict = Depends(_admin_guard()),
) -> dict:
    """Кто нагружает сервер: запросы по людям и действиям."""
    from datetime import timedelta

    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    rows = _rows(limit=2000)

    recent = []

    for row in rows:
        raw = str(row.get("created_at") or "")

        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue

        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)

        if moment >= since:
            recent.append(row)

    by_person: dict[str, dict] = {}
    by_action: dict[str, int] = {}
    slow: list[dict] = []

    for row in recent:
        key = str(row.get("student_id") or "guest")
        info = by_person.setdefault(
            key,
            {
                "student_id": row.get("student_id"),
                "name": row.get("student_name") or "Гость",
                "class_name": row.get("class_name") or "",
                "count": 0,
                "errors": 0,
                "duration": 0,
            },
        )

        info["count"] += 1
        info["duration"] += int(row.get("duration_ms") or 0)

        if int(row.get("status") or 0) >= 400:
            info["errors"] += 1

        action = str(row.get("action") or "")
        by_action[action] = by_action.get(action, 0) + 1

        if int(row.get("duration_ms") or 0) >= 2000:
            slow.append(row)

    people = sorted(by_person.values(), key=lambda i: i["count"], reverse=True)

    actions = [
        {
            "action": name,
            "label": _label(name),
            "count": count,
        }
        for name, count in sorted(
            by_action.items(), key=lambda kv: kv[1], reverse=True
        )
    ]

    slow.sort(key=lambda r: int(r.get("duration_ms") or 0), reverse=True)

    return {
        "hours": hours,
        "total": len(recent),
        "people": people[:50],
        "actions": actions[:30],
        "slow": [
            {
                "time": row.get("created_at"),
                "name": row.get("student_name") or "Гость",
                "path": row.get("path") or "",
                "duration_ms": row.get("duration_ms") or 0,
            }
            for row in slow[:20]
        ],
        "online": _online_now(recent),
    }


def _online_now(rows: list[dict]) -> int:
    """Сколько разных людей было за последние 3 минуты."""
    from datetime import timedelta

    since = datetime.now(timezone.utc) - timedelta(minutes=3)

    seen: set[str] = set()

    for row in rows:
        raw = str(row.get("created_at") or "")

        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue

        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)

        if moment >= since and row.get("student_id"):
            seen.add(str(row.get("student_id")))

    return len(seen)


def _clear() -> None:
    """Для тестов: очистить память."""
    _MEMORY.clear()


def timer() -> float:
    return time.perf_counter()
