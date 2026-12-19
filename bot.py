"""Точка входа ChetaAgent.

Локально: start.bat (или python bot.py).
FadeHost: Start command = `python bot.py`, секреты — в Environment variables или /data/secrets.env.
Проверка без запуска polling: python bot.py --check.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from dataclasses import replace

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent

from app.ai import AIService
from app.commands import setup_admin_commands, setup_public_commands
from app.config import BASE_DIR, Config, ConfigError, load_config, seed_hosted_db
from app.db import Database
from app.handlers import admin, common, fallback, payments, shop
from app.middlewares import AccessMiddleware
from app.proxy import detect_local_proxy_url
from app.ui import answer_callback

logger = logging.getLogger("chetaagent")

# Настройки под FadeHost Free (256 МБ RAM, 0.25 vCPU, 1 ГБ трафика в сутки):
# - long polling 30 с: один запрос getUpdates раз в ~30 с вместо раза в 10 с;
# - максимум 4 апдейта одновременно: без неограниченного роста числа задач;
# - пул HTTP-соединений 10 вместо 100: меньше сокетов и памяти.
POLLING_TIMEOUT_SECONDS = 30
POLLING_CONCURRENCY_LIMIT = 4
HTTP_CONNECTION_LIMIT = 10


def setup_logging() -> None:
    """Логи без «шума»: INFO для приложения, WARNING для aiogram/aiohttp.

    Уровень приложения можно изменить переменной окружения LOG_LEVEL
    (INFO по умолчанию; WARNING — ещё меньше логов и нагрузки на диск).
    aiogram пишет INFO на каждый апдейт, поэтому по умолчанию это отключено.
    """
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%d.%m.%Y %H:%M:%S",
    )
    noisy_level = logging.WARNING if level > logging.DEBUG else level
    for name in (
        "aiogram",
        "aiogram.event",
        "aiogram.dispatcher",
        "aiohttp",
        "aiohttp.access",
        "asyncio",
    ):
        logging.getLogger(name).setLevel(noisy_level)


def build_dispatcher(
    config: Config, db: Database, *, ai: AIService | None = None
) -> Dispatcher:
    """Собрать диспетчер. Используется и в тестах."""
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher["config"] = config
    dispatcher["db"] = db
    dispatcher["ai"] = ai if ai is not None else AIService(config, db)

    access = AccessMiddleware(db, config)
    dispatcher.message.outer_middleware(access)
    dispatcher.callback_query.outer_middleware(access)

    # Порядок важен: fallback с catch-all обработчиками подключается последним.
    dispatcher.include_router(common.create_router())
    dispatcher.include_router(shop.create_router())
    dispatcher.include_router(payments.create_router())
    dispatcher.include_router(admin.create_router())
    dispatcher.include_router(fallback.create_router())

    @dispatcher.errors()
    async def on_error(event: ErrorEvent) -> bool:
        exc = event.exception
        logger.error(
            "Необработанная ошибка при обработке апдейта",
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        update = event.update
        try:
            if update.message is not None and update.message.chat.type == "private":
                await update.message.answer("⚠️ Временная ошибка. Попробуйте ещё раз позже.")
            elif update.callback_query is not None:
                await answer_callback(
                    update.callback_query,
                    "⚠️ Временная ошибка. Попробуйте позже.",
                    show_alert=True,
                )
        except TelegramAPIError:
            pass
        return True

    return dispatcher


class PollingUnavailableError(RuntimeError):
    """Polling нельзя запустить: тот же токен уже используется или включён webhook."""


async def ensure_polling_available(bot: Bot) -> None:
    """Пробный getUpdates без подтверждения апдейтов.

    aiogram при 409 Conflict внутри polling бесконечно повторяет запросы, поэтому
    проверяем доступ заранее и сразу показываем понятную ошибку.
    """
    try:
        await bot.get_updates(timeout=0, limit=1)
    except TelegramConflictError:
        raise PollingUnavailableError(
            "С этим токеном уже работает другой экземпляр бота (или у бота включён webhook). "
            "Остановите другую копию (например, на FadeHost), при необходимости удалите webhook "
            "и запустите бота снова."
        ) from None


async def verify_telegram_identity(bot: Bot, config: Config) -> Config:
    """Сверить бота из настроек с getMe и вернуть конфиг с актуальными ID/username.

    Если BOT_ID/BOT_USERNAME заданы — они должны совпадать с токеном (защита от
    запуска не того бота). Если не заданы — подставляются из getMe.
    """
    me = await bot.get_me()
    actual_username = me.username or ""
    if config.bot_id and int(me.id) != config.bot_id:
        raise ConfigError(
            f"BOT_ID={config.bot_id} не совпадает с ID бота из токена ({me.id}). "
            "Проверьте BOT_ID и BOT_TOKEN в секретах."
        )
    if config.bot_username and actual_username.lower() != config.bot_username.lower():
        raise ConfigError(
            f"BOT_USERNAME={config.bot_username} не совпадает с @{actual_username} "
            "из токена. Проверьте BOT_USERNAME и BOT_TOKEN в секретах."
        )
    if not actual_username:
        raise ConfigError(
            "У бота из токена не задан username. Задайте его в @BotFather и перевыпустите токен."
        )
    resolved = replace(
        config, bot_id=int(me.id), bot_username=actual_username
    )
    logger.info(
        "Подключение к Telegram подтверждено: @%s (ID %s)", actual_username, me.id
    )
    return resolved


async def run(check_only: bool = False) -> int:
    config = load_config()
    setup_logging()
    logger.info(
        "Каталог приложения: %s (Python %s)",
        BASE_DIR,
        sys.version.split()[0],
    )
    if config.secrets_files:
        logger.info(
            "Секреты загружены из файла: %s",
            ", ".join(str(path) for path in config.secrets_files),
        )
    else:
        logger.info("Секреты загружены из переменных окружения.")
    if seed_hosted_db(config):
        logger.info(
            "Локальная база data/bot.db перенесена в постоянное хранилище: %s",
            config.db_path,
        )
    logger.info("База данных: %s", config.db_path)
    try:
        db = Database(config.db_path)
    except (OSError, sqlite3.Error) as exc:
        print(
            f"\n[Ошибка базы данных] Не удалось открыть {config.db_path}: "
            f"{type(exc).__name__}. Проверьте права на запись каталога.\n",
            file=sys.stderr,
        )
        return 7

    proxy_url = detect_local_proxy_url()
    if proxy_url:
        session = AiohttpSession(proxy=proxy_url, limit=HTTP_CONNECTION_LIMIT)
        logger.info("Для подключения к Telegram используется прокси из настроек среды.")
    else:
        session = AiohttpSession(limit=HTTP_CONNECTION_LIMIT)
    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )
    try:
        config = await verify_telegram_identity(bot, config)
        ai_service = AIService(config, db)
        if ai_service.enabled:
            logger.info(
                "ИИ-помощник включён: модель %s, база знаний содержит %s символов.",
                config.ai_model,
                ai_service.knowledge_length,
            )
        else:
            logger.info(
                "AI_API_KEY не задан: ИИ-помощник работает в офлайн-режиме "
                "(правила + товары из БД)."
            )

        if check_only:
            await ai_service.close()
            logger.info("Проверка пройдена. Режим --check: polling не запускался.")
            return 0

        await setup_public_commands(bot)
        await setup_admin_commands(bot, config)

        await ensure_polling_available(bot)

        dispatcher = build_dispatcher(config, db, ai=ai_service)
        logger.info("Бот ChetaAgent запущен. Админ-панель: /admin (только для администратора).")
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            polling_timeout=POLLING_TIMEOUT_SECONDS,
            # Обрабатываем апдейты ограниченным числом задач: ниже пиковая память и CPU.
            handle_as_tasks=True,
            tasks_concurrency_limit=POLLING_CONCURRENCY_LIMIT,
            # Сессию закроет наш finally (одно закрытие вместо двух).
            close_bot_session=False,
        )
        return 0
    finally:
        await bot.session.close()
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ChetaAgent — Telegram-бот с витриной, оплатой Stars и админ-панелью."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Проверить секреты, базу и подключение к Telegram, не запуская polling.",
    )
    args = parser.parse_args()

    try:
        return asyncio.run(run(check_only=args.check))
    except ConfigError as exc:
        print(f"\n[Ошибка конфигурации] {exc}\n", file=sys.stderr)
        return 2
    except TelegramUnauthorizedError:
        print(
            "\n[Ошибка Telegram] Токен не принят. Перевыпустите токен в @BotFather "
            "и обновите BOT_TOKEN в секретах.\n",
            file=sys.stderr,
        )
        return 3
    except PollingUnavailableError as exc:
        print(f"\n[Ошибка запуска] {exc}\n", file=sys.stderr)
        return 4
    except TelegramConflictError:
        print(
            "\n[Ошибка Telegram] С этим токеном уже работает другой экземпляр бота. "
            "Остановите его (например, копию на FadeHost) и запустите бота снова.\n",
            file=sys.stderr,
        )
        return 4
    except TelegramNetworkError as exc:
        print(
            f"\n[Сетевая ошибка] Не удалось связаться с Telegram ({type(exc).__name__}). "
            "Проверьте интернет и попробуйте снова.\n",
            file=sys.stderr,
        )
        return 5
    except TelegramAPIError as exc:
        print(f"\n[Ошибка Telegram API] {type(exc).__name__}: {exc}\n", file=sys.stderr)
        return 6
    except KeyboardInterrupt:
        print("\nБот остановлен.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
