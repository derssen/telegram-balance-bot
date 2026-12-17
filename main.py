import asyncio
import logging
from datetime import datetime  # <--- Добавлено
from typing import Callable, Awaitable, Dict, Any

from aiogram import Bot, Dispatcher, types, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import TelegramObject

from config import SETTINGS
from db.models import init_db, initialize_services
# Импортируем новую функцию deduct_daily_balances
from scheduler.jobs import check_all_balances, deduct_daily_balances, send_morning_report
from apscheduler.schedulers.asyncio import AsyncIOScheduler # <--- NEW
from handlers import callii as callii_handlers
from handlers import balance as balance_handlers
from handlers import wazzup as wazzup_handlers

# Logging configuration
logging.basicConfig(
    level=logging.INFO, 
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s'
)
logger = logging.getLogger(__name__)

# --- Middlewares ---

class TargetChatFilter(BaseMiddleware):
    """
    Security middleware: Only allows interactions from the specific TARGET_CHAT_ID.
    """
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        chat_id = None
        
        # Determine chat ID based on event type
        if hasattr(event, 'chat') and event.chat:
            chat_id = event.chat.id
        elif isinstance(event, types.CallbackQuery) and event.message:
            chat_id = event.message.chat.id
        
        if chat_id != SETTINGS.TARGET_CHAT_ID:
            # Silent ignore for security
            return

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

# --- Scheduler ---

async def scheduler_loop(bot: Bot, session_factory):
    """
    Background loop for scheduled tasks.
    """
    API_CHECK_INTERVAL = 3600
    PLANNED_ALERT_CHECK_INTERVAL = 600
    
    # Variable to track if we already deducted balance today
    last_deduction_date = None

    while True:
        try:
            # Используем время сервера (без TIMEZONE)
            now = datetime.now()
            
            # --- 1. Daily Deduction Logic (Runs once per day when date changes) ---
            if last_deduction_date != now.date():
                async with session_factory() as session:
                    await deduct_daily_balances(session)
                last_deduction_date = now.date()
                logger.info("Daily balances deducted.")

            # --- 2. Existing Tasks ---
            async with session_factory() as session:
                await check_api_balances(bot, session)
            
            await asyncio.sleep(60) 
            
            async with session_factory() as session:
                await check_planned_alerts(bot, session)
                
            await asyncio.sleep(PLANNED_ALERT_CHECK_INTERVAL)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Scheduler error: {e}", exc_info=True)
            await asyncio.sleep(60)

async def main():
    # 1. Init DB
    session_factory = await init_db(SETTINGS.DATABASE_URL)
    # Мы передаем саму фабрику, функция сама откроет сессию внутри себя
    await initialize_services(session_factory)

    # 2. Init Bot
    bot = Bot(token=SETTINGS.BOT_TOKEN, default=DefaultBotProperties(parse_mode="Markdown"))
    dp = Dispatcher(storage=MemoryStorage())
    
    # 3. Middleware
    db_middleware = DBSessionMiddleware(session_factory)
    dp.update.middleware(db_middleware)
    
    # 4. Routers
    dp.include_router(balance_handlers.router)
    dp.include_router(callii_handlers.router)
    dp.include_router(wazzup_handlers.router)

    @dp.message(Command("start"))
    async def command_start_handler(message: types.Message) -> None:
        await message.answer("👋 **Система мониторинга активна.**")

    # 5. SCHEDULER (Настройка расписания)
    scheduler = AsyncIOScheduler(timezone="Asia/Makassar") # Используйте ваш часовой пояс из конфига

    # Каждое утро в 10:00 - Большой отчет
    scheduler.add_job(
        send_morning_report, 
        'cron', 
        hour=10, 
        minute=0, 
        args=[bot, session_factory]
    )

    # Каждые 4 часа - проверка балансов
    scheduler.add_job(
        check_all_balances,  # <--- ИЗМЕНЕНО НАЗВАНИЕ
        'interval',
        hours=4,
        args=[bot, session_factory] # <--- Передаем session_factory
    )

    # Раз в сутки (ночью) - списание дневных расходов
    scheduler.add_job(
        deduct_daily_balances,
        'cron',
        hour=0,
        minute=5,
        args=[session_factory]
    )

    scheduler.start()
    logger.info("Scheduler started. Jobs scheduled.")

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")