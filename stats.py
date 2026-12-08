"""Публичная статистика проекта — цифры для главной страницы.

Считает строки в Supabase через PostgREST (заголовок Content-Range).
Кэш 60 секунд, чтобы не дёргать базу на каждый заход.
"""

from __future__ import annotations

import os
import time

import httpx
from fastapi import APIRouter

router = APIRouter(tags=["stats"])

_CACHE: dict[str, object] = {"value": None, "expires": 0.0}
_TTL = 60


def _settings():
    import config

    return config.settings()


def _count(client: httpx.Client, url: str, key: str, table: str,
           query: str = "") -> int:
    """Сколько строк в таблице — через Prefer: count=exact."""
    try:
        response = client.get(
            f"{url}/rest/v1/{table}",
            params={"select": "id", **({"or": query} if query else {})},
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
                "Prefer": "count=exact",
                "Range": "0-0",
            },
        )

        header = response.headers.get("content-range") or ""
        total = header.rsplit("/", 1)[-1]

        return int(total) if total.isdigit() else 0
    except Exception:  # noqa: BLE001
        return 0


def _tables(url: str, key: str) -> dict:
    with httpx.Client(timeout=15) as client:
        return {
            "students": _count(client, url, key, "students"),
            "marks": _count(client, url, key, "marks"),
            "homework": _count(client, url, key, "homework"),
            "messages": _count(client, url, key, "chat_messages"),
        }


@router.get("/stats")
def stats() -> dict:
    """Цифры проекта: ученики, оценки, задания, сообщения."""
    now = time.time()

    if _CACHE["value"] and float(_CACHE["expires"] or 0) > now:
        return dict(_CACHE["value"])  # type: ignore[arg-type]

    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY") or ""

    if not url or not key:
        try:
            settings = _settings()
            url = (getattr(settings, "supabase_url", "") or "").rstrip("/")
            key = getattr(settings, "supabase_service_key", "") or ""
        except Exception:  # noqa: BLE001
            url, key = "", ""

    data = {"students": 0, "marks": 0, "homework": 0, "messages": 0}

    if url and key:
        data = _tables(url, key)

    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    _CACHE["value"] = data
    _CACHE["expires"] = now + _TTL

    return data
