# services/streamtele_pay.py
"""
Оповещение о низком балансе Streamtele со ссылкой на оплату (WayForPay).

Ссылка получается отдельным запуском задачи Apify (режим paylink), каждый запуск
создаёт в кабинете новую заявку. Поэтому он выполняется только:
- при новом пересечении порога (вместе с оповещением);
- по кнопке «Новая ссылка» (не чаще раза в 10 минут, параллельные нажатия игнорируются).
Автоматических повторов при ошибке нет.
"""
import html
import logging
import time
from typing import Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.future import select

from config import SETTINGS
from db.models import Service
from services.apify_export import PaylinkResult, fetch_streamtele_paylink
from services.monitor import balance_with_threshold, threshold_for

logger = logging.getLogger(__name__)

SERVICE_NAME = 'Streamtele'
CABINET_URL = 'https://crm.streamtele.com/billing/epayments'
CALLBACK_NEW_LINK = 'streamtele_paylink'
BUTTON_COOLDOWN_SECS = 600

# Состояние процесса: идёт ли получение ссылки и когда начато последнее
_busy = False
_last_started: Optional[float] = None


def cooldown_left() -> int:
    """Сколько секунд осталось до разрешённого запроса новой ссылки."""
    if _last_started is None:
        return 0
    return max(0, int(BUTTON_COOLDOWN_SECS - (time.monotonic() - _last_started)))


def is_busy() -> bool:
    return _busy


def try_reserve_button() -> Optional[str]:
    """
    Для кнопки: занимает получение ссылки синхронно (без await, поэтому
    параллельные нажатия не проскочат). Возвращает причину отказа или None.
    """
    global _busy, _last_started
    if _busy:
        return "Ссылка уже готовится, подождите."
    left = cooldown_left()
    if left > 0:
        return f"Новую ссылку можно запросить через {max(1, -(-left // 60))} мин."
    _busy = True
    _last_started = time.monotonic()
    return None


async def get_paylink(reserved: bool = False) -> PaylinkResult:
    """Один запуск paylink. reserved=True: место уже занято try_reserve_button()."""
    global _busy, _last_started
    if not reserved:
        _busy = True
        _last_started = time.monotonic()
    try:
        return await fetch_streamtele_paylink(SETTINGS.STREAMTELE_TOPUP_AMOUNT)
    finally:
        _busy = False


def build_message(service: Service, paylink: PaylinkResult, title: str):
    """Текст (HTML) и клавиатура оповещения."""
    amount = SETTINGS.STREAMTELE_TOPUP_AMOUNT
    threshold = threshold_for(SERVICE_NAME)
    lines = [title]
    if threshold is not None and service.balance_updated_at is not None:
        lines.append(balance_with_threshold(service, threshold))
    new_link = InlineKeyboardButton(text="🔄 Новая ссылка", callback_data=CALLBACK_NEW_LINK)

    if paylink.ok:
        lines.append(f"Пополнение на ₴{amount}, комиссия WayForPay добавится при оплате.")
        keyboard = [[InlineKeyboardButton(text="💳 Оплатить", url=paylink.url), new_link]]
    else:
        lines.append(f"Ссылку на оплату получить не удалось: {html.escape(paylink.error or 'неизвестная ошибка')}")
        lines.append(f"Пополнить на ₴{amount} можно в кабинете: {CABINET_URL}")
        keyboard = [[InlineKeyboardButton(text="🔗 Кабинет", url=CABINET_URL), new_link]]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


async def _load_service(session_factory) -> Optional[Service]:
    async with session_factory() as session:
        return (await session.execute(select(Service).where(Service.name == SERVICE_NAME))).scalar_one_or_none()


async def send_low_balance_alert(bot: Bot, session_factory) -> None:
    """
    Отложенное оповещение о пересечении порога: сначала ссылка (один запуск),
    затем сообщение. Флаг «отправлено» ставится только после успешной отправки.
    """
    paylink = await get_paylink()
    service = await _load_service(session_factory)
    if service is None:
        return
    text, keyboard = build_message(service, paylink, f"⚠️ <b>Низкий баланс: {SERVICE_NAME}</b>")
    try:
        await bot.send_message(SETTINGS.TARGET_CHAT_ID, text, reply_markup=keyboard)
    except Exception as e:
        logger.error(f"Не удалось отправить оповещение Streamtele: {e}")
        return
    async with session_factory() as session:
        svc = (await session.execute(select(Service).where(Service.name == SERVICE_NAME))).scalar_one()
        svc.low_balance_alert_sent = True
        await session.commit()
    logger.warning("Оповещение о низком балансе Streamtele отправлено (ссылка: %s)", "есть" if paylink.ok else "нет")


async def send_new_link(bot: Bot, session_factory) -> None:
    """Новая ссылка по кнопке. Место должно быть занято try_reserve_button()."""
    paylink = await get_paylink(reserved=True)
    service = await _load_service(session_factory)
    if service is None:
        return
    title = "💳 <b>Новая ссылка на пополнение Streamtele</b>" if paylink.ok else "⚠️ <b>Streamtele: новая ссылка</b>"
    text, keyboard = build_message(service, paylink, title)
    try:
        await bot.send_message(SETTINGS.TARGET_CHAT_ID, text, reply_markup=keyboard)
    except Exception as e:
        logger.error(f"Не удалось отправить новую ссылку Streamtele: {e}")
