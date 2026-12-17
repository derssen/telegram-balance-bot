import html
import logging

from aiogram import Bot
from aiogram.types import BufferedInputFile
from sqlalchemy import update

from config import SETTINGS
from db.models import Service
from handlers.balance import get_balance_report_text
from services.apify_export import ApifyResult, fetch_apify_balances
from services.monitor import apply_apify_result, check_api_services, safe_send

logger = logging.getLogger(__name__)


async def check_all_balances(bot: Bot, session_factory):
    """Каждые 4 часа: Zadarma, DIDWW, Make по API."""
    logger.info("🔍 Проверка балансов по API...")
    try:
        async with session_factory() as session:
            await check_api_services(bot, session)
    except Exception as e:
        logger.exception(f"Ошибка проверки API-балансов: {e}")


async def check_apify_balances(bot: Bot, session_factory) -> ApifyResult:
    """Запуск Apify и обработка балансов Callii, Wazzup, Streamtele (без отчёта)."""
    logger.info("🔍 Проверка балансов через Apify...")
    result = await fetch_apify_balances()
    try:
        async with session_factory() as session:
            await apply_apify_result(bot, session, result)
    except Exception as e:
        logger.exception(f"Ошибка обработки результата Apify: {e}")
    return result


async def send_morning_report(bot: Bot, session_factory):
    """
    Утренний отчёт: Apify (один запуск) + API, затем один текст по всем сервисам,
    затем скриншоты по SCREENSHOT_MODE.
    """
    logger.info("🌅 Утренний отчёт...")
    result = await check_apify_balances(bot, session_factory)
    await check_all_balances(bot, session_factory)

    try:
        async with session_factory() as session:
            text = await get_balance_report_text(session)
    except Exception as e:
        logger.exception(f"Ошибка формирования отчёта: {e}")
        text = f"⚠️ Не удалось сформировать отчёт: {html.escape(str(e))}"

    if await safe_send(bot, text):
        # Отметка «чтение восстановлено» показана — убираем её
        try:
            async with session_factory() as session:
                await session.execute(update(Service).values(read_recovered_at=None))
                await session.commit()
        except Exception as e:
            logger.error(f"Не удалось сбросить отметки восстановления: {e}")

    await send_screenshots(bot, result)
    logger.info("✅ Утренний отчёт отправлен.")


async def send_screenshots(bot: Bot, result: ApifyResult, mode: str = None):
    mode = mode or SETTINGS.SCREENSHOT_MODE
    if mode == 'never':
        return
    for data in result.services.values():
        try:
            if data.screenshot and (mode == 'always' or not data.ok):
                caption = f"📸 {html.escape(data.label)}"
                if not data.ok:
                    caption += ": число не прочитано, проверьте по скриншоту"
                await bot.send_photo(
                    SETTINGS.TARGET_CHAT_ID,
                    photo=BufferedInputFile(bytes(data.screenshot), filename=f"{data.key}.png"),
                    caption=caption,
                )
            elif not data.screenshot and data.debug_screenshot:
                await bot.send_photo(
                    SETTINGS.TARGET_CHAT_ID,
                    photo=BufferedInputFile(bytes(data.debug_screenshot), filename=f"{data.key}_fail.png"),
                    caption=f"⚠️ {html.escape(data.label)}: ошибка входа, снимок экрана в момент сбоя",
                )
        except Exception as e:
            logger.error(f"Не удалось отправить скриншот {data.label}: {e}")
