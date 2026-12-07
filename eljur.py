"""Клиент школьного портала НСО (ЭлЖур) без браузера.

Портал отдаёт готовый HTML — Selenium не нужен: качаем страницу
обычным httpx с cookies и разбираем selectolax.

Нумерация недель (проверено на живом портале):
    0  — текущая
    -1 — следующая
    1  — предыдущая, 2 — позапрошлая и т.д.

Запуск из терминала:
    python eljur.py --user u.20 --week 0 --cookie "строка cookie"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass, field

import httpx
from selectolax.lexbor import LexborHTMLParser

BASE = "https://school.nso.ru"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru,en;q=0.9",
    "Referer": BASE + "/journal-app",
}


class SessionExpired(Exception):
    """Портал выкинул на вход — cookies протухли."""


class PortalBlocked(Exception):
    """ServicePipe выдал JS-заглушку вместо данных."""


# --------------------------------------------------------------------------
# Cookies
# --------------------------------------------------------------------------


def cookies_from_string(raw: str) -> dict[str, str]:
    jar: dict[str, str] = {}

    for part in (raw or "").split(";"):
        part = part.strip()

        if not part or "=" not in part:
            continue

        name, _, value = part.partition("=")
        jar[name.strip()] = value.strip()

    return jar


def cookies_to_string(jar: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items())


# --------------------------------------------------------------------------
# Модели
# --------------------------------------------------------------------------


@dataclass
class Lesson:
    lesson: int = 0
    subject: str = ""
    room: str = ""
    start_time: str = ""
    end_time: str = ""
    homework: str = ""
    marks: list[str] = field(default_factory=list)


@dataclass
class Day:
    date: str = ""
    weekday: str = ""
    lessons: list[Lesson] = field(default_factory=list)


def _is_blocked(html: str) -> bool:
    """ServicePipe отдаёт 2 КБ заглушки вместо страницы."""
    return (
        "servicepipe" in html.lower()
        or "js-challenge-loader" in html
        or len(html) < 5000
    )


# --------------------------------------------------------------------------
# Синхронный клиент
# --------------------------------------------------------------------------


class Eljur:
    def __init__(self, cookies: dict[str, str], user_id: str = "u.20"):
        self.user_id = user_id
        self.client = httpx.Client(
            base_url=BASE,
            headers=HEADERS,
            cookies=cookies,
            timeout=20,
            follow_redirects=True,
        )

    def page(self, path: str) -> str:
        response = self.client.get(path)

        if response.status_code in (401, 403):
            raise SessionExpired(f"HTTP {response.status_code}")

        if "/login" in str(response.url):
            raise SessionExpired("редирект на вход")

        response.raise_for_status()

        if _is_blocked(response.text):
            raise PortalBlocked("ServicePipe")

        return response.text

    def week(self, number: int = 0) -> list[Day]:
        html = self.page(f"/journal-app/{self.user_id}/week.{number}")
        return parse_diary(html)

    def close(self) -> None:
        self.client.close()


# --------------------------------------------------------------------------
# Асинхронный клиент: несколько недель сразу
# --------------------------------------------------------------------------


async def weeks_async(
    cookies: dict[str, str],
    user_id: str = "u.20",
    weeks: int = 20,
    limit: int = 6,
) -> dict[int, list[Day]]:
    """Качает несколько недель параллельно.

    6 одновременных запросов дают ~2 с на весь год вместо 12 с.
    """
    semaphore = asyncio.Semaphore(limit)
    result: dict[int, list[Day]] = {}

    async with httpx.AsyncClient(
        base_url=BASE,
        headers=HEADERS,
        cookies=cookies,
        timeout=25,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=limit + 2),
    ) as client:

        async def one(number: int) -> None:
            async with semaphore:
                try:
                    response = await client.get(
                        f"/journal-app/{user_id}/week.{number}"
                    )
                except httpx.HTTPError:
                    return

                if response.status_code in (401, 403):
                    raise SessionExpired(f"HTTP {response.status_code}")

                if "/login" in str(response.url):
                    raise SessionExpired("редирект на вход")

                if _is_blocked(response.text):
                    raise PortalBlocked("ServicePipe")

                parsed = parse_diary(response.text)

                if parsed:
                    result[number] = parsed

        tasks = [one(number) for number in range(0, weeks + 1)]
        await asyncio.gather(*tasks)

    return result


# --------------------------------------------------------------------------
# Разбор дневника
# --------------------------------------------------------------------------


def _text(node, selectors: str) -> str:
    if node is None:
        return ""

    found = node.css_first(selectors)

    return found.text(strip=True) if found else ""


def parse_diary(html: str) -> list[Day]:
    tree = LexborHTMLParser(html)
    days: list[Day] = []

    for node in tree.css(".dnevnik-day"):
        header = node.css_first(
            ".dnevnik-day__title, .dnevnik-day__header, .js-dnevnik-day-header"
        )
        header_text = header.text(strip=True) if header else ""

        day = Day(date=_date_from(header_text), weekday=header_text)

        for position, lesson_node in enumerate(node.css(".dnevnik-lesson")):
            subject = _text(
                lesson_node,
                ".js-rt_licey-dnevnik-subject, .dnevnik-lesson__subject span",
            )

            if not subject:
                continue

            lesson = Lesson(
                lesson=position + 1,
                subject=subject,
                room=_text(lesson_node, ".dnevnik-lesson__room"),
                homework=_homework(lesson_node),
                marks=_marks(lesson_node),
            )

            start, end = _times(lesson_node)
            lesson.start_time = start
            lesson.end_time = end

            day.lessons.append(lesson)

        if day.lessons:
            days.append(day)

    return days


def _times(node) -> tuple[str, str]:
    raw = _text(node, ".dnevnik-lesson__time")
    found = re.findall(r"\d{1,2}[.:]\d{2}", raw)

    def clean(value: str) -> str:
        return value.replace(".", ":")

    start = clean(found[0]) if found else ""
    end = clean(found[1]) if len(found) > 1 else ""

    return start, end


def _homework(node) -> str:
    parts: list[str] = []

    for block in node.css(
        ".dnevnik-lesson__task, .dnevnik-lesson__hometask, "
        "[class*=homework], [class*=hometask], [class*=task-text]"
    ):
        text = block.text(strip=True)

        if text and text not in parts:
            parts.append(text)

    result = " ".join(parts)

    if result.lower() in {"без задания", "нет задания", "нет", "-", "—"}:
        return ""

    return result[:19000]


def _marks(node) -> list[str]:
    result: list[str] = []

    elements = node.css(".dnevnik-mark__value")

    if not elements:
        elements = node.css(".dnevnik-mark")

    for element in elements:
        attribute = (element.attributes.get("value") or "").strip()
        text = element.text(strip=True)

        value = attribute or text

        if "/" in text:
            value = text
        elif not attribute and text:
            value = text

        if _is_mark(value):
            result.append(value)

    return result


def _is_mark(value: str) -> bool:
    text = (value or "").strip()

    if not text:
        return False

    if re.fullmatch(r"[1-5]", text):
        return True

    if re.fullmatch(r"[1-5]\s*[/.,]\s*[1-5]", text):
        return True

    return text.lower() in {"н/а", "зачёт", "зачет", "не аттестован"}


def _date_from(text: str) -> str:
    found = re.search(r"(\d{1,2})[.\s]\s*(\d{1,2})", text or "")

    if not found:
        return ""

    return f"{int(found.group(1)):02d}.{int(found.group(2)):02d}"


# --------------------------------------------------------------------------
# Терминал
# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка доступа к дневнику")
    parser.add_argument("--user", default="u.20")
    parser.add_argument("--week", type=int, default=0)
    parser.add_argument("--cookie", required=True)
    parser.add_argument("--weeks", type=int, default=0,
                        help="сколько недель скачать параллельно")

    args = parser.parse_args()

    cookies = cookies_from_string(args.cookie)

    if args.weeks:
        import time

        started = time.perf_counter()
        data = asyncio.run(weeks_async(cookies, args.user, args.weeks))
        elapsed = time.perf_counter() - started

        total = sum(len(days) for days in data.values())

        print(f"недель: {len(data)} | дней: {total} | "
              f"время: {elapsed:.2f} с")

        return 0

    client = Eljur(cookies, args.user)

    try:
        days = client.week(args.week)
    except SessionExpired:
        print("Сессия протухла — нужны свежие cookies")
        return 2
    except PortalBlocked:
        print("Портал заблокировал запрос (ServicePipe)")
        return 4
    finally:
        client.close()

    print(json.dumps(
        [
            {
                "date": d.date,
                "weekday": d.weekday,
                "lessons": [lesson.__dict__ for lesson in d.lessons],
            }
            for d in days
        ],
        ensure_ascii=False,
        indent=2,
    ))

    return 0


if __name__ == "__main__":
    sys.exit(main())
