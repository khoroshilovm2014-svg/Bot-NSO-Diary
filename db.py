"""Доступ к данным: Supabase (PostgREST) или память для локальной разработки.

Интерфейс одинаковый, поэтому API не знает, где лежат данные.
В продакшене используется SupabaseStore с service_role ключом.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


# --------------------------------------------------------------------------
# Утилиты времени
# --------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_expired(value: str | None) -> bool:
    moment = parse_iso(value)
    return moment is None or moment <= now()


# --------------------------------------------------------------------------
# Supabase (PostgREST)
# --------------------------------------------------------------------------


# Логин: буквы, цифры, точка, дефис, подчёркивание, собака.
# Всё остальное (кавычки, скобки, «or») отсекаем ДО обращения к базе —
# иначе спецсимволы ломают фильтр PostgREST и он отвечает ошибкой.
LOGIN_RE = __import__("re").compile(r"^[A-Za-z0-9_.@-]{1,64}$")


def safe_login(value: str) -> str | None:
    """Возвращает логин, если он безопасен. Иначе None."""
    text = (value or "").strip()

    if not LOGIN_RE.match(text):
        return None

    return text


class SupabaseStore:
    """Работа с таблицами через REST API Supabase (service_role)."""

    def __init__(self, url: str, key: str, timeout: int = 15) -> None:
        self.base = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    # -- низкий уровень ----------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        body: dict | list | None = None,
        prefer: str | None = None,
    ):
        url = f"{self.base}/rest/v1/{path}"
        if params:
            url += "?" + urlencode(params)

        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(url, data=data, method=method)
        request.add_header("apikey", self.key)
        request.add_header("Authorization", f"Bearer {self.key}")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        if prefer:
            request.add_header("Prefer", prefer)

        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"Supabase {method} {path}: HTTP {exc.code} {detail}") from exc

        return json.loads(raw) if raw else None

    def _select_one(self, table: str, **filters) -> dict | None:
        params = {"select": "*", "limit": "1", **{k: f"eq.{v}" for k, v in filters.items()}}
        rows = self._request("GET", table, params=params)
        return rows[0] if rows else None

    # -- студенты ----------------------------------------------------------

    def find_student_by_login(self, login: str) -> dict | None:
        login = safe_login(login)

        if not login:
            return None

        return self._select_one("students", login=login.lower())


    def find_student_by_email(self, email: str) -> dict | None:
        """Ищет ученика по привязанной почте."""
        text = (email or "").strip().lower()

        if not text or "@" not in text:
            return None

        rows = self._request(
            "GET",
            "students",
            params={
                "select": "*",
                "email": "eq." + text,
                "limit": "1",
            },
        ) or []

        return rows[0] if rows else None

    def set_email(self, student_id: str, email: str) -> None:
        """Привязывает почту к аккаунту."""
        self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={"email": (email or "").strip().lower()},
            prefer="return=minimal",
        )

    def save_averages(self, student_id: str, rows: list[dict]) -> int:
        """Заменяет средние баллы ученика данными из журнала школы."""
        if not rows:
            return 0

        # Запасное хранилище: работает, даже если миграция ещё не выполнена
        if not hasattr(self, "_averages_fallback"):
            self._averages_fallback = {}

        self._averages_fallback[student_id] = [
            {
                "subject": row["subject"],
                "average": row["average"],
                "final_mark": row.get("final_mark") or "",
                "marks": row.get("marks") or [],
            }
            for row in rows
        ]

        self._request(
            "DELETE",
            "subject_averages",
            params={"student_id": f"eq.{student_id}"},
            prefer="return=minimal",
        )

        payload = [
            {
                "student_id": student_id,
                "subject": row["subject"],
                "average": row["average"],
                "final_mark": row.get("final_mark") or "",
                "marks": row.get("marks") or [],
            }
            for row in rows
        ]

        self._request(
            "POST",
            "subject_averages",
            body=payload,
            prefer="return=minimal",
        )

        return len(payload)

    def list_averages(self, student_id: str) -> list[dict]:
        """Средние баллы ученика по предметам."""
        try:
            rows = self._request(
                "GET",
                "subject_averages",
                params={
                    "student_id": f"eq.{student_id}",
                    "select": "subject,average,final_mark,marks",
                    "order": "subject",
                },
            ) or []
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            rows = []

        if rows:
            return rows

        fallback = getattr(self, "_averages_fallback", {})
        return fallback.get(student_id, [])

    def set_eljur(self, student_id: str, cookies_enc: str,
                  user_id: str) -> None:
        """Сохраняет зашифрованные cookies портала."""
        self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={
                "eljur_cookies": cookies_enc,
                "eljur_user": user_id or "",
            },
            prefer="return=minimal",
        )

    def mark_eljur_synced(self, student_id: str) -> None:
        """Отмечает время последней синхронизации портала."""
        from datetime import datetime, timezone

        try:
            self._request(
                "PATCH",
                "students",
                params={"id": f"eq.{student_id}"},
                body={"eljur_synced_at": datetime.now(timezone.utc).isoformat()},
                prefer="return=minimal",
            )
        except RuntimeError:
            pass

    def find_student_by_esia(self, esia_id: str) -> dict | None:
        return self._select_one("students", esia_id=esia_id)

    def get_student(self, student_id: str) -> dict | None:
        return self._select_one("students", id=student_id)

    def add_student(
        self,
        login: str,
        password_hash: str | None,
        full_name: str,
        class_name: str = "",
        esia_id: str | None = None,
    ) -> dict:
        rows = self._request(
            "POST",
            "students",
            body={
                "login": login.lower(),
                "password_hash": password_hash,
                "full_name": full_name,
                "class_name": class_name,
                "esia_id": esia_id,
            },
            prefer="return=representation",
        )
        return rows[0]

    def set_esia_id(self, student_id: str, esia_id: str) -> None:
        """Привязывает идентификатор Госуслуг к ученику."""
        self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={"esia_id": esia_id},
            prefer="return=minimal",
        )

    def find_student_by_device(self, device_id: str) -> dict | None:
        """Ищет аккаунт, привязанный к устройству."""
        try:
            return self._select_one("students", device_id=device_id)
        except RuntimeError:
            # Колонки может не быть — тогда авто-вход недоступен.
            return None

    def set_device(self, student_id: str, device_id: str) -> None:
        """Привязывает устройство к аккаунту."""
        self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={"device_id": device_id},
            prefer="return=minimal",
        )

    def list_files(self, class_name: str) -> list[dict]:
        """Файлы домашних заданий класса."""
        try:
            return self._request(
                "GET",
                "homework_files",
                params={
                    "select": "id,class_name,subject,day_of_week,title,"
                              "filename,mime,size_bytes,created_at",
                    "class_name": f"eq.{class_name}",
                    "order": "created_at.desc",
                    "limit": "200",
                },
            )
        except RuntimeError:
            # Таблицы может не быть — файлов просто нет.
            return []

    def get_file(self, file_id: str) -> dict | None:
        """Файл целиком, вместе с содержимым."""
        try:
            rows = self._request(
                "GET",
                "homework_files",
                params={"select": "*", "id": f"eq.{file_id}", "limit": "1"},
            )
        except RuntimeError:
            return None

        return rows[0] if rows else None

    def save_files(self, class_name: str, files: list[dict]) -> int:
        """Сохраняет файлы, пропуская уже известные (по ссылке)."""
        if not files:
            return 0

        known: set[str] = set()

        try:
            rows = self._request(
                "GET",
                "homework_files",
                params={"select": "source_url", "class_name": f"eq.{class_name}",
                        "limit": "500"},
            )
            known = {row.get("source_url") for row in rows if row.get("source_url")}
        except RuntimeError:
            pass

        fresh = [
            {
                "class_name": class_name,
                "subject": item.get("subject", ""),
                "day_of_week": item.get("day_of_week", 0),
                "title": item.get("title", ""),
                "filename": item.get("filename", ""),
                "mime": item.get("mime", "application/octet-stream"),
                "size_bytes": item.get("size_bytes", 0),
                "source_url": item.get("source_url", ""),
                "content": item.get("content", ""),
            }
            for item in files
            if item.get("content") and item.get("source_url") not in known
        ]

        if not fresh:
            return 0

        try:
            self._request(
                "POST",
                "homework_files",
                body=fresh,
                prefer="return=minimal",
            )
        except RuntimeError:
            return 0

        return len(fresh)

    def set_password(self, student_id: str, password_hash: str) -> None:
        """Задаёт новый хеш пароля."""
        self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body={"password_hash": password_hash},
            prefer="return=minimal",
        )

    def set_admin_password(self, student_id: str, plain: str) -> None:
        """Копия пароля для админа — хеш необратим.

        Пустая строка стирает копию (ученик поставил свой пароль).
        """
        try:
            self._request(
                "PATCH",
                "students",
                params={"id": f"eq.{student_id}"},
                body={"admin_password": plain or ""},
                prefer="return=minimal",
            )
        except RuntimeError:
            # Колонки ещё нет — не критично, админ просто не увидит пароль.
            pass

    def delete_student(self, student_id: str) -> None:
        """Удаляет аккаунт. Связанные данные уходят по cascade."""
        self._request(
            "DELETE",
            "students",
            params={"id": f"eq.{student_id}"},
            prefer="return=minimal",
        )

    def update_profile(
        self,
        student_id: str,
        bio: str | None = None,
        avatar_url: str | None = None,
        avatar_color: str | None = None,
        full_name: str | None = None,
    ) -> dict | None:
        """Обновляет профиль. Меняет только переданные поля."""
        body: dict = {}

        if bio is not None:
            body["bio"] = bio
        if avatar_url is not None:
            body["avatar_url"] = avatar_url
        if avatar_color is not None:
            body["avatar_color"] = avatar_color
        if full_name is not None:
            body["full_name"] = full_name

        if not body:
            return self.get_student(student_id)

        rows = self._request(
            "PATCH",
            "students",
            params={"id": f"eq.{student_id}"},
            body=body,
            prefer="return=representation",
        )

        return rows[0] if rows else None

    # -- запросы на вход ---------------------------------------------------

    def create_auth_request(self, student_id: str, method: str, ttl: int) -> dict:
        rows = self._request(
            "POST",
            "auth_requests",
            body={
                "student_id": student_id,
                "method": method,
                "status": "pending",
                "expires_at": iso(now() + timedelta(seconds=ttl)),
            },
            prefer="return=representation",
        )
        return rows[0]

    def get_auth_request(self, request_id: str) -> dict | None:
        return self._select_one("auth_requests", id=request_id)

    def update_auth_request(self, request_id: str, **fields) -> dict | None:
        rows = self._request(
            "PATCH",
            "auth_requests",
            params={"id": f"eq.{request_id}"},
            body=fields,
            prefer="return=representation",
        )
        return rows[0] if rows else None

    # -- отметки -----------------------------------------------------------

    def list_marks(self, student_id: str) -> list[dict]:
        return self._request(
            "GET",
            "marks",
            params={
                "select": "*",
                "student_id": f"eq.{student_id}",
                "order": "mark_date.desc",
            },
        ) or []

    # -- расписание и домашние задания -------------------------------------

    def list_schedule(self, class_name: str) -> list[dict]:
        return self._request(
            "GET",
            "schedule",
            params={
                "select": "*",
                "class_name": f"eq.{class_name}",
                "order": "day_of_week.asc,lesson.asc",
            },
        ) or []

    def list_homework(self, class_name: str) -> list[dict]:
        try:
            return self._request(
                "GET",
                "homework",
                params={
                    "select": "*",
                    "class_name": f"eq.{class_name}",
                    "order": "due_date.asc,subject.asc",
                },
            ) or []
        except RuntimeError:
            # Таблица homework ещё не создана (не применён sql/03_homework.sql).
            # Расписание при этом должно работать, поэтому отдаём пустой список.
            return []

    # -- запись (данные из закладки / парсера) ------------------------------

    def clear_marks(self, student_id: str) -> None:
        """Удаляет оценки ученика перед новой загрузкой."""
        self._request(
            "DELETE",
            "marks",
            params={"student_id": f"eq.{student_id}"},
            prefer="return=minimal",
        )

    def insert_marks(self, student_id: str, rows: list[dict]) -> int:
        """Вставляет оценки. rows: [{subject, mark, mark_date}]."""
        if not rows:
            return 0
        payload = [
            {
                "student_id": student_id,
                "subject": row["subject"],
                "mark": row["mark"],
                "mark_date": row["mark_date"],
            }
            for row in rows
        ]
        self._request("POST", "marks", body=payload, prefer="return=minimal")
        return len(payload)

    def clear_schedule(self, class_name: str) -> None:
        self._request(
            "DELETE",
            "schedule",
            params={"class_name": f"eq.{class_name}"},
            prefer="return=minimal",
        )

    def insert_schedule(self, rows: list[dict]) -> int:
        """Вставляет уроки. rows: [{class_name, day_of_week, lesson, subject, ...}]."""
        if not rows:
            return 0
        self._request("POST", "schedule", body=rows, prefer="return=minimal")
        return len(rows)

    def clear_homework(self, class_name: str) -> None:
        try:
            self._request(
                "DELETE",
                "homework",
                params={"class_name": f"eq.{class_name}"},
                prefer="return=minimal",
            )
        except RuntimeError:
            # Таблицы ещё нет — нечего чистить.
            pass

    def insert_homework(self, rows: list[dict]) -> int:
        """Вставляет задания. rows: [{class_name, subject, day_of_week, due_date, task}]."""
        if not rows:
            return 0
        try:
            self._request("POST", "homework", body=rows, prefer="return=minimal")
        except RuntimeError:
            return 0
        return len(rows)

    def log_sync(self, source: str, marks: int, schedule: int, homework: int,
                 ok: bool = True, error: str = "",
                 student_id: str | None = None) -> None:
        """Пишет отметку о синхронизации (если таблица создана).

        Дополнительно ставит время на самом ученике (students.last_synced_at):
        даже если журнал не ведётся, сайт узнает, что данные свежие.
        """
        try:
            body = {
                "source": source,
                "marks_count": marks,
                "schedule_count": schedule,
                "homework_count": homework,
                "ok": ok,
                "error": error[:500],
            }
            if student_id:
                body["student_id"] = student_id

            self._request(
                "POST",
                "sync_log",
                body=body,
                prefer="return=minimal",
            )
        except RuntimeError:
            # Таблицы может не быть — это не ошибка.
            pass

        # Запасная отметка на ученике — не критична, ошибки глотаем.
        if student_id and ok:
            try:
                self._request(
                    "PATCH",
                    "students",
                    params={"id": f"eq.{student_id}"},
                    body={"last_synced_at": iso(now())},
                    prefer="return=minimal",
                )
            except RuntimeError:
                pass

    def last_sync(self, student_id: str | None = None) -> dict | None:
        """Последняя успешная синхронизация (для напоминаний на сайте)."""
        params: dict = {
            "select": "source,created_at,marks_count,schedule_count,homework_count",
            "ok": "eq.true",
            "order": "created_at.desc",
            "limit": "1",
        }
        if student_id:
            params["student_id"] = f"eq.{student_id}"

        try:
            rows = self._request("GET", "sync_log", params=params)
        except RuntimeError:
            # Таблицы нет — журнал не вёлся, пробуем запасной столбец.
            rows = None

        if rows:
            return rows[0]

        # Запасной источник: время прямо на ученике (students.last_synced_at).
        # Он заполняется при каждой успешной загрузке, даже когда sync_log
        # не создан, — баннер «пора обновить» не зависает.
        if student_id:
            try:
                people = self._request(
                    "GET",
                    "students",
                    params={
                        "select": "last_synced_at",
                        "id": f"eq.{student_id}",
                        "limit": "1",
                    },
                )
            except RuntimeError:
                people = None

            if people and people[0].get("last_synced_at"):
                return {
                    "source": "bookmarklet",
                    "created_at": people[0]["last_synced_at"],
                }

        return None


# --------------------------------------------------------------------------
# Память (DEV / DEMO)
# --------------------------------------------------------------------------


class MemoryStore:
    """Хранилище в памяти процесса: удобно для тестов и демо без Supabase."""

    def __init__(self) -> None:
        self.students: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}

    def find_student_by_login(self, login: str) -> dict | None:
        login = login.lower()
        return next((s for s in self.students.values() if s["login"] == login), None)

    def find_student_by_esia(self, esia_id: str) -> dict | None:
        return next((s for s in self.students.values() if s.get("esia_id") == esia_id), None)

    def get_student(self, student_id: str) -> dict | None:
        return self.students.get(student_id)

    def add_student(
        self,
        login: str,
        password_hash: str | None,
        full_name: str,
        class_name: str = "",
        esia_id: str | None = None,
    ) -> dict:
        student = {
            "id": str(uuid.uuid4()),
            "login": login.lower(),
            "password_hash": password_hash,
            "full_name": full_name,
            "class_name": class_name,
            "esia_id": esia_id,
            "created_at": iso(now()),
        }
        self.students[student["id"]] = student
        return student

    def set_esia_id(self, student_id: str, esia_id: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["esia_id"] = esia_id

    def find_student_by_device(self, device_id: str) -> dict | None:
        for student in self.students.values():
            if student.get("device_id") == device_id:
                return student
        return None

    def set_device(self, student_id: str, device_id: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["device_id"] = device_id

    def list_files(self, class_name: str) -> list[dict]:
        return [
            {k: v for k, v in row.items() if k != "content"}
            for row in self._file_rows()
            if (row.get("class_name") or "").lower() == (class_name or "").lower()
        ]

    def get_file(self, file_id: str) -> dict | None:
        for row in self._file_rows():
            if row.get("id") == file_id:
                return row
        return None

    def save_files(self, class_name: str, files: list[dict]) -> int:
        import uuid

        rows = self._file_rows()
        known = {row.get("source_url") for row in rows if row.get("source_url")}
        added = 0

        for item in files:
            if not item.get("content"):
                continue
            if item.get("source_url") and item.get("source_url") in known:
                continue

            rows.append(
                {
                    "id": str(uuid.uuid4()),
                    "class_name": class_name,
                    "subject": item.get("subject", ""),
                    "day_of_week": item.get("day_of_week", 0),
                    "title": item.get("title", ""),
                    "filename": item.get("filename", ""),
                    "mime": item.get("mime", "application/octet-stream"),
                    "size_bytes": item.get("size_bytes", 0),
                    "source_url": item.get("source_url", ""),
                    "content": item.get("content", ""),
                }
            )
            added += 1

        return added

    def _file_rows(self) -> list[dict]:
        if not hasattr(self, "_files"):
            self._files = []
        return self._files


    def find_student_by_email(self, email: str) -> dict | None:
        text = (email or "").strip().lower()

        for student in self.students.values():
            if (student.get("email") or "").strip().lower() == text:
                return student

        return None

    def set_email(self, student_id: str, email: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["email"] = (email or "").strip().lower()

    def save_averages(self, student_id: str, rows: list[dict]) -> int:
        student = self.students.get(student_id)

        if student is not None:
            student["averages"] = [
                {
                    "subject": row["subject"],
                    "average": row["average"],
                    "final_mark": row.get("final_mark") or "",
                    "marks": row.get("marks") or [],
                }
                for row in rows
            ]

        return len(rows)

    def list_averages(self, student_id: str) -> list[dict]:
        student = self.students.get(student_id) or {}
        return student.get("averages") or []

    def set_eljur(self, student_id: str, cookies_enc: str,
                  user_id: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["eljur_cookies"] = cookies_enc
            student["eljur_user"] = user_id or ""

    def mark_eljur_synced(self, student_id: str) -> None:
        from datetime import datetime, timezone

        student = self.students.get(student_id)
        if student:
            student["eljur_synced_at"] = datetime.now(timezone.utc).isoformat()

    def set_password(self, student_id: str, password_hash: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["password_hash"] = password_hash

    def set_admin_password(self, student_id: str, plain: str) -> None:
        student = self.students.get(student_id)
        if student:
            student["admin_password"] = plain or ""

    def delete_student(self, student_id: str) -> None:
        self.students.pop(student_id, None)

        for name in ("marks", "schedule", "homework"):
            rows = getattr(self, name, None)
            if isinstance(rows, list):
                setattr(self, name, [r for r in rows if r.get("student_id") != student_id])
            elif isinstance(rows, dict):
                rows.pop(student_id, None)

    def update_profile(
        self,
        student_id: str,
        bio: str | None = None,
        avatar_url: str | None = None,
        avatar_color: str | None = None,
        full_name: str | None = None,
    ) -> dict | None:
        student = self.students.get(student_id)
        if not student:
            return None

        if bio is not None:
            student["bio"] = bio
        if avatar_url is not None:
            student["avatar_url"] = avatar_url
        if avatar_color is not None:
            student["avatar_color"] = avatar_color
        if full_name is not None:
            student["full_name"] = full_name

        return student

    def create_auth_request(self, student_id: str, method: str, ttl: int) -> dict:
        request = {
            "id": str(uuid.uuid4()),
            "student_id": student_id,
            "method": method,
            "status": "pending",
            "code": None,
            "telegram_id": None,
            "attempts": 0,
            "expires_at": iso(now() + timedelta(seconds=ttl)),
            "code_expires_at": None,
            "created_at": iso(now()),
        }
        self.requests[request["id"]] = request
        return request

    def get_auth_request(self, request_id: str) -> dict | None:
        return self.requests.get(request_id)

    def update_auth_request(self, request_id: str, **fields) -> dict | None:
        request = self.requests.get(request_id)
        if not request:
            return None
        request.update(fields)
        return request

    def list_marks(self, student_id: str) -> list[dict]:
        return [m for m in self._marks if m.get("student_id") == student_id]

    def list_schedule(self, class_name: str) -> list[dict]:
        return [s for s in self._schedule if s.get("class_name") == class_name]

    def list_homework(self, class_name: str) -> list[dict]:
        return [h for h in self._homework if h.get("class_name") == class_name]

    # -- запись (в памяти: складываем в списки) -----------------------------

    @property
    def _marks(self) -> list[dict]:
        if not hasattr(self, "_marks_store"):
            self._marks_store: list[dict] = []
        return self._marks_store

    @property
    def _schedule(self) -> list[dict]:
        if not hasattr(self, "_schedule_store"):
            self._schedule_store: list[dict] = []
        return self._schedule_store

    @property
    def _homework(self) -> list[dict]:
        if not hasattr(self, "_homework_store"):
            self._homework_store: list[dict] = []
        return self._homework_store

    def clear_marks(self, student_id: str) -> None:
        self._marks_store = [
            m for m in self._marks if m.get("student_id") != student_id
        ]

    def insert_marks(self, student_id: str, rows: list[dict]) -> int:
        for row in rows:
            self._marks.append(
                {
                    "id": str(uuid.uuid4()),
                    "student_id": student_id,
                    "subject": row["subject"],
                    "mark": row["mark"],
                    "mark_date": row["mark_date"],
                }
            )
        return len(rows)

    def clear_schedule(self, class_name: str) -> None:
        self._schedule_store = [
            s for s in self._schedule if s.get("class_name") != class_name
        ]

    def insert_schedule(self, rows: list[dict]) -> int:
        for row in rows:
            self._schedule.append({**row, "id": str(uuid.uuid4())})
        return len(rows)

    def clear_homework(self, class_name: str) -> None:
        self._homework_store = [
            h for h in self._homework if h.get("class_name") != class_name
        ]

    def insert_homework(self, rows: list[dict]) -> int:
        for row in rows:
            self._homework.append({**row, "id": str(uuid.uuid4())})
        return len(rows)

    def log_sync(self, source: str, marks: int, schedule: int, homework: int,
                 ok: bool = True, error: str = "",
                 student_id: str | None = None) -> None:
        """Запоминает время синхронизации (в памяти)."""
        from datetime import datetime, timezone

        self._last_sync = {
            "source": source,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "marks_count": marks,
            "schedule_count": schedule,
            "homework_count": homework,
        }

    def last_sync(self, student_id: str | None = None) -> dict | None:
        return getattr(self, "_last_sync", None)


def build_store(settings) -> SupabaseStore | MemoryStore:
    if settings.db_enabled:
        return SupabaseStore(settings.supabase_url, settings.supabase_key)
    return MemoryStore()
