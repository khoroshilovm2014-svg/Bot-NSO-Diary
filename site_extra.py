"""Серверы проекта и реквизиты для поддержки.

Публично:
    GET /servers   — список серверов со статусами
    GET /donate    — реквизиты для поддержки

Админ:
    PATCH /admin/servers/{server_id}  — сменить статус
    POST  /admin/donate               — сохранить реквизиты

Хранение — таблица site_state (ключ/значение). Если миграции нет,
всё работает в памяти процесса.
"""

from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(tags=["site"])

_MEMORY: dict[str, str] = {}

DEFAULT_SERVERS = [
    {
        "id": "api",
        "name": "Основной сервер",
        "region": "Render · Европа",
        "status": "ok",
        "ping": 120,
        "note": "Отвечает за вход, оценки, чаты и ИИ",
    },
    {
        "id": "db",
        "name": "База данных",
        "region": "Supabase · Франкфурт",
        "status": "ok",
        "ping": 45,
        "note": "Хранит аккаунты, оценки и сообщения",
    },
    {
        "id": "mail",
        "name": "Почтовый шлюз",
        "region": "GitHub Actions · mail.ru",
        "status": "ok",
        "ping": 900,
        "note": "Отправляет коды входа на почту",
    },
]

DEFAULT_DONATE = {
    "enabled": False,
    "bank": "tbank",
    "card": "",
    "holder": "",
    "link": "",
    "note": "Поддержка добровольная. Дневник работает бесплатно для всех.",
}


# --------------------------------------------------------------------------
# Связь с приложением
# --------------------------------------------------------------------------


def _api():
    import api

    return api


def _store():
    return _api().get_store()


def _admin_guard():
    from support import admin_guard

    return admin_guard


# --------------------------------------------------------------------------
# Хранилище
# --------------------------------------------------------------------------


def _read(key: str) -> str:
    store = _store()

    try:
        rows = store._request(
            "GET",
            "site_state",
            params={"key": f"eq.{key}", "select": "value"},
        )

        if rows:
            return rows[0].get("value") or ""
    except Exception:  # noqa: BLE001 — таблицы может ещё не быть
        pass

    return _MEMORY.get(key, "")


def _write(key: str, value: str) -> None:
    _MEMORY[key] = value

    store = _store()

    try:
        store._request(
            "POST",
            "site_state",
            body={"key": key, "value": value, "updated_at":
                  time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            prefer="resolution=merge-duplicates",
        )
    except Exception:  # noqa: BLE001
        pass


def _servers() -> list[dict]:
    raw = _read("servers")

    if not raw:
        return [dict(item) for item in DEFAULT_SERVERS]

    try:
        data = json.loads(raw)

        if isinstance(data, list) and data:
            return data
    except Exception:  # noqa: BLE001
        pass

    return [dict(item) for item in DEFAULT_SERVERS]


def _donate() -> dict:
    raw = _read("donate")

    if not raw:
        return dict(DEFAULT_DONATE)

    try:
        data = json.loads(raw)

        if isinstance(data, dict):
            return {**DEFAULT_DONATE, **data}
    except Exception:  # noqa: BLE001
        pass

    return dict(DEFAULT_DONATE)


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class ServerPatch(BaseModel):
    status: str = Field(default="ok", max_length=10)
    ping: int = Field(default=0, ge=0, le=600000)
    note: str = Field(default="", max_length=200)


class ServerIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    region: str = Field(default="", max_length=60)
    status: str = Field(default="ok", max_length=10)
    ping: int = Field(default=0, ge=0, le=600000)
    note: str = Field(default="", max_length=200)


class DonateIn(BaseModel):
    enabled: bool = False
    bank: str = Field(default="tbank", max_length=20)
    card: str = Field(default="", max_length=40)
    holder: str = Field(default="", max_length=120)
    link: str = Field(default="", max_length=300)
    note: str = Field(default="", max_length=300)


# --------------------------------------------------------------------------
# Публичные эндпоинты
# --------------------------------------------------------------------------


@router.get("/servers")
def servers() -> dict:
    items = _servers()

    online = sum(1 for item in items if item.get("status") == "ok")

    return {
        "servers": items,
        "online": online,
        "total": len(items),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@router.get("/donate")
def donate() -> dict:
    data = _donate()

    # Пока не включено или нет карты — не показываем реквизиты
    if not data.get("enabled") or not data.get("card"):
        return {"enabled": False}

    return data


# --------------------------------------------------------------------------
# Админ
# --------------------------------------------------------------------------


@router.patch("/admin/servers/{server_id}")
def patch_server(
    server_id: str,
    body: ServerPatch,
    _: dict = Depends(_admin_guard()),
) -> dict:
    if body.status not in {"ok", "slow", "down"}:
        raise HTTPException(status_code=422, detail="Статус: ok, slow или down")

    items = _servers()
    found = False

    for item in items:
        if item.get("id") == server_id:
            item["status"] = body.status
            item["ping"] = body.ping
            item["note"] = body.note or item.get("note", "")
            found = True
            break

    if not found:
        raise HTTPException(status_code=404, detail="Сервер не найден")

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.post("/admin/servers")
def add_server(
    body: ServerIn,
    _: dict = Depends(_admin_guard()),
) -> dict:
    """Добавляет сервер в список."""
    items = _servers()

    server_id = "s" + str(len(items) + 1)
    used = {item.get("id") for item in items}

    counter = 1
    while server_id in used:
        counter += 1
        server_id = "s" + str(len(items) + 1) + "_" + str(counter)

    items.append(
        {
            "id": server_id,
            "name": body.name.strip(),
            "region": body.region.strip(),
            "status": body.status if body.status in {"ok", "slow", "down"} else "ok",
            "ping": body.ping,
            "note": body.note.strip(),
        }
    )

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.delete("/admin/servers/{server_id}")
def delete_server(
    server_id: str,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = [item for item in _servers() if item.get("id") != server_id]

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.post("/admin/servers/reset")
def reset_servers(_: dict = Depends(_admin_guard())) -> dict:
    """Возвращает список серверов по умолчанию."""
    items = [dict(item) for item in DEFAULT_SERVERS]

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.post("/admin/donate")
def save_donate(
    body: DonateIn,
    _: dict = Depends(_admin_guard()),
) -> dict:
    data = body.model_dump()

    _write("donate", json.dumps(data, ensure_ascii=False))

    return {"ok": True, "donate": data}
