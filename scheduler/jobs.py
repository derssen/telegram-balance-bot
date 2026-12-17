from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from db.models import Service, TIMEZONE
from services.api_clients import API_CLIENTS, MakeClient
from config import SETTINGS
from datetime import datetime, timedelta
from handlers.balance import get_balance_report_text
from services.apify_export import run_visual_report
import logging
import calendar
import dateutil.parser 

logger = logging.getLogger(__name__)

# Индивидуальные пороги для уведомлений
THRESHOLDS = {
    'USD': 10.0,    # $10
    'EUR': 10.0,    # €10
    'RUB': 600.0,   # 600 рублей (хватит на 1.5 дня Wazzup)
    'UAH': 300.0,   # 300 гривен
    'Ops': 2000.0,  # 2000 операций Make
}

def config_currency_sign(code):
    signs = {'USD': '$', 'EUR': '€', 'RUB': '₽', 'UAH': '₴', 'Ops': '⚡'}
    return signs.get(code, '$')

async def check_all_balances(bot: Bot, session_factory):
    """
    Проверяет балансы ВСЕХ сервисов (и API, и расчетных).
    """
    logger.info("🔍 Запуск проверки балансов...")
    target_chat_id = SETTINGS.TARGET_CHAT_ID

    async with session_factory() as session:
        # 1. Берем ВСЕ сервисы из базы
        stmt = select(Service)
        result = await session.execute(stmt)
        services = result.scalars().all()

        for service in services:
            # --- ЭТАП 1: Обновление баланса (если есть API) ---
            if service.name in API_CLIENTS:
                if not SETTINGS.API_SERVICE_STATUSES.get(service.name, True):
                    continue
                
                client = API_CLIENTS[service.name]
                try:
                    current_balance = await client.get_balance()
                    if current_balance is not None:
                        # Логика для Make (сброс лимитов)
                        if service.name == 'Make' and isinstance(client, MakeClient):
                            details = client.cached_details
                            if details and details.get('reset_at'):
                                # Обновляем дату сброса в БД
                                try:
                                    reset_dt = dateutil.parser.isoparse(details['reset_at'])
                                except (ValueError, AttributeError):
                                    # Fallback simple parsing if dateutil fails or format differs
                                    try:
                                        reset_dt = datetime.strptime(details['reset_at'], "%Y-%m-%dT%H:%M:%S.%fZ")
                                    except ValueError:
                                        reset_dt = datetime.strptime(details['reset_at'], "%Y-%m-%dT%H:%M:%SZ")
                                
                                # Convert to local timezone aware
                                if reset_dt.tzinfo is None:
                                    # If naive, assume UTC then convert (or handle as per your needs)
                                    # Usually API returns UTC.
                                    import pytz
                                    reset_dt = pytz.utc.localize(reset_dt)
                                
                                reset_dt_local = reset_dt.astimezone(TIMEZONE)
                                service.next_monthly_alert = reset_dt_local
                        
                        service.last_balance = current_balance
                    else:
                        logger.warning(f"Не удалось получить баланс API для {service.name}")
                except Exception as e:
                    logger.error(f"Ошибка обновления API {service.name}: {e}")

            # --- ЭТАП 2: Проверка на низкий баланс ---
            # Определяем порог для текущей валюты сервиса
            threshold = THRESHOLDS.get(service.currency, SETTINGS.LOW_BALANCE_THRESHOLD)
            
            # Пропускаем сервисы без баланса (например, чистые подписки без счета)
            if service.last_balance is None:
                continue

            if service.last_balance < threshold:
                if not service.low_balance_alert_sent:
                    # Шлем алерт!
                    sym = config_currency_sign(service.currency)
                    
                    # Формируем клавиатуру если это сервисы с ручной оплатой
                    keyboard = None
                    if service.name == 'Callii':
                        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Оплатил", callback_data="callii_paid")]])
                    elif service.name == 'Wazzup24 Баланс номера':
                        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пополнено", callback_data="wazzup_paid")]])
                    
                    await bot.send_message(
                        target_chat_id, 
                        f"⚠️ **ВНИМАНИЕ: Низкий баланс!**\n\n"
                        f"Сервис: **{service.name}**\n"
                        f"Текущий остаток: `{sym}{service.last_balance:.2f}`\n"
                        f"Порог: {threshold}",
                        reply_markup=keyboard
                    )
                    service.low_balance_alert_sent = True
                    logger.warning(f"Sent alert for {service.name}")
            else:
                # Если баланс пополнили - сбрасываем флаг
                if service.low_balance_alert_sent:
                    service.low_balance_alert_sent = False
                    logger.info(f"Reset alert for {service.name}")

            # --- ЭТАП 3: Проверка плановых дат (Подписки) ---
            await check_subscription_alert(bot, session, service, target_chat_id)
        
        await session.commit()

async def check_subscription_alert(bot, session, service, target_chat_id):
    """Проверка дат ежемесячных платежей"""
    if not service.next_monthly_alert:
        return

    alert_dt = service.next_monthly_alert
    if alert_dt.tzinfo is None:
        alert_dt = TIMEZONE.localize(alert_dt)
    
    now = datetime.now(TIMEZONE)
    
    # Если дата подошла (за 24 часа)
    if 0 <= (alert_dt - now).total_seconds() <= 86400:
        # Проверяем, не отправляли ли уже сегодня
        if not _was_alerted_recently(service.last_alert_at, hours=20):
            currency_sign = config_currency_sign(service.currency)
            fee = service.monthly_fee or 0.0
            
            await bot.send_message(
                target_chat_id, 
                f"📅 **Напоминание о подписке**\n\n"
                f"Сервис: **{service.name}**\n"
                f"Завтра списание: `{currency_sign}{fee:.2f}`\n"
                f"Дата: {alert_dt.strftime('%Y-%m-%d')}"
            )
            service.last_alert_at = now
            
            # Авто-продление даты следующего алерта
            # Только если это не Make (там дата из API)
            if service.name != 'Make':
                if (alert_dt - now).total_seconds() <= 3600: # Если наступил момент икс
                     # Определяем target_day для разных сервисов
                     target_day = 1
                     if service.name == 'Streamtele' or service.name == 'Wazzup24 Подписка':
                         target_day = 11
                     elif service.name == 'DIDWW':
                         target_day = 20
                     
                     service.next_monthly_alert = _next_monthly_datetime(alert_dt, target_day=target_day)

async def check_planned_alerts(bot: Bot, session: AsyncSession):
    """
    (Оставлено для совместимости, если где-то вызывается, 
    но основная логика теперь в check_all_balances)
    """
    # Эта функция больше не нужна в старом виде, так как check_all_balances 
    # покрывает и проверки баланса, и подписки.
    # Но если у вас есть специфическая логика для пятничных контролей, можно оставить.
    pass

async def deduct_daily_balances(session_factory):
    async with session_factory() as session:
        stmt = select(Service).where(Service.daily_cost.isnot(None))
        services = (await session.execute(stmt)).scalars().all()
        for service in services:
            if service.daily_cost and service.daily_cost > 0:
                current = service.last_balance or 0.0
                service.last_balance = current - service.daily_cost
        await session.commit()

def _was_alerted_recently(last_alert: datetime, hours: int) -> bool:
    if not last_alert: return False
    now = datetime.now(TIMEZONE)
    if last_alert.tzinfo is None: last_alert = TIMEZONE.localize(last_alert)
    return (now - last_alert) < timedelta(hours=hours)

def _next_monthly_datetime(current_date: datetime, target_day: int = 1) -> datetime:
    base = current_date.astimezone(TIMEZONE)
    month = base.month + 1
    year = base.year
    if month > 12:
        month = 1; year += 1
    
    import calendar
    _, last_day = calendar.monthrange(year, month)
    day = min(target_day, last_day)
    return TIMEZONE.localize(datetime(year, month, day, 10, 0))

async def send_morning_report(bot: Bot, session_factory):
    """
    Отправляет утренний отчет:
    1. Текст (без Wazzup/Callii)
    2. Сообщение 'Подождите...'
    3. Скриншоты с Apify
    """
    logger.info("🌅 Начало формирования утреннего отчета...")
    
    async with session_factory() as session:
        # 1. Текстовый отчет (Убираем Wazzup и Callii из текста, так как они будут картинками)
        # НО! Если вы хотите видеть баланс текстом ТОЖЕ, уберите их из exclude.
        exclude = ['Callii', 'Wazzup24 Подписка', 'Wazzup24 Баланс номера']
        text_report = await get_balance_report_text(session, exclude_names=exclude)
        
        await bot.send_message(
            SETTINGS.TARGET_CHAT_ID, 
            text_report + "\n\n⏳ **Формирую визуальный отчет (Wazzup/Callii)...**\n_Это займет около 1-2 минут._"
        )

    # 2. Запуск Apify (вне сессии БД, так как это долго)
    callii_img, wazzup_img = await run_visual_report()

    # 3. Отправка картинок
    if callii_img:
        await bot.send_photo(
            SETTINGS.TARGET_CHAT_ID,
            photo=BufferedInputFile(callii_img, filename="callii.png"),
            caption="📉 **Баланс CALLII** (Актуальный скриншот)"
        )
    else:
        await bot.send_message(SETTINGS.TARGET_CHAT_ID, "⚠️ Не удалось получить скриншот Callii.")

    if wazzup_img:
        await bot.send_photo(
            SETTINGS.TARGET_CHAT_ID,
            photo=BufferedInputFile(wazzup_img, filename="wazzup.png"),
            caption="🟢 **Баланс WAZZUP** (Актуальный скриншот)"
        )
    else:
        await bot.send_message(SETTINGS.TARGET_CHAT_ID, "⚠️ Не удалось получить скриншот Wazzup.")
    
    logger.info("✅ Утренний отчет отправлен.")
