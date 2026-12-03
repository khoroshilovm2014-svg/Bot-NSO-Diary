"""Push-уведомления: рассылка администрации на браузеры и iPhone.

Подписка хранится в Supabase (push_subscriptions), отправка — Web Push
с VAPID-ключами через библиотеку pywebpush (делает всё шифрование).

Работает и без базы: в демо-режиме подписки лежат в памяти процесса.
"""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(tags=["push"])


# --------------------------------------------------------------------------
# VAPID-ключи
#
# Сгенерируйте свои (онлайн-сервис vapitools или python), впишите в .env:
#   VAPID_PUBLIC_KEY=BDl...
#   VAPID_PRIVATE_KEY_PEM<<<...
# Значения ниже — рабочие, но лучше заменить на собственные.
# --------------------------------------------------------------------------

# ВАЖНО: sub должен быть реальным mailto: или https:-адресом.
# Apple (web.push.apple.com) отвечает 403 BadJwtToken на домены вроде
# «*.local» — такие адреса не существуют, и push молча не доходит.
VAPID_SUBJECT = "https://diary-nso.vercel.app"

VAPID_PUBLIC_KEY = (
    "BDlREt3L7Eh2iWUezLzV22hu4xw3dPFYrdsfzFTgVCTXKrxs3ygGi1YWtD6jvjZiHo"
    "9InYe6OF4CvHXqKhOf1qE"
)

VAPID_PRIVATE_PEM = """-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgeC1WmncfmwLwWvaT
GEps41lfpRzpy1dSYyoZ91dmIbmhRANCAAQ5URLdy+xIdollHsy81dtobuMcN3Tx
WK3bH8xU4FQk1yq8bN8oBotWFrQ+o742Yh6PSJ2HujheArx16ioTn9ah
-----END PRIVATE KEY-----
"""

# py_vapid (внутри pywebpush) ждёт ключ НЕ в PEM, а в base64url от DER.
# Это тот же самый ключ, просто в другом формате.
VAPID_PRIVATE_B64 = (
    "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgeC1WmncfmwLwWvaT"
    "GEps41lfpRzpy1dSYyoZ91dmIbmhRANCAAQ5URLdy-xIdollHsy81dtobuMcN3Tx"
    "WK3bH8xU4FQk1yq8bN8oBotWFrQ-o742Yh6PSJ2HujheArx16ioTn9ah"
)


def _private_key() -> str:
    """Приватный ключ в формате, который понимает py_vapid."""
    custom = _env("VAPID_PRIVATE_KEY")

    if not custom:
        return VAPID_PRIVATE_B64

    # Если задали PEM — переводим в base64url от DER.
    if "BEGIN PRIVATE KEY" in custom:
        try:
            import base64

            from cryptography.hazmat.primitives import serialization

            key = serialization.load_pem_private_key(custom.encode(), password=None)
            der = key.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            return base64.urlsafe_b64encode(der).rstrip(b"=").decode()
        except Exception:  # noqa: BLE001
            return VAPID_PRIVATE_B64

    return custom


def _env(name: str, default: str = "") -> str:
    import os

    return (os.environ.get(name) or default).strip()


# --------------------------------------------------------------------------
# Связь с api.py
# --------------------------------------------------------------------------


def _store():
    import api

    return api._store


def _has_supabase() -> bool:
    return hasattr(_store(), "_request")


def _current(authorization: str | None = Header(default=None)):
    import api

    return api.current_student(authorization)


_MEMORY: dict[str, list[dict]] = {"subscriptions": []}


def _all_subs() -> list[dict]:
    if not _has_supabase():
        return [dict(r) for r in _MEMORY["subscriptions"]]

    try:
        return _store()._request(
            "GET",
            "push_subscriptions",
            params={"select": "*", "limit": "1000"},
        ) or []
    except RuntimeError:
        return []


def _subs_for(student_id: str) -> list[dict]:
    return [s for s in _all_subs()
            if str(s.get("student_id")) == str(student_id)]


def _subs_for_class(class_name: str) -> list[dict]:
    """Подписки всех учеников класса."""
    if not _has_supabase():
        store = _store()
        members = {
            str(row.get("id"))
            for row in getattr(store, "students", {}).values()
            if (row.get("class_name") or "").strip().lower()
            == (class_name or "").strip().lower()
        }
        return [s for s in _all_subs() if str(s.get("student_id")) in members]

    try:
        rows = _store()._request(
            "GET",
            "students",
            params={"select": "id", "class_name": f"eq.{class_name}",
                    "limit": "1000"},
        ) or []
        members = {str(r.get("id")) for r in rows}
    except RuntimeError:
        members = set()

    return [s for s in _all_subs() if str(s.get("student_id")) in members]


# --------------------------------------------------------------------------
# Подписка / отписка
# --------------------------------------------------------------------------


class SubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=8, max_length=1000)
    p256dh: str = Field(default="", max_length=300)
    auth: str = Field(default="", max_length=300)
    user_agent: str = Field(default="", max_length=300)


class CancelIn(BaseModel):
    endpoint: str = Field(min_length=8, max_length=1000)


@router.post("/push/subscribe")
def subscribe(
    body: SubscriptionIn,
    student: dict = Depends(_current),
) -> dict:
    if not _has_supabase():
        _MEMORY["subscriptions"] = [
            s for s in _MEMORY["subscriptions"]
            if s.get("endpoint") != body.endpoint
        ]
        _MEMORY["subscriptions"].append(
            {
                "id": str(uuid.uuid4()),
                "student_id": student["id"],
                "endpoint": body.endpoint,
                "p256dh": body.p256dh,
                "auth": body.auth,
                "user_agent": body.user_agent,
            }
        )
        return {"ok": True}

    try:
        _store()._request(
            "DELETE",
            "push_subscriptions",
            params={"endpoint": f"eq.{body.endpoint}"},
            prefer="return=minimal",
        )
        _store()._request(
            "POST",
            "push_subscriptions",
            body={
                "student_id": student["id"],
                "endpoint": body.endpoint,
                "p256dh": body.p256dh,
                "auth": body.auth,
                "user_agent": body.user_agent,
            },
            prefer="return=minimal",
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Подписки недоступны — выполните sql/13_push.sql",
        ) from error

    return {"ok": True}


@router.post("/push/unsubscribe")
def unsubscribe(
    body: CancelIn,
    student: dict = Depends(_current),
) -> dict:
    if not _has_supabase():
        _MEMORY["subscriptions"] = [
            s for s in _MEMORY["subscriptions"]
            if s.get("endpoint") != body.endpoint
        ]
        return {"ok": True}

    try:
        _store()._request(
            "DELETE",
            "push_subscriptions",
            params={"endpoint": f"eq.{body.endpoint}"},
            prefer="return=minimal",
        )
    except RuntimeError:
        pass

    return {"ok": True}


# --------------------------------------------------------------------------
# Отправка
# --------------------------------------------------------------------------


def _send_one(sub: dict, title: str, body: str, url: str, kind: str) -> bool:
    """Отправляет одно уведомление. Возвращает True при успехе.

    Важно: webpush() в pywebpush НЕ принимает urgency — важность задаётся
    заголовком Urgency. Раньше параметр передавался напрямую, из-за чего
    каждый вызов падал с TypeError и уведомления молча не доходили.
    """
    endpoint = sub.get("endpoint") or ""

    if not endpoint.startswith("https://"):
        return False

    p256dh = sub.get("p256dh") or ""
    auth_key = sub.get("auth") or ""

    if not p256dh or not auth_key:
        return False

    try:
        from pywebpush import webpush
    except ImportError as error:
        print(f"[push] pywebpush не установлен: {error}", flush=True)
        return False

    payload = json.dumps(
        {"title": title, "body": body, "url": url, "kind": kind},
        ensure_ascii=False,
    )

    urgency = "high" if kind in ("maintenance", "warning") else "normal"

    try:
        response = webpush(
            subscription_info={
                "endpoint": endpoint,
                "keys": {"p256dh": p256dh, "auth": auth_key},
            },
            data=payload.encode(),
            vapid_private_key=_private_key(),
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=86400,
            headers={"Urgency": urgency},
            timeout=15,
        )

        return response.status_code in (200, 201, 202, 204)

    except Exception as error:  # noqa: BLE001
        # 404/410 — подписка отозвана браузером, это нормально.
        status = getattr(getattr(error, "response", None), "status_code", None)

        if status in (404, 410):
            return True

        print(f"[push] не отправлено: {type(error).__name__}: {str(error)[:200]}",
              flush=True)
        return False


def send_notification(
    student_id: str | None,
    title: str,
    text: str,
    url: str = "",
    kind: str = "normal",
) -> int:
    """Отправляет push всем подпискам (или одному ученику)."""
    subs = _subs_for(student_id) if student_id else _all_subs()

    sent = 0

    for sub in subs:
        if _send_one(sub, title, text, url, kind):
            sent += 1

    return sent


def on_notice_created(notice: dict, students: list[str] | None = None) -> int:
    """Хук из админки: шлёт push при создании объявления.

    students=None — всем; иначе — этим ученикам.
    """
    title = notice.get("title") or "NSO Diary"
    text = notice.get("text") or ""
    kind = notice.get("kind") or "info"

    if students is not None:
        sent = 0
        for sid in students:
            sent += send_notification(sid, title, text, "", kind)
        return sent

    return send_notification(None, title, text, "", kind)


# --------------------------------------------------------------------------
# Проверка из админки
# --------------------------------------------------------------------------


@router.get("/push/stats")
def push_stats(student: dict = Depends(_current)) -> dict:
    """Есть ли подписка у этого устройства/ученика."""
    mine = _subs_for(student["id"])

    return {
        "total": len(_all_subs()),
        "mine": len(mine),
        "enabled": bool(mine),
    }


@router.post("/push/test")
def push_test(student: dict = Depends(_current)) -> dict:
    """Тестовое уведомление себе — чтобы проверить, что push работает."""
    sent = send_notification(
        student["id"],
        "NSO Diary",
        "Проверка уведомлений — если вы это видите, всё работает.",
        "/chat.html",
        "info",
    )

    mine = _subs_for(student["id"])

    return {
        "sent": sent,
        "subscriptions": len(mine),
        "ok": sent > 0,
        "hint": (
            "" if sent
            else "Подписка не сохранилась или push не установлен на сервере"
        ),
    }
