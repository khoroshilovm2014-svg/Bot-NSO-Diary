"""HTTP API: вход, подтверждение в Telegram, выдача кода и сессии.

Сценарий:
1. POST /api/auth/login      — логин + пароль → запрос на вход + ссылка на бота
2. POST /api/auth/confirm    — вызов из мини-приложения → код для ввода на сайте
3. POST /api/auth/verify     — код → JWT-сессия
4. GET  /api/me, /api/marks  — данные с JWT
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from pydantic import BaseModel, Field

from channel import check_subscription, channel_link, forget
from config import Settings, diagnostics, get_settings
from db import build_store, iso, is_expired, now, parse_iso
from security import (
    codes_match,
    generate_code,
    hash_password,
    issue_token,
    validate_init_data,
    verify_password,
    verify_token,
)

router = APIRouter(prefix="/api", tags=["auth"])

_settings: Settings = get_settings()
_store = build_store(_settings)


# --------------------------------------------------------------------------
# Схемы
# --------------------------------------------------------------------------


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class RegisterIn(BaseModel):
    """Одноразовая регистрация: устройство + имя + класс."""

    device_id: str = Field(min_length=8, max_length=80)
    name: str = Field(min_length=2, max_length=120)
    class_name: str = Field(default="", max_length=40)
    # Почта обязательна и потом не меняется: по ней приходит код входа.
    email: str = Field(min_length=5, max_length=120)


class DeviceIn(BaseModel):
    """Повторный заход: устройство уже знает свой аккаунт."""

    device_id: str = Field(min_length=8, max_length=80)


class AdminPasswordIn(BaseModel):
    """Сброс пароля админом. Пусто — сгенерировать надёжный."""

    password: str = Field(default="", max_length=64)


class PasswordIn(BaseModel):
    """Новый пароль. Старый нужен, если пароль уже был задан."""

    password: str = Field(min_length=6, max_length=64)
    current: str = Field(default="", max_length=64)


class OneTimeIn(BaseModel):
    """Обмен одноразовой ссылки на сессию."""

    token: str = Field(min_length=10)


class ProfileIn(BaseModel):
    bio: str | None = Field(default=None, max_length=300)
    # Потолок схемы выше рабочего лимита: точный размер проверяется
    # в обработчике и отвечает 413 с понятным текстом, а не 422.
    avatar_url: str | None = Field(default=None, max_length=600000)
    avatar_color: str | None = Field(default=None, max_length=24)
    full_name: str | None = Field(default=None, min_length=1, max_length=120)


class RequestOut(BaseModel):
    request_id: str
    deeplink: str
    expires_in: int
    name: str | None = None


class ConfirmIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=64)
    init_data: str = ""


class ConfirmOut(BaseModel):
    code: str
    expires_in: int
    name: str | None = None


class StatusOut(BaseModel):
    status: str
    expires_in: int
    deeplink: str | None = None
    has_code: bool = False


class VerifyIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=64)
    code: str = Field(min_length=4, max_length=8)


class TokenOut(BaseModel):
    token: str
    student: dict


# --------------------------------------------------------------------------
# Вспомогательные функции
# --------------------------------------------------------------------------


def get_store():
    return _store


def get_config() -> Settings:
    return _settings


def ensure_demo_student() -> None:
    """В демо-режиме создаёт ученика demo/demo, чтобы можно было всё проверить."""
    if not _settings.demo_mode:
        return
    if _store.find_student_by_login("demo"):
        return
    _store.add_student(
        login="demo",
        password_hash=hash_password("demo"),
        full_name="Демо Ученик",
        class_name="9 «А»",
    )


def deeplink_for(request_id: str) -> str:
    return f"https://t.me/{_settings.bot_username}?start=auth_{request_id}"


def public_student(row: dict | None) -> dict:
    row = row or {}
    return {
        "id": row.get("id"),
        "name": row.get("full_name") or "",
        "class_name": row.get("class_name") or "",
        "login": row.get("login") or "",
        "avatar_url": row.get("avatar_url") or "",
        "avatar_color": row.get("avatar_color") or "blue",
    }


def seconds_left(value: str | None) -> int:
    moment = parse_iso(value)
    if not moment:
        return 0
    return max(0, int((moment - now()).total_seconds()))


def load_request(request_id: str) -> dict:
    request = get_store().get_auth_request(request_id)
    if not request:
        raise HTTPException(status_code=404, detail="Запрос на вход не найден")
    return request


def assert_alive(request: dict) -> None:
    if request.get("status") in {"confirmed", "expired"}:
        if request.get("status") == "confirmed":
            raise HTTPException(status_code=409, detail="Вход уже подтверждён")
        raise HTTPException(status_code=410, detail="Срок действия истёк")
    if is_expired(request.get("expires_at")):
        get_store().update_auth_request(request["id"], status="expired")
        raise HTTPException(status_code=410, detail="Срок действия истёк")


def student_flags(student_id: str) -> dict:
    """Флаги ученика: блокировка и ограничение синхронизации.

    Импорт ленивый: support.py сам обращается к функциям этого модуля,
    поэтому на этапе загрузки импортировать его нельзя.
    """
    try:
        import support

        return support.flags_of(student_id)
    except Exception:  # noqa: BLE001
        return {}


def _with_cookie(response, token: str, ttl: int):
    """Кладём сессию в httpOnly-cookie, чтобы JS её не видел."""
    try:
        import hardening

        if response is not None:
            hardening.set_session_cookie(response, token, ttl)
    except Exception:  # noqa: BLE001
        pass

    return token


def current_student(
    authorization: str | None = Header(default=None),
    request: Request = None,  # noqa: B008
) -> dict:
    """Сессия: сначала заголовок Authorization, затем httpOnly-cookie."""
    raw: str | None = None

    if authorization and authorization.lower().startswith("bearer "):
        raw = authorization.split(" ", 1)[1].strip()

    if not raw:
        try:
            import hardening

            raw = request.cookies.get(hardening.COOKIE_NAME) if request else None
        except Exception:  # noqa: BLE001
            raw = None

    if not raw:
        raise HTTPException(status_code=401, detail="Нужна авторизация")

    payload = verify_token(raw, _settings.jwt_secret)
    if not payload:
        raise HTTPException(status_code=401, detail="Сессия истекла")

    # Ключ закладки (scope=ingest) даёт доступ только к загрузке данных,
    # но не к чтению дневника. Иначе утёкшая закладка = утёкшие оценки.
    if payload.get("scope") == "ingest":
        raise HTTPException(status_code=401, detail="Это ключ синхронизации, а не сессия")

    student = get_store().get_student(payload.get("sub", ""))
    if not student:
        raise HTTPException(status_code=401, detail="Ученик не найден")

    flags = student_flags(student["id"])
    if flags.get("blocked"):
        raise HTTPException(
            status_code=403,
            detail="Аккаунт заблокирован. Напишите в поддержку.",
        )

    return student


# --------------------------------------------------------------------------
# Шаг 1: первичный вход
# --------------------------------------------------------------------------


@router.post("/auth/login", response_model=RequestOut)
def login(body: LoginIn, store=Depends(get_store)) -> RequestOut:
    student = store.find_student_by_login(body.login.strip())
    if not student or not verify_password(body.password, student.get("password_hash") or ""):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    # Блокировку проверяем сразу на входе: ученик должен узнать о ней
    # на странице входа, а не после перехода в дневник.
    flags = student_flags(student["id"])

    if flags.get("blocked"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "blocked",
                "message": "Аккаунт заблокирован. Напишите в поддержку в Telegram: @nso_diary_bot",
            },
        )

    if flags.get("sync_disabled"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "restricted",
                "message": "Доступ ограничен администратором. Напишите в поддержку в Telegram: @nso_diary_bot",
            },
        )

    request = store.create_auth_request(student["id"], "password", _settings.auth_ttl)
    return RequestOut(
        request_id=request["id"],
        deeplink=deeplink_for(request["id"]),
        expires_in=_settings.auth_ttl,
        name=student.get("full_name"),
    )


class DirectOut(BaseModel):
    token: str
    expires_in: int
    student: dict


@router.post("/auth/direct", response_model=DirectOut)
def auth_direct(
    body: LoginIn, response: Response = None, store=Depends(get_store)
) -> DirectOut:
    """Вход по логину и паролю — сразу сессия, без кода в Telegram.

    Раньше после пароля нужно было открыть бота и ввести 6-значный код.
    Для личного дневника это лишний шаг, поэтому здесь сессия выдаётся сразу.
    Срок жизни — 90 дней, чтобы не входить постоянно.
    """
    student = store.find_student_by_login(body.login.strip())

    if not student or not verify_password(
        body.password, student.get("password_hash") or ""
    ):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    flags = student_flags(student["id"])

    if flags.get("blocked") or flags.get("sync_disabled"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "blocked" if flags.get("blocked") else "restricted",
                "message": "Доступ ограничен. Напишите в поддержку в Telegram: @nso_diary_bot",
            },
        )

    ttl = 60 * 60 * 24 * 90
    token = issue_token(
        {"sub": student["id"], "scope": "session"},
        _settings.jwt_secret,
        ttl,
    )

    _with_cookie(response, token, ttl)
    return DirectOut(
        token=token,
        expires_in=ttl,
        student={
            "id": student["id"],
            "name": student.get("full_name"),
            "class_name": student.get("class_name"),
        },
    )


def _device_token(student: dict) -> DirectOut:
    """Долгая сессия для устройства — год, чтобы не входить заново."""
    ttl = 60 * 60 * 24 * 365
    token = issue_token(
        {"sub": student["id"], "scope": "session"},
        _settings.jwt_secret,
        ttl,
    )

    return DirectOut(
        token=token,
        expires_in=ttl,
        student={
            "id": student["id"],
            "name": student.get("full_name"),
            "class_name": student.get("class_name"),
        },
    )


@router.post("/auth/register", response_model=DirectOut)
def register(
    body: RegisterIn, response: Response = None, store=Depends(get_store)
) -> DirectOut:
    """Одноразовая регистрация: аккаунт создаётся один раз на устройство.

    Никаких Госуслуг и кодов — пользователь вводит имя и класс,
    аккаунт привязывается к устройству и больше не спрашивает.
    """
    device_id = body.device_id.strip()

    # Почта обязательна: по ней приходит код входа. Потом её не поменять.
    email = (getattr(body, "email", "") or "").strip().lower()

    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 120:
        raise HTTPException(
            status_code=422,
            detail="Введите настоящую почту — на неё будет приходить код",
        )

    # Устройство уже регистрировалось — возвращаем тот же аккаунт.
    finder = getattr(store, "find_student_by_device", None)
    if callable(finder):
        existing = finder(device_id)

        if existing:
            flags = student_flags(existing["id"])

            if flags.get("blocked") or flags.get("sync_disabled"):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "blocked" if flags.get("blocked") else "restricted",
                        "message": "Доступ ограничен. Напишите в поддержку в Telegram: @nso_diary_bot",
                    },
                )

            return _device_token(existing)

    name = body.name.strip()
    class_name = body.class_name.strip()

    # Одна почта — один аккаунт.
    email_finder = getattr(store, "find_student_by_email", None)

    if callable(email_finder):
        try:
            taken = email_finder(email)
        except Exception:  # noqa: BLE001
            taken = None

        if taken:
            raise HTTPException(
                status_code=409,
                detail="Эта почта уже используется. Войдите по почте.",
            )

    # Логин генерируем из устройства — он уникален и не мешает.
    login = "dev_" + device_id.strip().lower()[:36]

    counter = 1
    while store.find_student_by_login(login):
        counter += 1
        login = "dev_" + device_id.strip().lower()[:30] + "_" + str(counter)

    student = store.add_student(
        login=login,
        password_hash=None,
        full_name=name,
        class_name=class_name,
    )

    mailer = getattr(store, "set_email", None)

    if callable(mailer):
        try:
            mailer(student["id"], email)
            student["email"] = email
        except Exception:  # noqa: BLE001
            pass

    binder = getattr(store, "set_device", None)
    if callable(binder):
        try:
            binder(student["id"], device_id)
            student["device_id"] = device_id
        except Exception:  # noqa: BLE001 — колонка может быть не создана
            pass

    return _device_token(student)


@router.post("/auth/device", response_model=DirectOut)
def auth_by_device(
    body: DeviceIn, response: Response = None, store=Depends(get_store)
) -> DirectOut:
    """Авто-вход: устройство уже зарегистрировано — отдаём сессию."""
    finder = getattr(store, "find_student_by_device", None)

    if not callable(finder):
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    student = finder(body.device_id.strip())

    if not student:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    flags = student_flags(student["id"])

    if flags.get("blocked") or flags.get("sync_disabled"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "blocked" if flags.get("blocked") else "restricted",
                "message": "Доступ ограничен. Напишите в поддержку в Telegram: @nso_diary_bot",
            },
        )

    return _device_token(student)


@router.post("/auth/confirm", response_model=ConfirmOut)
def confirm(body: ConfirmIn, store=Depends(get_store)) -> ConfirmOut:
    request = load_request(body.request_id)
    assert_alive(request)

    if int(request.get("attempts") or 0) >= _settings.max_attempts:
        raise HTTPException(status_code=429, detail="Слишком много запросов кода")

    telegram_id = None
    if body.init_data:
        data = validate_init_data(body.init_data, _settings.bot_token)
        if not data:
            raise HTTPException(status_code=401, detail="Не удалось проверить данные Telegram")
        telegram_id = ((data.get("user") or {}).get("id")) or None
    elif not _settings.demo_mode:
        raise HTTPException(status_code=401, detail="Откройте мини-приложение в Telegram")

    # --- Подписка на канал ------------------------------------------------
    # Проверяем до выдачи кода: без подписки войти нельзя.
    if _settings.require_subscription and telegram_id:
        subscribed = check_subscription(
            telegram_id,
            _settings.bot_token,
            _settings.channel_id,
        )

        if subscribed is False:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "not_subscribed",
                    "message": "Сначала подпишитесь на канал NSO Diary.",
                    "subscribe_url": channel_link(
                        _settings.channel_id, _settings.channel_url
                    ),
                },
            )
        # subscribed is None — проверить не удалось (бот не админ канала
        # или сбой Telegram). Не блокируем вход: иначе из-за чужой ошибки
        # никто не сможет войти.

    code = generate_code()
    student = store.get_student(request["student_id"])

    store.update_auth_request(
        request["id"],
        status="code_issued",
        code=code,
        telegram_id=telegram_id,
        code_expires_at=iso(now() + timedelta(seconds=_settings.code_ttl)),
        attempts=int(request.get("attempts") or 0) + 1,
    )

    return ConfirmOut(
        code=code,
        expires_in=_settings.code_ttl,
        name=(student or {}).get("full_name"),
    )


@router.get("/auth/status", response_model=StatusOut)
def status(request_id: str = Query(min_length=8, max_length=64), store=Depends(get_store)) -> StatusOut:
    request = store.get_auth_request(request_id)
    if not request:
        raise HTTPException(status_code=404, detail="Запрос на вход не найден")

    if request.get("status") not in {"confirmed", "expired"} and is_expired(request.get("expires_at")):
        store.update_auth_request(request_id, status="expired")
        request["status"] = "expired"

    left = seconds_left(request.get("code_expires_at")) if request.get("status") == "code_issued" else 0

    return StatusOut(
        status=request.get("status") or "pending",
        expires_in=left if request.get("status") == "code_issued" else seconds_left(request.get("expires_at")),
        deeplink=deeplink_for(request_id),
        has_code=bool(request.get("code")),
    )


# --------------------------------------------------------------------------
# Шаг 3: проверка кода и сессия
# --------------------------------------------------------------------------


@router.post("/auth/verify", response_model=TokenOut)
def verify(body: VerifyIn, store=Depends(get_store)) -> TokenOut:
    request = load_request(body.request_id)
    assert_alive(request)

    if request.get("status") != "code_issued" or not request.get("code"):
        raise HTTPException(status_code=409, detail="Код ещё не выдан. Получите его в Telegram")

    if int(request.get("attempts") or 0) > _settings.max_attempts:
        raise HTTPException(status_code=429, detail="Слишком много попыток. Начните вход заново")

    if is_expired(request.get("code_expires_at")):
        raise HTTPException(status_code=410, detail="Код истёк. Получите новый в Telegram")

    if not codes_match(request["code"], body.code):
        store.update_auth_request(body.request_id, attempts=int(request.get("attempts") or 0) + 1)
        raise HTTPException(status_code=401, detail="Неверный код")

    student = store.get_student(request["student_id"])
    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    store.update_auth_request(body.request_id, status="confirmed", confirmed_at=iso(now()))
    token = issue_token({"sub": student["id"], "login": student.get("login")}, _settings.jwt_secret, _settings.token_ttl)

    return TokenOut(token=token, student=public_student(student))


# --------------------------------------------------------------------------
# Данные
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Профиль
# --------------------------------------------------------------------------


def _admin_guard_dep():
    """Админ-проверка из support.py — ленивый импорт, чтобы не было цикла."""
    import support

    return support.admin_guard


class ProfileOut(BaseModel):
    id: str
    name: str = ""
    class_name: str = ""
    login: str = ""
    bio: str = ""
    avatar_url: str = ""
    avatar_color: str = "blue"
    created_at: str | None = None
    marks: int = 0
    average: float | None = None
    has_password: bool = False
    email: str = ""
    last_seen_at: str = ""
    last_device: str = ""
    last_ip: str = ""
    # Пароль, который задал админ. Пусто, если ученик поставил свой.
    admin_password: str = ""


def _profile_payload(student: dict, store, activity: dict | None = None) -> ProfileOut:
    """Собирает профиль вместе со статистикой оценок."""
    activity = activity or {}
    marks: list[dict] = []

    try:
        marks = store.list_marks(student["id"]) or []
    except Exception:  # noqa: BLE001
        marks = []

    numbers = []

    for row in marks:
        # «5/4» — две оценки в одной записи: считаем обе.
        raw = str(row.get("mark") or "").replace(",", ".").strip()

        for piece in raw.replace("/", " ").split():
            try:
                numbers.append(float(piece))
            except ValueError:
                continue

    average = round(sum(numbers) / len(numbers), 2) if numbers else None

    return ProfileOut(
        id=student["id"],
        name=student.get("full_name") or "",
        class_name=student.get("class_name") or "",
        login=student.get("login") or "",
        bio=student.get("bio") or "",
        avatar_url=student.get("avatar_url") or "",
        avatar_color=student.get("avatar_color") or "blue",
        created_at=student.get("created_at"),
        marks=len(numbers),
        average=average,
        has_password=bool(student.get("password_hash")),
        last_seen_at=activity.get("created_at") or "",
        last_device=activity.get("device") or "",
        last_ip=activity.get("ip") or "",
        email=student.get("email") or "",
        admin_password=student.get("admin_password") or "",
    )


@router.get("/profile", response_model=ProfileOut)
def my_profile(
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> ProfileOut:
    """Профиль текущего ученика."""
    return _profile_payload(student, store, _last_activity(student["id"]))


@router.post("/profile", response_model=ProfileOut)
def update_my_profile(
    body: ProfileIn,
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> ProfileOut:
    """Меняет имя, описание, фото и цвет аватара."""
    updater = getattr(store, "update_profile", None)

    if not callable(updater):
        raise HTTPException(status_code=503, detail="Профиль недоступен")

    avatar = body.avatar_url
    if avatar and len(avatar) > 350000:
        raise HTTPException(status_code=413, detail="Фото слишком большое")

    updated = updater(
        student["id"],
        bio=body.bio,
        avatar_url=avatar,
        avatar_color=body.avatar_color,
        full_name=(body.full_name.strip() if body.full_name else None),
    )

    if not updated:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    return _profile_payload(updated, store, _last_activity(updated["id"]))


@router.delete("/admin/user/{student_id}")
def admin_delete_user(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> dict:
    """Полное удаление аккаунта ученика со всеми данными."""
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    remover = getattr(store, "delete_student", None)

    if not callable(remover):
        raise HTTPException(status_code=503, detail="Удаление недоступно")

    remover(student_id)

    # Флаги и уведомления тоже убираем — аккаунта больше нет.
    try:
        import support

        support.forget_student(student_id)
    except Exception:  # noqa: BLE001
        pass

    return {"ok": True}


@router.post("/admin/user/{student_id}/login", response_model=DirectOut)
def admin_login_as_user(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> DirectOut:
    """Админ входит в аккаунт ученика, чтобы увидеть его дневник.

    Выдаётся обычная сессия ученика на 2 часа.
    """
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    ttl = 60 * 60 * 2
    token = issue_token(
        {"sub": student["id"], "scope": "session"},
        _settings.jwt_secret,
        ttl,
    )

    _with_cookie(response, token, ttl)
    return DirectOut(
        token=token,
        expires_in=ttl,
        student={
            "id": student["id"],
            "name": student.get("full_name"),
            "class_name": student.get("class_name"),
        },
    )


def _device_label(agent: str) -> str:
    """Из User-Agent делаем понятную подпись устройства."""
    text = (agent or "").lower()

    if not text:
        return "неизвестно"

    system = ""
    if "iphone" in text:
        system = "iPhone"
    elif "ipad" in text:
        system = "iPad"
    elif "android" in text:
        system = "Android"
    elif "windows" in text:
        system = "Windows"
    elif "mac os" in text or "macintosh" in text:
        system = "macOS"
    elif "linux" in text:
        system = "Linux"

    browser = ""
    if "yabrowser" in text:
        browser = "Яндекс.Браузер"
    elif "edg/" in text:
        browser = "Edge"
    elif "firefox" in text:
        browser = "Firefox"
    elif "chrome" in text or "crios" in text:
        browser = "Chrome"
    elif "safari" in text:
        browser = "Safari"

    if system and browser:
        return f"{system} · {browser}"

    return system or browser or "устройство"


def _last_activity(student_id: str) -> dict:
    """Последняя запись в журнале действий этого ученика."""
    try:
        import logs

        rows = logs._rows(limit=1, student_id=student_id)

        if not rows:
            return {}

        row = rows[0]

        return {
            "created_at": row.get("created_at") or "",
            "device": _device_label(row.get("user_agent") or ""),
            "ip": row.get("ip") or "",
            "action": row.get("action") or "",
        }
    except Exception:  # noqa: BLE001
        return {}


@router.get("/admin/user/{student_id}/profile", response_model=ProfileOut)
def admin_user_profile(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> ProfileOut:
    """Профиль любого ученика — для админ-панели."""
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    return _profile_payload(student, store, _last_activity(student["id"]))


# --------------------------------------------------------------------------
# Админ: пароль ученика
# --------------------------------------------------------------------------


def _make_password() -> str:
    """Понятный глазу пароль: ytrk-4f7-qpx."""
    import secrets

    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    groups = [
        "".join(secrets.choice(alphabet) for _ in range(4))
        for _ in range(2)
    ]
    return "-".join(groups)


@router.delete("/admin/user/{student_id}/marks")
def admin_reset_marks(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> dict:
    """Полностью очищает оценки ученика — для пересбора закладкой."""
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    removed = len(store.list_marks(student_id) or [])

    store.clear_marks(student_id)

    return {"ok": True, "removed": removed}


@router.get("/admin/user/{student_id}/password")
def admin_see_password(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> dict:
    """Показывает пароль ученика, если его задал админ.

    Свой пароль ученика восстановить нельзя — хранится необратимый хеш.
    В этом случае возвращаем can_see=false и предлагаем сбросить.
    """
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    plain = student.get("admin_password") or ""

    if plain:
        return {
            "can_see": True,
            "password": plain,
            "reason": "",
            "login": student.get("login") or "",
        }

    if student.get("password_hash"):
        return {
            "can_see": False,
            "password": "",
            "reason": "Ученик поставил свой пароль — он зашифрован и увидеть его нельзя",
            "login": student.get("login") or "",
        }

    return {
        "can_see": False,
        "password": "",
        "reason": "Пароль ещё не задан",
        "login": student.get("login") or "",
    }


@router.post("/admin/user/{student_id}/password")
def admin_set_password(
    student_id: str,
    body: AdminPasswordIn | None = None,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> dict:
    """Ставит ученику новый пароль и показывает его админу."""
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    password = (body.password if body else "") or ""
    password = password.strip()

    if not password:
        password = _make_password()

    if len(password) < 6:
        raise HTTPException(
            status_code=422, detail="Пароль должен быть не короче 6 символов"
        )

    setter = getattr(store, "set_password", None)

    if not setter:
        raise HTTPException(status_code=503, detail="Хранилище недоступно")

    setter(student_id, hash_password(password))

    # Копию для админа кладём рядом — сам хеш необратим.
    save_plain = getattr(store, "set_admin_password", None)

    if save_plain:
        save_plain(student_id, password)

    return {
        "ok": True,
        "password": password,
        "login": student.get("login") or "",
    }


@router.post("/admin/user/{student_id}/link")
def admin_user_link(
    student_id: str,
    _: dict = Depends(_admin_guard_dep()),
    store=Depends(get_store),
) -> dict:
    """Одноразовая ссылка для входа без пароля — на 15 минут."""
    student = store.get_student(student_id)

    if not student:
        raise HTTPException(status_code=404, detail="Ученик не найден")

    # Одноразовый токен — та же схема, что у ссылки в профиле.
    # Через auth_requests падало: такого method в базе нет.
    ttl = 15 * 60

    token = issue_token(
        {"sub": student["id"], "scope": "one_time"},
        _settings.jwt_secret,
        ttl,
    )

    link = _settings.site_origin.rstrip("/") + "/login.html?one=" + token

    return {
        "ok": True,
        "link": link,
        "token": token,
        "expires_minutes": 15,
        "login": student.get("login") or "",
    }


@router.post("/profile/password")
def set_my_password(
    body: PasswordIn,
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> dict:
    """Задаёт или меняет пароль для входа с другого устройства."""
    current_hash = student.get("password_hash") or ""

    # Если пароль уже был — просим старый, иначе любой мог бы его сменить.
    if current_hash and not verify_password(body.current or "", current_hash):
        raise HTTPException(status_code=401, detail="Текущий пароль неверный")

    setter = getattr(store, "set_password", None)

    if not callable(setter):
        raise HTTPException(status_code=503, detail="Смена пароля недоступна")

    setter(student["id"], hash_password(body.password))

    # Ученик поставил свой пароль — копия для админа больше не нужна.
    drop_copy = getattr(store, "set_admin_password", None)

    if callable(drop_copy):
        drop_copy(student["id"], "")

    return {"ok": True, "login": student.get("login") or ""}


@router.post("/profile/link")
def make_one_time_link(
    student: dict = Depends(current_student),
) -> dict:
    """Одноразовая ссылка для входа с другого устройства.

    Живёт 15 минут и срабатывает один раз.
    """
    ttl = 15 * 60
    token = issue_token(
        {"sub": student["id"], "scope": "one_time"},
        _settings.jwt_secret,
        ttl,
    )

    return {
        "url": f"{_settings.site_origin}/login.html?one={token}",
        "code": token,
        "expires_in": ttl,
        "login": student.get("login") or "",
    }


@router.post("/auth/token", response_model=DirectOut)
def auth_by_one_time(
    body: OneTimeIn, response: Response = None, store=Depends(get_store)
) -> DirectOut:
    """Меняет одноразовую ссылку на обычную сессию."""
    payload = verify_token(body.token.strip(), _settings.jwt_secret)

    if not payload or payload.get("scope") != "one_time":
        raise HTTPException(status_code=401, detail="Ссылка недействительна")

    student = store.get_student(payload.get("sub") or "")

    if not student:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    flags = student_flags(student["id"])

    if flags.get("blocked") or flags.get("sync_disabled"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "blocked" if flags.get("blocked") else "restricted",
                "message": "Доступ ограничен. Напишите в поддержку в Telegram: @nso_diary_bot",
            },
        )

    return _device_token(student)


@router.get("/me")
def me(student: dict = Depends(current_student)) -> dict:
    return public_student(student)


@router.get("/marks")
def marks(student: dict = Depends(current_student), store=Depends(get_store)) -> dict:
    """Оценки ученика и средние баллы, посчитанные школой."""
    rows = store.list_marks(student["id"])

    averages: list[dict] = []
    getter = getattr(store, "list_averages", None)

    if callable(getter):
        try:
            averages = getter(student["id"]) or []
        except Exception:  # noqa: BLE001
            averages = []

    return {"items": rows, "averages": averages}


@router.get("/schedule")
def schedule(student: dict = Depends(current_student), store=Depends(get_store)) -> dict:
    """Расписание уроков класса ученика."""
    class_name = student.get("class_name") or ""
    rows = store.list_schedule(class_name) if class_name else []
    return {"items": rows, "class_name": class_name}


@router.get("/homework")
def homework(student: dict = Depends(current_student), store=Depends(get_store)) -> dict:
    """Домашние задания класса ученика."""
    class_name = student.get("class_name") or ""
    rows = store.list_homework(class_name) if class_name else []
    return {"items": rows, "class_name": class_name}


@router.get("/week")
def week(
    monday: str = Query(default="", max_length=10, description="Дата понедельника YYYY-MM-DD"),
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> dict:
    """Вся учебная неделя (пн–пт): уроки, задания и оценки по каждому дню.

    Один запрос вместо пяти — экран «Дневник» открывается быстрее,
    а точки «есть ДЗ» можно показать сразу на всех днях.
    """
    from datetime import date as date_cls
    from datetime import timedelta

    class_name = student.get("class_name") or ""

    # Понедельник: из параметра, иначе — начало текущей недели.
    if monday:
        try:
            year, month, day_num = (int(part) for part in monday.split("-"))
            start = date_cls(year, month, day_num)
        except (ValueError, TypeError):
            start = None
    else:
        start = None

    if start is None:
        today = date_cls.today()
        start = today - timedelta(days=today.weekday())

    lessons = store.list_schedule(class_name) if class_name else []
    tasks = store.list_homework(class_name) if class_name else []
    all_marks = store.list_marks(student["id"])

    # Файлы вложений по предмету — показываем на каждом дне недели.
    files_by_subject: dict[str, list[dict]] = {}

    lister = getattr(store, "list_files", None)
    if callable(lister):
        try:
            for row in lister(class_name) or []:
                key = (row.get("subject") or "").strip().lower()
                files_by_subject.setdefault(key, []).append(
                    {
                        "id": row.get("id"),
                        "subject": row.get("subject") or "",
                        "filename": row.get("filename") or "",
                        "mime": row.get("mime") or "",
                        "size": row.get("size_bytes") or 0,
                    }
                )
        except Exception:  # noqa: BLE001
            files_by_subject = {}

    # Оценки по датам: «12.11.2026» -> [{'subject':..., 'mark':...}]
    marks_by_date: dict[str, list[dict]] = {}
    for mark in all_marks:
        key = (mark.get("mark_date") or "").strip()
        if key:
            marks_by_date.setdefault(key, []).append(mark)

    days = []

    for offset in range(5):
        day_num = offset + 1
        current = start + timedelta(days=offset)
        date_iso = current.strftime("%Y-%m-%d")
        date_ru = "%02d.%02d.%04d" % (current.day, current.month, current.year)

        day_lessons = [row for row in lessons if int(row.get("day_of_week") or 0) == day_num]

        def files_for(subject_key: str) -> list[dict]:
            return files_by_subject.get(subject_key, [])

        def with_files_week(rows: list[dict], subject_key: str) -> list[dict]:
            """Дописывает к заданиям вложения предмета."""
            attached = files_for(subject_key)
            return [dict(row, files=attached) for row in rows]

        day_tasks: dict[str, list[dict]] = {}
        for task in tasks:
            if int(task.get("day_of_week") or 0) not in (0, day_num):
                continue
            key = (task.get("subject") or "").strip().lower()
            day_tasks.setdefault(key, []).append(task)

        day_marks: dict[str, list[str]] = {}
        for mark in marks_by_date.get(date_ru, []):
            key = (mark.get("subject") or "").strip().lower()
            day_marks.setdefault(key, []).append(mark.get("mark"))

        items = []
        used: set[int] = set()

        for lesson in day_lessons:
            key = (lesson.get("subject") or "").strip().lower()
            related = day_tasks.get(key, [])
            used.add(id(related))
            items.append(
                {
                    "lesson": lesson.get("lesson"),
                    "subject": lesson.get("subject"),
                    "room": lesson.get("room"),
                    "start_time": lesson.get("start_time"),
                    "end_time": lesson.get("end_time"),
                    "homework": with_files_week(related, key),
                    "marks": day_marks.get(key, []),
                }
            )

        for key, related in day_tasks.items():
            if id(related) in used:
                continue
            for task in related:
                items.append(
                    {
                        "lesson": None,
                        "subject": task.get("subject"),
                        "room": None,
                        "start_time": None,
                        "end_time": None,
                        "homework": with_files_week([task], key),
                        "marks": day_marks.get(key, []),
                    }
                )

        # Файлы по предметам, которых нет ни в уроке, ни в задании:
        # иначе вложение не дошло бы до ученика.
        shown = {
            (item.get("subject") or "").strip().lower()
            for item in items
            if any(task.get("files") for task in item.get("homework") or [])
        }

        for key, files in files_by_subject.items():
            if not files or key in shown:
                continue

            items.append(
                {
                    "lesson": None,
                    "subject": files[0].get("subject") or key,
                    "room": None,
                    "start_time": None,
                    "end_time": None,
                    "homework": [{"task": "", "files": files}],
                    "marks": day_marks.get(key, []),
                }
            )

        days.append(
            {
                "day": day_num,
                "date": date_iso,
                "date_ru": date_ru,
                "items": items,
                "lessons_count": len(day_lessons),
                "homework_count": sum(len(item["homework"]) for item in items),
            }
        )

    return {
        "class_name": class_name,
        "monday": start.strftime("%Y-%m-%d"),
        "days": days,
    }


@router.get("/files")
def list_files(
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> dict:
    """Файлы домашних заданий для класса ученика."""
    class_name = student.get("class_name") or ""
    lister = getattr(store, "list_files", None)

    if not callable(lister):
        return {"items": []}

    try:
        rows = lister(class_name)
    except Exception:  # noqa: BLE001 — таблицы может не быть
        rows = []

    items = [
        {
            "id": row.get("id"),
            "subject": row.get("subject") or "",
            "day_of_week": row.get("day_of_week") or 0,
            "title": row.get("title") or "",
            "filename": row.get("filename") or "",
            "mime": row.get("mime") or "",
            "size": row.get("size_bytes") or 0,
        }
        for row in rows
    ]

    return {"items": items}


@router.get("/file/{file_id}")
def download_file(
    file_id: str,
    student: dict = Depends(current_student),
    store=Depends(get_store),
):
    """Отдаёт файл домашнего задания как вложение."""
    from urllib.parse import quote

    from fastapi import Response

    getter = getattr(store, "get_file", None)

    if not callable(getter):
        raise HTTPException(status_code=404, detail="Файл не найден")

    row = getter(file_id)

    if not row:
        raise HTTPException(status_code=404, detail="Файл не найден")

    # Чужой класс не должен видеть файл.
    class_name = (student.get("class_name") or "").strip().lower()
    owner = (row.get("class_name") or "").strip().lower()

    if owner and class_name and owner != class_name:
        raise HTTPException(status_code=403, detail="Файл другого класса")

    try:
        import base64

        content = base64.b64decode(row.get("content") or "")
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="Файл повреждён") from None

    filename = row.get("filename") or "file"

    return Response(
        content=content,
        media_type=row.get("mime") or "application/octet-stream",
        headers={
            "Content-Disposition":
                f"attachment; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "private, max-age=86400",
        },
    )


@router.get("/day")
def day(
    day: int = Query(default=1, ge=1, le=7),
    date: str = Query(default="", max_length=10),
    student: dict = Depends(current_student),
    store=Depends(get_store),
) -> dict:
    """Всё для экрана «Дневник»: уроки, задания и оценки на день.

    Параметры:
      day  — день недели (1 = понедельник)
      date — дата в виде YYYY-MM-DD, по ней подбираются оценки
    """
    class_name = student.get("class_name") or ""

    lessons = store.list_schedule(class_name) if class_name else []
    lessons = [row for row in lessons if int(row.get("day_of_week") or 0) == day]

    tasks = store.list_homework(class_name) if class_name else []

    # Оценки за выбранную дату. В базе дата хранится как «12.11.2026».
    marks_by_subject: dict[str, list[dict]] = {}
    if date:
        try:
            year, month, day_num = (int(part) for part in date.split("-"))
            target = "%02d.%02d.%04d" % (day_num, month, year)
        except (ValueError, TypeError):
            target = ""

        if target:
            for mark in store.list_marks(student["id"]):
                if (mark.get("mark_date") or "").strip() != target:
                    continue
                key = (mark.get("subject") or "").strip().lower()
                marks_by_subject.setdefault(key, []).append(mark.get("mark"))

    # Задания привязываем к уроку по названию предмета и дню недели.
    by_subject: dict[str, list[dict]] = {}
    for task in tasks:
        if int(task.get("day_of_week") or 0) not in (0, day):
            continue
        by_subject.setdefault((task.get("subject") or "").strip().lower(), []).append(task)

    # Файлы вложений — по предмету.
    files_by_subject: dict[str, list[dict]] = {}

    lister = getattr(store, "list_files", None)
    if callable(lister):
        try:
            for row in lister(class_name) or []:
                key = (row.get("subject") or "").strip().lower()
                files_by_subject.setdefault(key, []).append(
                    {
                        "id": row.get("id"),
                        "subject": row.get("subject") or "",
                        "filename": row.get("filename") or "",
                        "mime": row.get("mime") or "",
                        "size": row.get("size_bytes") or 0,
                    }
                )
        except Exception:  # noqa: BLE001 — файлов может не быть
            files_by_subject = {}

    def with_files(tasks: list[dict], key: str) -> list[dict]:
        """Дописывает к каждому заданию список вложений предмета."""
        files = files_by_subject.get(key, [])
        return [dict(task, files=files) for task in tasks]

    items = []
    used: set[int] = set()

    for lesson in lessons:
        key = (lesson.get("subject") or "").strip().lower()
        related = by_subject.get(key, [])
        used.add(id(related))
        items.append(
            {
                "lesson": lesson.get("lesson"),
                "subject": lesson.get("subject"),
                "room": lesson.get("room"),
                "start_time": lesson.get("start_time"),
                "end_time": lesson.get("end_time"),
                "homework": with_files(related, key),
                "marks": marks_by_subject.get(key, []),
            }
        )

    # Задания по предметам, которых нет в расписании этого дня.
    for key, related in by_subject.items():
        if id(related) in used:
            continue
        for task in related:
            items.append(
                {
                    "lesson": None,
                    "subject": task.get("subject"),
                    "room": None,
                    "start_time": None,
                    "end_time": None,
                    "homework": with_files([task], key),
                    "marks": marks_by_subject.get(key, []),
                }
            )

    # Файлы по предметам, которых нет ни в расписании, ни в заданиях:
    # иначе вложение потерялось бы и до ученика не дошло.
    shown_files = {
        (item.get("subject") or "").strip().lower()
        for item in items
        if any(task.get("files") for task in item.get("homework") or [])
    }

    for key, files in files_by_subject.items():
        if not files or key in shown_files:
            continue

        items.append(
            {
                "lesson": None,
                "subject": files[0].get("subject") or key,
                "room": None,
                "start_time": None,
                "end_time": None,
                "homework": [{"task": "", "files": files}],
                "marks": marks_by_subject.get(key, []),
            }
        )

    homework_count = sum(len(item["homework"]) for item in items)

    return {
        "day": day,
        "date": date,
        "class_name": class_name,
        "items": items,
        "lessons_count": len(lessons),
        "homework_count": homework_count,
    }


# --------------------------------------------------------------------------
# Приём данных из закладки (bookmarklet)
#
# Зачем: официальный дневник НСО защищён антиботом ServicePipe — обычные
# HTTP-запросы получают заглушку с JS-проверкой. Но в браузере ученика
# страница уже открыта и проверку прошла. Поэтому сбор идёт на стороне
# браузера (закладка), а сюда приходит готовый результат.
#
# Так работает и на телефоне: не нужен ни Python, ни Chrome, ни сервер
# с браузером. Достаточно открыть дневник и нажать закладку.
# --------------------------------------------------------------------------


class BookmarkMarkIn(BaseModel):
    subject: str = Field(min_length=1, max_length=120)
    mark: str = Field(min_length=1, max_length=16)
    mark_date: str = Field(min_length=1, max_length=32)


class BookmarkLessonIn(BaseModel):
    lesson: int = Field(default=0, ge=0, le=20)
    subject: str = Field(default="", max_length=120)
    room: str = Field(default="", max_length=60)
    start_time: str = Field(default="", max_length=16)
    end_time: str = Field(default="", max_length=16)
    homework: str = Field(default="", max_length=20000)
    marks: list[str] = Field(default_factory=list)


class BookmarkDayIn(BaseModel):
    day_of_week: int = Field(default=0, ge=0, le=7)
    date: str = Field(default="", max_length=32)
    lessons: list[BookmarkLessonIn] = Field(default_factory=list)


class FileIn(BaseModel):
    """Файл вложения из домашнего задания."""

    subject: str = Field(default="", max_length=120)
    day_of_week: int = Field(default=0, ge=0, le=7)
    title: str = Field(default="", max_length=200)
    filename: str = Field(min_length=1, max_length=200)
    mime: str = Field(default="application/octet-stream", max_length=120)
    url: str = Field(default="", max_length=600)
    data: str = Field(default="", max_length=6000000)


class BookmarkAverageIn(BaseModel):
    """Строка таблицы «Отметки из журнала» — как её показывает школа."""

    subject: str = Field(default="", max_length=120)
    marks: list[str] = Field(default_factory=list)
    average: str = Field(default="", max_length=10)
    final_mark: str = Field(default="", max_length=10)


class BookmarkIn(BaseModel):
    """Данные, собранные закладкой на странице дневника."""

    token: str = Field(min_length=8, description="Сессия NSO Diary")
    grades: list[BookmarkMarkIn] = Field(default_factory=list)
    days: list[BookmarkDayIn] = Field(default_factory=list)
    files: list[FileIn] = Field(default_factory=list)
    averages: list[BookmarkAverageIn] = Field(default_factory=list)


class BookmarkOut(BaseModel):
    ok: bool
    marks: int
    lessons: int
    homework: int
    files: int = 0
    class_name: str = ""
    message: str = ""


class BookmarkKeyOut(BaseModel):
    key: str
    expires_in: int
    student: str = ""


@router.post("/ingest/key", response_model=BookmarkKeyOut)
def ingest_key(student: dict = Depends(current_student)) -> BookmarkKeyOut:
    """Выдаёт долгий ключ для закладки.

    Зачем отдельный ключ: закладка работает на school.nso.ru — это другой
    домен, поэтому localStorage сайта ей недоступен. Ключ встраивается
    в закладку при установке и живёт 90 дней.

    Ключ даёт доступ ТОЛЬКО к загрузке данных (/ingest/bookmarklet),
    читать чужие данные или входить с ним нельзя.
    """
    ttl = 60 * 60 * 24 * 90

    key = issue_token(
        {"sub": student["id"], "scope": "ingest", "name": student.get("full_name") or ""},
        _settings.jwt_secret,
        ttl,
    )

    return BookmarkKeyOut(
        key=key,
        expires_in=ttl,
        student=student.get("full_name") or "",
    )


@router.post("/ingest/bookmarklet", response_model=BookmarkOut)
def ingest_bookmarklet(body: BookmarkIn, store=Depends(get_store)) -> BookmarkOut:
    """Принимает оценки и дневник, собранные закладкой в браузере.

    Авторизация — ключ синхронизации (scope=ingest) или обычный JWT.
    Данные попадают только в аккаунт владельца ключа.
    """
    payload = verify_token(body.token.strip(), _settings.jwt_secret)
    if not payload:
        raise HTTPException(status_code=401, detail="Ключ недействителен — обновите закладку")

    # Ключ закладки не должен работать как сессия чтения, и наоборот.
    scope = payload.get("scope")
    if scope and scope != "ingest":
        raise HTTPException(status_code=401, detail="Неверный тип ключа")

    student = store.get_student(payload.get("sub", ""))
    if not student:
        raise HTTPException(status_code=401, detail="Ученик не найден")

    flags = student_flags(student["id"])

    if flags.get("blocked"):
        raise HTTPException(
            status_code=403,
            detail="Аккаунт заблокирован. Напишите в поддержку.",
        )

    if flags.get("sync_disabled"):
        raise HTTPException(
            status_code=403,
            detail="Синхронизация временно ограничена администратором.",
        )

    class_name = (student.get("class_name") or "").strip()

    # --- Оценки -----------------------------------------------------------
    #
    # Одна и та же оценка может стоять дважды за день (два урока одного
    # предмета). Поэтому считаем не «есть/нет», а СКОЛЬКО раз встретилась.
    #
    #   страница успеваемости — полная история, АВТОРИТЕТНЫЙ источник:
    #                           заменяет всё, что было;
    #   недельный дневник     — дополняет: берём максимум из того, что
    #                           пришло и что уже лежит. Повторный запуск
    #                           ничего не задваивает и ничего не теряет.
    from collections import Counter

    from parse_dates import normalize_mark_date

    def split_marks(mark: str) -> list[str]:
        """«4/5» — это ДВЕ оценки: 4 и 5. Так же «4.5» и «4,5».

        Дневник иногда ставит двойную оценку одной записью. Считаем её
        двумя — иначе она теряется при подсчёте среднего.
        """
        text = (mark or "").strip()

        if not text:
            return []

        parts = text.split("/")

        if len(parts) == 2:
            left = parts[0].strip()
            right = parts[1].strip()

            if left in {"1", "2", "3", "4", "5"} and right in {"1", "2", "3", "4", "5"}:
                return [left, right]

        dotted = text.replace(",", ".").replace(" ", "")

        if len(dotted) == 3 and dotted[1] == ".":
            left = dotted[0]
            right = dotted[2]

            if left in {"1", "2", "3", "4", "5"} and right in {"1", "2", "3", "4", "5"}:
                return [left, right]

        return [text]

    def mark_key(subject: str, mark: str, date_text: str) -> tuple[str, str, str] | None:
        """Ключ оценки. None, если данных не хватает."""
        subject = (subject or "").strip()
        mark = (mark or "").strip()
        mark_date = normalize_mark_date(date_text)

        if not subject or not mark or not mark_date:
            return None

        return (subject.lower(), mark, mark_date)

    # --- страница успеваемости ---
    page_counts: Counter = Counter()
    page_labels: dict[tuple[str, str, str], tuple[str, str]] = {}

    for item in body.grades:
        # Дробь «5/4» — это ОДНА запись журнала, так её и храним.
        key = mark_key(item.subject, item.mark, item.mark_date)
        if key is None:
            continue

        # Точный дубль (тот же предмет, оценка и дата) — это ОДНА запись.
        # Раньше считали «сколько раз встретилось», из-за чего появлялись
        # лишние оценки при повторной синхронизации.
        page_counts[key] = 1
        page_labels.setdefault(
            key, ((item.subject or "").strip(), (item.mark or "").strip())
        )

    # --- недельный дневник ---
    diary_counts: Counter = Counter()

    for day in body.days or []:
        day_date = day.date or ""

        for lesson in day.lessons:
            for mark in lesson.marks or []:
                key = mark_key(lesson.subject, mark, day_date)
                if key is None:
                    continue

                diary_counts[key] = 1
                page_labels.setdefault(
                    key, ((lesson.subject or "").strip(), (mark or "").strip())
                )

    def drop_fraction_halves(counts: Counter) -> Counter:
        """Если есть «5/4», убираем отдельные «5» и «4» за тот же день.

        Дневник иногда отдаёт двойную оценку одной записью, а страница
        успеваемости — двумя отдельными. Без этой чистки они складываются
        и появляются «лишние» оценки.
        """
        fractions: dict[tuple[str, str], set[str]] = {}

        for subject, mark, mark_date in counts:
            if "/" in mark:
                parts = {
                    piece.strip()
                    for piece in mark.split("/")
                    if piece.strip() in {"1", "2", "3", "4", "5"}
                }

                if len(parts) == 2:
                    fractions.setdefault((subject, mark_date), set()).update(parts)

        if not fractions:
            return counts

        cleaned: Counter = Counter()

        for key, count in counts.items():
            subject, mark, mark_date = key
            halves = fractions.get((subject, mark_date))

            if halves and "/" not in mark and mark in halves:
                continue

            cleaned[key] = count

        return cleaned

    def build_rows(counts: Counter) -> list[dict]:
        """Разворачивает счётчики обратно в строки оценок."""
        rows: list[dict] = []

        for key, count in counts.items():
            subject, mark = page_labels[key]
            for _ in range(count):
                rows.append(
                    {
                        "student_id": student["id"],
                        "subject": subject,
                        "mark": mark,
                        "mark_date": key[2],
                    }
                )

        return rows

    marks_saved = 0

    if page_counts:
        # НЕ стираем старое: закладка может прислать только текущую неделю.
        # Старые оценки сохраняем, новые — перезаписывают счётчик.
        fused_counts: Counter = Counter()

        try:
            for row in store.list_marks(student["id"]) or []:
                key = mark_key(
                    row.get("subject") or "",
                    row.get("mark") or "",
                    row.get("mark_date") or "",
                )

                if key is None:
                    continue

                fused_counts[key] += 1
                page_labels.setdefault(
                    key,
                    (
                        (row.get("subject") or "").strip(),
                        (row.get("mark") or "").strip(),
                    ),
                )
        except Exception:  # noqa: BLE001
            pass

        # Свежие данные важнее: их счётчики перекрывают старые.
        for key, count in page_counts.items():
            fused_counts[key] = count

        store.clear_marks(student["id"])
        marks_saved = store.insert_marks(
            student["id"], build_rows(drop_fraction_halves(fused_counts))
        )

    elif diary_counts:
        # Только неделя: дополняем, не стирая остальное.
        existing_counts: Counter = Counter()

        try:
            for row in store.list_marks(student["id"]) or []:
                key = mark_key(
                    row.get("subject") or "",
                    str(row.get("mark") or ""),
                    row.get("mark_date") or "",
                )
                if key is None:
                    continue

                existing_counts[key] += 1
                page_labels.setdefault(
                    key,
                    (
                        (row.get("subject") or "").strip(),
                        str(row.get("mark") or "").strip(),
                    ),
                )
        except Exception:  # noqa: BLE001 — база могла не ответить
            existing_counts = Counter()

        # Максимум из двух источников: повторный запуск не задваивает.
        merged = existing_counts.copy()
        for key, count in diary_counts.items():
            if count > merged.get(key, 0):
                merged[key] = count

        store.clear_marks(student["id"])
        marks_saved = store.insert_marks(
            student["id"], build_rows(drop_fraction_halves(merged))
        )

    # --- Средние баллы из журнала ---------------------------------------
    #
    # Школа считает средний по-своему (с учётом весов и «Н»), поэтому
    # не вычисляем его сами, а берём готовое число из таблицы журнала.
    averages_saved = 0

    if body.averages:
        setter = getattr(store, "save_averages", None)

        if callable(setter):
            try:
                averages_saved = setter(
                    student["id"],
                    [
                        {
                            "subject": (row.subject or "").strip(),
                            "marks": row.marks,
                            "average": (row.average or "").strip(),
                            "final_mark": (row.final_mark or "").strip(),
                        }
                        for row in body.averages
                        if (row.subject or "").strip() and row.average
                    ],
                )
            except Exception:  # noqa: BLE001 — таблицы может ещё не быть
                averages_saved = 0

    # --- Файлы домашних заданий -------------------------------------------
    files_saved = 0

    if body.files and class_name:
        saver = getattr(store, "save_files", None)

        if callable(saver):
            try:
                files_saved = saver(
                    class_name,
                    [
                        {
                            "subject": item.subject,
                            "day_of_week": item.day_of_week,
                            "title": item.title,
                            "filename": item.filename,
                            "mime": item.mime,
                            "source_url": item.url,
                            "content": item.data,
                            "size_bytes": len(item.data) * 3 // 4,
                        }
                        for item in body.files
                        if item.data
                    ],
                )
            except Exception:  # noqa: BLE001 — файлы не критичны
                files_saved = 0

    # --- Дневник ----------------------------------------------------------
    lessons_saved = 0
    homework_saved = 0

    if body.days and class_name:
        schedule_rows = []
        homework_rows = []

        for day in body.days:
            day_of_week = day.day_of_week or 1
            date_ru = day.date or ""

            for lesson in day.lessons:
                subject = lesson.subject.strip()
                if not subject:
                    continue

                schedule_rows.append(
                    {
                        "class_name": class_name,
                        "day_of_week": day_of_week,
                        "lesson": lesson.lesson or (len(schedule_rows) + 1),
                        "subject": subject,
                        "room": lesson.room.strip(),
                        "start_time": lesson.start_time.strip(),
                        "end_time": lesson.end_time.strip(),
                    }
                )

                task = lesson.homework.strip()
                if task:
                    homework_rows.append(
                        {
                            "class_name": class_name,
                            "subject": subject,
                            "day_of_week": day_of_week,
                            "due_date": date_ru,
                            "task": task,
                        }
                    )

        if schedule_rows:
            store.clear_schedule(class_name)
            store.clear_homework(class_name)
            lessons_saved = store.insert_schedule(schedule_rows)
            homework_saved = store.insert_homework(homework_rows)

    if hasattr(store, "log_sync"):
        try:
            store.log_sync(
                "bookmarklet",
                marks=marks_saved,
                schedule=lessons_saved,
                homework=homework_saved,
                ok=True,
                student_id=student["id"],
            )
        except Exception:  # noqa: BLE001
            pass

    return BookmarkOut(
        ok=True,
        marks=marks_saved,
        lessons=lessons_saved,
        homework=homework_saved,
        files=files_saved,
        class_name=class_name,
        message="Данные загружены",
    )


@router.get("/sync/status")
def sync_status(student: dict = Depends(current_student), store=Depends(get_store)) -> dict:
    """Когда данные обновлялись в последний раз.

    Сайт показывает напоминание «пора обновить через закладку»,
    если прошло больше двух часов.
    """
    from datetime import datetime, timezone

    last = None
    source = ""

    getter = getattr(store, "last_sync", None)
    if callable(getter):
        try:
            last = getter(student["id"])
        except Exception:  # noqa: BLE001
            last = None

    if isinstance(last, dict):
        source = last.get("source") or ""
        last = last.get("created_at")

    if not last:
        return {
            "last_sync": None,
            "source": source,
            "minutes_ago": None,
            "stale": True,
        }

    # Считаем, сколько минут назад это было.
    minutes = None
    try:
        moment = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        minutes = int((datetime.now(timezone.utc) - moment).total_seconds() // 60)
    except (ValueError, TypeError):
        minutes = None

    return {
        "last_sync": str(last),
        "source": source,
        "minutes_ago": minutes,
        "stale": minutes is None or minutes >= 120,
    }


@router.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "db": "supabase" if _settings.db_enabled else "memory",
        "bot": bool(_settings.bot_enabled),
        "demo": _settings.demo_mode,
        "env": diagnostics(),
    }


# --------------------------------------------------------------------------
# Поддержка и админ-панель
#
# Модуль support.py подключается последним: он обращается к функциям
# этого файла (_settings, get_store, current_student), поэтому импорт
# должен идти после их определения.
# --------------------------------------------------------------------------

from support import router as support_router  # noqa: E402

router.include_router(support_router)

try:
    from chat import router as chat_router

    router.include_router(chat_router)
except Exception:  # noqa: BLE001 — чат не критичен для входа
    pass

try:
    from push import router as push_router

    router.include_router(push_router)
except Exception:  # noqa: BLE001 — push не критичен для входа
    pass

try:
    from logs import router as logs_router

    router.include_router(logs_router)
except Exception:  # noqa: BLE001 — журнал не критичен
    pass

try:
    from email_auth import router as email_router

    router.include_router(email_router)
except Exception:  # noqa: BLE001 — вход по почте не критичен
    pass

try:
    from eljur_sync import router as eljur_router

    router.include_router(eljur_router)
except Exception:  # noqa: BLE001 — прямая синхронизация не критична
    pass

try:
    from ai_chat import router as ai_router

    router.include_router(ai_router)
except Exception:  # noqa: BLE001 — ИИ-агент не критичен
    pass

try:
    from stats import router as stats_router

    router.include_router(stats_router)
except Exception:  # noqa: BLE001 — цифры не критичны
    pass

try:
    from site_extra import router as site_router

    router.include_router(site_router)
except Exception:  # noqa: BLE001 — серверы и донат не критичны
    pass
