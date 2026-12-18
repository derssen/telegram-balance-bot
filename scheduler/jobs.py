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
from services import streamtele_pay

# Оповещение о низком балансе этих сервисов отправляется после проверки отдельно (со ссылкой на оплату)
DEFERRED_LOW_ALERTS = frozenset({streamtele_pay.SERVICE_NAME})

logger = logging.getLogger(__name__)


async def check_all_balances(bot: Bot, session_factory):
    """Каждые 4 часа: Zadarma, DIDWW, Make по API."""
    logger.info("🔍 Проверка балансов по API...")
    try:
        async with session_factory() as session:
            await check_api_services(bot, session)
    except Exception as e:
        logger.exception(f"Ошибка проверки API-балансов: {e}")


async def _apify_check(bot: Bot, session_factory):
    """Запуск Apify и обработка балансов. Возвращает (результат, отложенные оповещения)."""
    logger.info("🔍 Проверка балансов через Apify...")
    result = await fetch_apify_balances()
    deferred = []
    try:
        async with session_factory() as session:
            deferred = await apply_apify_result(bot, session, result, DEFERRED_LOW_ALERTS)
    except Exception as e:
        logger.exception(f"Ошибка обработки результата Apify: {e}")
    return result, deferred


async def send_deferred_alerts(bot: Bot, session_factory, deferred: list) -> None:
    """Вызывается после завершения обычной проверки (блокировка Apify уже свободна)."""
    if streamtele_pay.SERVICE_NAME in deferred:
        try:
            await streamtele_pay.send_low_balance_alert(bot, session_factory)
        except Exception as e:
            logger.exception(f"Ошибка оповещения Streamtele: {e}")


async def check_apify_balances(bot: Bot, session_factory) -> ApifyResult:
    """Проверка через Apify (без отчёта): Callii, Wazzup, Streamtele, Didlogic."""
    result, deferred = await _apify_check(bot, session_factory)
    await send_deferred_alerts(bot, session_factory, deferred)
    return result


async def send_morning_report(bot: Bot, session_factory):
    """
    Утренний отчёт: Apify (один запуск) + API, затем один текст по всем сервисам,
    затем скриншоты по SCREENSHOT_MODE.
    """
    logger.info("🌅 Утренний отчёт...")
    result, deferred = await _apify_check(bot, session_factory)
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
    # Ссылка на оплату — только при новом пересечении порога и уже после отчёта
    await send_deferred_alerts(bot, session_factory, deferred)


async def send_screenshots(bot: Bot, result: ApifyResult, mode: str = None):
    mode = mode or SETTINGS.SCREENSHOT_MODE
    if mode == 'never':
        return
    for data in result.services.values():
        if data.key in SETTINGS.DISABLED_SERVICES:
            continue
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
