"""Серверы проекта и реквизиты для поддержки.

Публично:
    GET /servers   — список серверов со статусами
    GET /donate    — список реквизитов для поддержки

Админ:
    POST   /admin/servers              — добавить сервер
    PATCH  /admin/servers/{id}         — статус, пинг, заметка, адрес
    POST   /admin/servers/{id}/ping    — измерить реальный отклик
    DELETE /admin/servers/{id}         — удалить сервер
    POST   /admin/servers/reset        — вернуть список по умолчанию

    POST   /admin/donate               — добавить реквизиты
    PATCH  /admin/donate/{id}          — изменить реквизиты
    DELETE /admin/donate/{id}          — удалить реквизиты

Хранение — таблица site_state (ключ/значение). Если миграции нет,
всё работает в памяти процесса.
"""

from __future__ import annotations

import json
import time
import uuid

import httpx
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
        "url": "https://nso-diary-api-t3yd.onrender.com/api/health",
    },
    {
        "id": "db",
        "name": "База данных",
        "region": "Supabase · Франкфурт",
        "status": "ok",
        "ping": 45,
        "note": "Хранит аккаунты, оценки и сообщения",
        "url": "",
    },
    {
        "id": "mail",
        "name": "Почтовый шлюз",
        "region": "GitHub Actions · mail.ru",
        "status": "ok",
        "ping": 900,
        "note": "Отправляет коды входа на почту",
        "url": "",
    },
]

DEFAULT_DONATES: list[dict] = []

BANKS = {"tbank", "sber", "alfa", "vtb"}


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
            body={
                "key": key,
                "value": value,
                "updated_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                ),
            },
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

        if isinstance(data, list):
            # Дополняем недостающие поля из умолчаний (например, адрес для пинга)
            by_id = {item["id"]: item for item in DEFAULT_SERVERS}

            for item in data:
                base = by_id.get(item.get("id") or "")

                if not base:
                    continue

                for key, value in base.items():
                    if key not in item or item[key] in ("", None):
                        item[key] = value

            return data
    except Exception:  # noqa: BLE001
        pass

    return [dict(item) for item in DEFAULT_SERVERS]


def _donates() -> list[dict]:
    raw = _read("donate")

    if not raw:
        return [dict(item) for item in DEFAULT_DONATES]

    try:
        data = json.loads(raw)

        if isinstance(data, list):
            return data

        # Старый формат: один объект — превращаем в список
        if isinstance(data, dict) and data.get("card"):
            return [
                {
                    "id": "d1",
                    "enabled": bool(data.get("enabled")),
                    "bank": data.get("bank") or "tbank",
                    "card": data.get("card") or "",
                    "holder": data.get("holder") or "",
                    "link": data.get("link") or "",
                    "note": data.get("note") or "",
                }
            ]
    except Exception:  # noqa: BLE001
        pass

    return [dict(item) for item in DEFAULT_DONATES]


def _normalize_bank(value: str) -> str:
    text = (value or "").strip().lower()
    return text if text in BANKS else "tbank"


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class ServerIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    region: str = Field(default="", max_length=60)
    status: str = Field(default="ok", max_length=10)
    ping: int = Field(default=0, ge=0, le=600000)
    note: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=300)


class ServerPatch(BaseModel):
    status: str = Field(default="", max_length=10)
    ping: int = Field(default=-1, ge=-1, le=600000)
    note: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=300)
    name: str = Field(default="", max_length=60)
    region: str = Field(default="", max_length=60)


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
    items = [
        item for item in _donates()
        if item.get("enabled") and item.get("card")
    ]

    for item in items:
        item.pop("link", None) if not item.get("link") else None

    return {"enabled": bool(items), "items": items}


# --------------------------------------------------------------------------
# Админ: серверы
# --------------------------------------------------------------------------


@router.post("/admin/servers")
def add_server(
    body: ServerIn,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = _servers()

    items.append(
        {
            "id": "s" + uuid.uuid4().hex[:6],
            "name": body.name.strip(),
            "region": body.region.strip(),
            "status": body.status if body.status in {"ok", "slow", "down"} else "ok",
            "ping": body.ping,
            "note": body.note.strip(),
            "url": body.url.strip(),
        }
    )

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.patch("/admin/servers/{server_id}")
def patch_server(
    server_id: str,
    body: ServerPatch,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = _servers()
    found = False

    for item in items:
        if item.get("id") != server_id:
            continue

        if body.status:
            if body.status not in {"ok", "slow", "down"}:
                raise HTTPException(
                    status_code=422,
                    detail="Статус: ok, slow или down",
                )
            item["status"] = body.status

        if body.ping >= 0:
            item["ping"] = body.ping

        if body.note:
            item["note"] = body.note

        if body.url:
            item["url"] = body.url

        if body.name:
            item["name"] = body.name

        if body.region:
            item["region"] = body.region

        found = True
        break

    if not found:
        raise HTTPException(status_code=404, detail="Сервер не найден")

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


@router.post("/admin/servers/{server_id}/ping")
def measure_ping(
    server_id: str,
    _: dict = Depends(_admin_guard()),
) -> dict:
    """Замеряет реальный отклик сервера по его адресу."""
    items = _servers()
    target = None

    for item in items:
        if item.get("id") == server_id:
            target = item
            break

    if target is None:
        raise HTTPException(status_code=404, detail="Сервер не найден")

    url = (target.get("url") or "").strip()

    if not url.startswith("http"):
        raise HTTPException(
            status_code=422,
            detail="У сервера нет адреса — добавьте URL для замера",
        )

    started = time.perf_counter()
    status = "down"
    ping = 0

    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            response = client.get(
                url,
                headers={"User-Agent": "NSO-Diary-Ping/1.0"},
            )

        ping = int((time.perf_counter() - started) * 1000)

        if response.status_code < 400:
            status = "ok" if ping < 800 else "slow"
        else:
            status = "down"
    except httpx.TimeoutException:
        ping = 12000
        status = "down"
    except Exception:  # noqa: BLE001
        status = "down"
        ping = 0

    target["ping"] = ping
    target["status"] = status

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {
        "ok": True,
        "server": target,
        "servers": items,
        "ping": ping,
        "status": status,
    }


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
    items = [dict(item) for item in DEFAULT_SERVERS]

    _write("servers", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "servers": items}


# --------------------------------------------------------------------------
# Админ: реквизиты
# --------------------------------------------------------------------------


@router.post("/admin/donate")
def add_donate(
    body: DonateIn,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = _donates()

    items.append(
        {
            "id": "d" + uuid.uuid4().hex[:6],
            "enabled": body.enabled,
            "bank": _normalize_bank(body.bank),
            "card": body.card.strip(),
            "holder": body.holder.strip(),
            "link": body.link.strip(),
            "note": body.note.strip(),
        }
    )

    _write("donate", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "donates": items}


@router.patch("/admin/donate/{donate_id}")
def patch_donate(
    donate_id: str,
    body: DonateIn,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = _donates()
    found = False

    for item in items:
        if item.get("id") != donate_id:
            continue

        item.update(
            {
                "enabled": body.enabled,
                "bank": _normalize_bank(body.bank),
                "card": body.card.strip(),
                "holder": body.holder.strip(),
                "link": body.link.strip(),
                "note": body.note.strip(),
            }
        )
        found = True
        break

    if not found:
        raise HTTPException(status_code=404, detail="Реквизиты не найдены")

    _write("donate", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "donates": items}


@router.delete("/admin/donate/{donate_id}")
def delete_donate(
    donate_id: str,
    _: dict = Depends(_admin_guard()),
) -> dict:
    items = [item for item in _donates() if item.get("id") != donate_id]

    _write("donate", json.dumps(items, ensure_ascii=False))

    return {"ok": True, "donates": items}


@router.get("/admin/donate")
def admin_donates(_: dict = Depends(_admin_guard())) -> dict:
    """Все реквизиты — включая выключенные."""
    return {"donates": _donates()}
