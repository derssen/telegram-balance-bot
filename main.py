import asyncio
import logging
from typing import Callable, Awaitable, Dict, Any

from aiogram import Bot, Dispatcher, types, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import TelegramObject
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import SETTINGS
from db.models import init_db, initialize_services
from scheduler.jobs import check_all_balances, check_apify_balances, send_morning_report
from handlers import balance as balance_handlers
from handlers import streamtele as streamtele_handlers

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s'
)
logger = logging.getLogger(__name__)

# --- Middlewares ---

class TargetChatFilter(BaseMiddleware):
    """
    Пропускает только сообщения и нажатия кнопок из TARGET_CHAT_ID.
    Подключается на dp.message и dp.callback_query (у Update нет поля chat).
    """
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        chat_id = None

        if isinstance(event, types.CallbackQuery):
            if event.message:
                chat_id = event.message.chat.id
        elif getattr(event, 'chat', None):
            chat_id = event.chat.id

        if chat_id != SETTINGS.TARGET_CHAT_ID:
            # Молча игнорируем чужие чаты
            return None

        return await handler(event, data)


class DBSessionMiddleware(BaseMiddleware):
    """
    Dependency Injection middleware: Provides a database session to handlers.
    """
    def __init__(self, session_factory):
        super().__init__()
        self.session_factory = session_factory

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        async with self.session_factory() as session:
            data["session"] = session
            return await handler(event, data)


async def command_start_handler(message: types.Message) -> None:
    await message.answer("👋 <b>Система мониторинга активна.</b>")


def setup_dispatcher(session_factory) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp["session_factory"] = session_factory  # для фоновых задач из обработчиков

    chat_filter = TargetChatFilter()
    dp.message.outer_middleware(chat_filter)
    dp.callback_query.outer_middleware(chat_filter)
    dp.update.middleware(DBSessionMiddleware(session_factory))

    dp.include_router(balance_handlers.router)
    dp.include_router(streamtele_handlers.router)
    dp.message.register(command_start_handler, Command("start"))
    return dp


def setup_scheduler(bot: Bot, session_factory) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="Asia/Makassar")
    common = dict(args=[bot, session_factory], coalesce=True, max_instances=1, misfire_grace_time=600)

    # Утренний отчёт: сам запускает Apify, поэтому в этот час отдельной проверки Apify нет
    scheduler.add_job(send_morning_report, 'cron', hour=SETTINGS.MORNING_REPORT_HOUR, minute=0,
                      id='morning_report', **common)

    apify_hours = [h for h in SETTINGS.APIFY_CHECK_HOURS if h != SETTINGS.MORNING_REPORT_HOUR]
    if apify_hours:
        scheduler.add_job(check_apify_balances, 'cron', hour=",".join(map(str, apify_hours)), minute=0,
                          id='apify_check', **common)

    # Zadarma, DIDWW, Make по API — каждые 4 часа
    scheduler.add_job(check_all_balances, 'interval', hours=4, id='api_check', **common)
    return scheduler


async def main():
    # 1. Init DB
    session_factory = await init_db(SETTINGS.DATABASE_URL)
    await initialize_services(session_factory)

    # 2. Init Bot
    bot = Bot(token=SETTINGS.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = setup_dispatcher(session_factory)

    # 3. Scheduler
    scheduler = setup_scheduler(bot, session_factory)
    scheduler.start()
    for job in scheduler.get_jobs():
        logger.info(f"Задача {job.id}: {job.trigger}")

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
