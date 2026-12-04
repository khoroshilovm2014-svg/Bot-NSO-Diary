"""Telegram-бот: принимает deep link, привязывает Telegram к запросу входа
и открывает мини-приложение с кнопкой «Получить код».

Перед выдачей кода проверяется подписка на канал проекта.
"""

from __future__ import annotations

import asyncio

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from channel import check_subscription, channel_link, forget
from config import Settings

WELCOME = (
    "<b>NSO Diary</b>\n\n"
    "Код для входа выдаётся только по ссылке с сайта — так дневник "
    "защищён от посторонних.\n\n"
    "<b>Как войти:</b>\n"
    "1. Откройте сайт дневника.\n"
    "2. Введите логин и пароль.\n"
    "3. Нажмите «Открыть Telegram» — я пришлю кнопку с кодом.\n"
    "4. Введите код на сайте.\n\n"
    "Кнопка «Получить код» ниже работает только тогда, когда вы "
    "пришли по ссылке с сайта."
)

NEED_SUBSCRIBE = (
    "<b>Сначала подписка на канал</b>\n\n"
    "Чтобы войти в NSO Diary, подпишитесь на наш канал — там новости "
    "проекта и важные объявления.\n\n"
    "1. Нажмите «Подписаться».\n"
    "2. Вернитесь сюда и нажмите «Я подписался»."
)


def site_keyboard(url: str, support_url: str = "") -> InlineKeyboardMarkup:
    """Кнопки: сайт + поддержка разработчику."""
    rows = [[InlineKeyboardButton(text="Открыть сайт дневника", url=url)]]

    if support_url:
        rows.append([InlineKeyboardButton(text="💬 Поддержка", url=support_url)])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def webapp_keyboard(
    url: str,
    text: str = "Получить код",
    support_url: str = "",
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))]]

    if support_url:
        rows.append([InlineKeyboardButton(text="💬 Поддержка", url=support_url)])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def app_keyboard(settings: Settings) -> InlineKeyboardMarkup:
    """Всё приложение внутри бота: дневник, оценки, чаты, профиль."""
    site = settings.site_origin.rstrip("/")

    rows = [
        [
            InlineKeyboardButton(text="📘 Дневник", url=site + "/diary.html"),
            InlineKeyboardButton(text="📊 Оценки", url=site + "/marks.html"),
        ],
        [
            InlineKeyboardButton(text="💬 Чаты", url=site + "/chat.html"),
            InlineKeyboardButton(text="👤 Профиль", url=site + "/profile.html"),
        ],
        [
            InlineKeyboardButton(text="🔄 Обновить дневник", url=site + "/sync.html"),
            InlineKeyboardButton(text="🛠 Помощь", url=site + "/support.html"),
        ],
        [
            InlineKeyboardButton(text="👥 Команда", url=site + "/team.html"),
            InlineKeyboardButton(text="🚀 Вступить", url=site + "/team-apply.html"),
        ],
        [
            InlineKeyboardButton(
                text="🔐 Политика конфиденциальности",
                url=site + "/privacy.html",
            ),
        ],
    ]

    if settings.support_contact:
        rows.append([
            InlineKeyboardButton(
                text="✈️ Написать разработчику",
                url=settings.support_contact,
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def support_keyboard(support_url: str) -> InlineKeyboardMarkup:
    """Кнопка связи с разработчиком — для команды /support."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text="✈️ Написать разработчику",
                url=support_url,
            )],
        ]
    )


def subscribe_keyboard(settings: Settings, request_id: str) -> InlineKeyboardMarkup:
    """Подписка и повторная проверка."""
    link = channel_link(settings.channel_id, settings.channel_url)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📣 Подписаться на канал", url=link)],
            [
                InlineKeyboardButton(
                    text="✅ Я подписался",
                    callback_data=f"sub:{request_id}",
                )
            ],
        ]
    )


def build_router(settings: Settings, store) -> Router:
    router = Router(name="nso-diary")

    def subscribed(telegram_id: int | None) -> bool | None:
        """Проверяет подписку, если она вообще требуется."""
        if not settings.require_subscription:
            return True

        return check_subscription(
            telegram_id,
            settings.bot_token,
            settings.channel_id,
        )

    @router.message(CommandStart())
    async def on_start(message: Message, command: CommandObject) -> None:
        payload = (command.args or "").strip()

        if payload.startswith("auth_"):
            request_id = payload[len("auth_"):]
            request = store.get_auth_request(request_id) if store else None

            if not request:
                await message.answer(
                    "Ссылка для входа не найдена или устарела.\n"
                    "Вернитесь на сайт и начните вход заново."
                )
                return

            user_id = message.from_user.id if message.from_user else None

            if user_id and store:
                store.update_auth_request(request_id, telegram_id=user_id)

            # --- подписка -------------------------------------------------
            state = subscribed(user_id)

            if state is False:
                await message.answer(
                    NEED_SUBSCRIBE,
                    reply_markup=subscribe_keyboard(settings, request_id),
                )
                return

            await message.answer(
                "Подтверждаем вход в <b>NSO Diary</b>.\n\n"
                "Нажмите кнопку ниже — откроется мини-приложение, "
                "в нём будет код для сайта.",
                reply_markup=webapp_keyboard(
                f"{settings.webapp_url}?req={request_id}",
                support_url=settings.support_contact,
            ),
            )
            return

        # Бот открыт без ссылки на вход: мини-приложение не сможет выдать код,
        # поэтому ведём человека на сайт, а не в пустое окно.
        await message.answer(
            WELCOME + "\n\n<b>Что открыть?</b>",
            reply_markup=app_keyboard(settings),
        )

    @router.callback_query(F.data.startswith("sub:"))
    async def on_sub_check(callback: CallbackQuery) -> None:
        request_id = (callback.data or "").split(":", 1)[-1]
        user_id = callback.from_user.id if callback.from_user else None

        # Сбрасываем кэш: человек мог только что подписаться.
        forget(user_id)

        request = store.get_auth_request(request_id) if store else None

        if not request:
            await callback.answer("Ссылка устарела. Начните вход заново.", show_alert=True)
            return

        state = subscribed(user_id)

        if state is False:
            await callback.answer(
                "Подписка не найдена. Подпишитесь на канал и попробуйте снова.",
                show_alert=True,
            )
            return

        await callback.answer("Подписка подтверждена")

        if callback.message:
            await callback.message.edit_text(
                "Подтверждаем вход в <b>NSO Diary</b>.\n\n"
                "Нажмите кнопку ниже — откроется мини-приложение, "
                "в нём будет код для сайта.",
                reply_markup=webapp_keyboard(
                f"{settings.webapp_url}?req={request_id}",
                support_url=settings.support_contact,
            ),
            )

    @router.message(Command("app", "menu", "everything"))
    async def on_app(message: Message) -> None:
        """Все разделы приложения одним меню."""
        await message.answer(
            "<b>NSO Diary</b>\n\n"
            "Всё приложение — в одном меню. Выберите раздел:\n\n"
            "📘 дневник · 📊 оценки · 💬 чаты · 👤 профиль · 🛠 помощь",
            reply_markup=app_keyboard(settings),
        )

    @router.message(Command("privacy", "policy"))
    async def on_privacy(message: Message) -> None:
        site = settings.site_origin.rstrip("/")

        await message.answer(
            "<b>Политика конфиденциальности</b>\n\n"
            "Проект обрабатывает только имя, класс, оценки и сообщения — "
            "чтобы показать вам ваш дневник. Данные не продаются и "
            "не передаются третьим лицам.\n\n"
            "Подробно: " + site + "/privacy.html",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔐 Открыть политику",
                            url=site + "/privacy.html",
                        )
                    ],
                ]
            ),
        )

    @router.message(Command("team"))
    async def on_team(message: Message) -> None:
        site = settings.site_origin.rstrip("/")

        await message.answer(
            "<b>Команда NSO Diary</b>\n\n"
            "Проект делают ученики. Нужны разработчики, дизайнеры, "
            "тестировщики и авторы текстов. Опыт не обязателен.\n\n"
            "Заполнить заявку — одна минута.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🚀 Оставить заявку",
                            url=site + "/team-apply.html",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="👥 Познакомиться с командой",
                            url=site + "/team.html",
                        )
                    ],
                ]
            ),
        )

    @router.message(Command("support"))
    async def on_support(message: Message) -> None:
        """Прямая связь с разработчиком — @mixan2907."""
        await message.answer(
            "<b>Поддержка</b>\n\n"
            "Проблема со входом, закладкой или оценками?\n"
            "Напишите мне лично — отвечу в тот же день.",
            reply_markup=support_keyboard(settings.support_contact),
        )

    @router.message(Command("code", "start_app", "app"))
    async def on_code(message: Message) -> None:
        await message.answer(
            "Чтобы получить код, начните вход на сайте: там нажмите "
            "«Открыть Telegram» — я пришлю ссылку с нужными данными.",
            reply_markup=site_keyboard(settings.site_origin, settings.support_contact),
        )

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await message.answer(WELCOME, reply_markup=site_keyboard(settings.site_origin, settings.support_contact))

    @router.message()
    async def on_any(message: Message) -> None:
        await message.answer(
            "Я не понимаю команду. Вот всё приложение — выберите раздел:",
            reply_markup=app_keyboard(settings),
        )

    return router


def build_bot(settings: Settings, store) -> tuple[Bot, Dispatcher]:
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(settings, store))
    return bot, dispatcher


async def setup_bot(bot: Bot, settings: Settings) -> None:
    """Постоянная кнопка меню в чате — быстрый доступ к дневнику."""
    try:
        await asyncio.wait_for(
            bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Дневник",
                    web_app=WebAppInfo(url=settings.webapp_url),
                )
            ),
            timeout=10,
        )
    except Exception:  # noqa: BLE001 — кнопка не критична для работы
        pass
