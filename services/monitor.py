# services/monitor.py
"""
Обработка прочитанных балансов: запись в БД и оповещения.

Правила:
- баланс пишется в БД только при успешном чтении; при ошибке сохраняются старые значение и дата;
- оповещения о низком балансе и подписке — только по свежепрочитанным данным;
- флаг «отправлено» ставится только после успешной отправки;
- ошибка по одному сервису не прерывает обработку остальных.
"""
import html
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from config import SETTINGS
from db.models import Service, TIMEZONE
from services.api_clients import API_CLIENTS, MakeClient
from services.apify_export import ApifyResult

logger = logging.getLogger(__name__)

SUBSCRIPTION_SERVICE = 'Wazzup24 Подписка'
SUBSCRIPTION_ALERT_DAYS = 3

DISPLAY_NAMES = {
    'Wazzup24 Баланс номера': 'Wazzup, баланс номера',
    'Wazzup24 Подписка': 'Wazzup, подписка',
}

# Ключ сервиса Apify -> имена строк в БД
APIFY_DB_NAMES = {
    'callii': ('Callii',),
    'wazzup': ('Wazzup24 Баланс номера', SUBSCRIPTION_SERVICE),
    'streamtele': ('Streamtele',),
    'didlogic': ('Didlogic',),
}


def disabled_db_names() -> set:
    """Имена сервисов в БД, отключённых через DISABLED_SERVICES."""
    return {name for key in SETTINGS.DISABLED_SERVICES for name in APIFY_DB_NAMES.get(key, ())}


CURRENCY_SIGNS = {'USD': '$', 'EUR': '€', 'RUB': '₽', 'UAH': '₴', 'Ops': '⚡'}


@dataclass
class Reading:
    """Результат одной попытки прочитать баланс сервиса."""
    ok: bool
    balance: Optional[float] = None
    error: Optional[str] = None
    checked_at: Optional[datetime] = None          # aware или naive-местное; по умолчанию — сейчас
    subscription_end: Optional[date] = None
    subscription_status: Optional[str] = None
    reset_at: Optional[datetime] = None            # только Make


# --- Форматирование ---

def now_local() -> datetime:
    """Текущее местное время без tzinfo (так хранится в SQLite)."""
    return datetime.now(TIMEZONE).replace(tzinfo=None)


def to_local_naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(TIMEZONE).replace(tzinfo=None)


def display_name(name: str) -> str:
    return DISPLAY_NAMES.get(name, name)


def _group(value: float, decimals: int) -> str:
    return f"{value:,.{decimals}f}".replace(",", " ")


def fmt_amount(value: Optional[float], currency: Optional[str]) -> str:
    if value is None:
        return "—"
    if currency == 'Ops':
        return f"{_group(value, 0)} ⚡"
    sign = CURRENCY_SIGNS.get(currency or 'USD', '')
    minus = "-" if value < 0 else ""
    return f"{minus}{sign}{_group(abs(value), 2)}"


def fmt_threshold(value: float, currency: Optional[str]) -> str:
    if currency == 'Ops':
        return f"{value:g} ⚡"
    return f"{CURRENCY_SIGNS.get(currency or 'USD', '')}{value:g}"


def plural_days(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def forecast_text(balance: Optional[float], daily_cost: Optional[float]) -> Optional[str]:
    """'хватит примерно на 44 дня' или None, если прогноз невозможен."""
    if balance is None or not daily_cost or daily_cost <= 0:
        return None
    days = max(0, math.floor(balance / daily_cost))
    return f"хватит примерно на {days} {plural_days(days)}"


def fmt_dt(dt: Optional[datetime]) -> str:
    return dt.strftime('%d.%m.%Y %H:%M') if dt else "—"


def threshold_for(name: str) -> Optional[float]:
    return SETTINGS.THRESHOLDS.get(name)


def subscription_state(end: Optional[date], status: Optional[str], today: Optional[date] = None):
    """Возвращает (истекла, дней_осталось | None)."""
    today = today or now_local().date()
    expired = bool(status and 'истек' in status.lower())
    days_left = None
    if end is not None:
        days_left = (end - today).days
        if days_left < 0:
            expired = True
    return expired, days_left


def subscription_needs_alert(end: Optional[date], status: Optional[str], today: Optional[date] = None) -> bool:
    expired, days_left = subscription_state(end, status, today)
    return expired or (days_left is not None and days_left <= SUBSCRIPTION_ALERT_DAYS)


# --- Отправка ---

async def safe_send(bot: Bot, text: str) -> bool:
    try:
        await bot.send_message(SETTINGS.TARGET_CHAT_ID, text)
        return True
    except Exception as e:
        logger.error(f"Не удалось отправить сообщение: {e}")
        return False


def balance_with_threshold(service: Service, threshold: float) -> str:
    return (f"Остаток: {fmt_amount(service.last_balance, service.currency)}"
            f" (порог {fmt_threshold(threshold, service.currency)})")


def low_balance_message(service: Service, threshold: float) -> str:
    lines = [
        f"⚠️ <b>Низкий баланс: {html.escape(display_name(service.name))}</b>",
        balance_with_threshold(service, threshold),
    ]
    forecast = forecast_text(service.last_balance, service.daily_cost)
    if forecast:
        lines.append(forecast[0].upper() + forecast[1:])
    return "\n".join(lines)


def _subscription_message(service: Service) -> str:
    expired, days_left = subscription_state(service.subscription_end, service.subscription_status)
    end_str = service.subscription_end.strftime('%d.%m.%Y') if service.subscription_end else "дата неизвестна"
    if expired:
        head = f"🔴 <b>Подписка Wazzup истекла</b> ({end_str})"
    else:
        head = f"⚠️ <b>Подписка Wazzup заканчивается {end_str}</b> (осталось {days_left} {plural_days(days_left)})"
    if service.subscription_status:
        head += f"\nСтатус: {html.escape(service.subscription_status)}"
    return head


def _read_error_line(service: Service) -> str:
    line = f"• <b>{html.escape(display_name(service.name))}</b>: {html.escape(service.last_check_error or 'неизвестная ошибка')}"
    if service.balance_updated_at and service.name != SUBSCRIPTION_SERVICE:
        line += (f"\n  последнее значение {fmt_amount(service.last_balance, service.currency)}"
                 f" от {fmt_dt(service.balance_updated_at)}")
    return line


# --- Применение результатов ---

async def apply_readings(bot: Bot, session: AsyncSession, readings: dict,
                         defer_low_alerts: frozenset = frozenset()) -> list:
    """
    readings: имя сервиса в БД -> Reading. Пишет в БД, шлёт оповещения, коммитит.
    Для сервисов из defer_low_alerts оповещение о низком балансе не отправляется,
    а их имена возвращаются: вызывающий отправит его сам (и сам поставит флаг).
    """
    services = {s.name: s for s in (await session.execute(select(Service))).scalars().all()}
    newly_failed = []
    deferred = []

    for name, reading in readings.items():
        service = services.get(name)
        if service is None:
            logger.warning(f"Сервис {name} не найден в БД")
            continue
        try:
            if reading.ok:
                if await _apply_success(bot, service, reading, defer=name in defer_low_alerts):
                    deferred.append(name)
            else:
                service.last_check_error = reading.error or "неизвестная ошибка"
                logger.warning(f"Не удалось прочитать {name}: {service.last_check_error}")
                if not service.read_error_alert_sent:
                    newly_failed.append(service)
        except Exception as e:
            logger.exception(f"Ошибка обработки {name}: {e}")

    if newly_failed:
        text = "⚪ <b>Не удалось прочитать баланс</b>\n" + "\n".join(_read_error_line(s) for s in newly_failed)
        if await safe_send(bot, text):
            for s in newly_failed:
                s.read_error_alert_sent = True

    await session.commit()
    return deferred


async def _apply_success(bot: Bot, service: Service, reading: Reading, defer: bool = False) -> bool:
    """Возвращает True, если оповещение о низком балансе отложено (defer)."""
    if service.last_check_error is not None:
        service.read_recovered_at = now_local()
        logger.info(f"Чтение {service.name} восстановлено")
    service.last_check_error = None
    service.read_error_alert_sent = False
    service.balance_updated_at = to_local_naive(reading.checked_at) or now_local()

    if service.name == SUBSCRIPTION_SERVICE:
        service.subscription_end = reading.subscription_end
        service.subscription_status = reading.subscription_status
        if (subscription_needs_alert(service.subscription_end, service.subscription_status)
                and service.subscription_alert_for != service.subscription_end):
            if await safe_send(bot, _subscription_message(service)):
                service.subscription_alert_for = service.subscription_end
        return False

    service.last_balance = reading.balance
    if reading.reset_at is not None:
        service.next_monthly_alert = to_local_naive(reading.reset_at)

    threshold = threshold_for(service.name)
    if threshold is None or reading.balance is None:
        return False
    if reading.balance < threshold:
        if not service.low_balance_alert_sent:
            if defer:
                return True
            if await safe_send(bot, low_balance_message(service, threshold)):
                service.low_balance_alert_sent = True
                logger.warning(f"Оповещение о низком балансе: {service.name}")
    elif service.low_balance_alert_sent:
        service.low_balance_alert_sent = False
        logger.info(f"Баланс {service.name} выше порога, флаг сброшен")
    return False


def readings_from_apify(result: ApifyResult) -> dict:
    """Переводит результат Apify в readings по именам сервисов в БД."""
    readings = {}
    callii = result.services['callii']
    wazzup = result.services['wazzup']
    streamtele = result.services['streamtele']
    didlogic = result.services['didlogic']

    for name, data in (('Callii', callii), ('Wazzup24 Баланс номера', wazzup),
                       ('Streamtele', streamtele), ('Didlogic', didlogic)):
        readings[name] = Reading(ok=data.ok, balance=data.balance, error=data.error, checked_at=data.checked_at)

    if wazzup.subscription_found:
        readings[SUBSCRIPTION_SERVICE] = Reading(
            ok=True, checked_at=wazzup.checked_at,
            subscription_end=wazzup.subscription_end, subscription_status=wazzup.subscription_status,
        )
    else:
        reason = wazzup.error if not wazzup.ok else "актор не вернул данные подписки"
        readings[SUBSCRIPTION_SERVICE] = Reading(ok=False, error=reason)

    disabled = disabled_db_names()
    return {name: r for name, r in readings.items() if name not in disabled}


async def apply_apify_result(bot: Bot, session: AsyncSession, result: ApifyResult,
                             defer_low_alerts: frozenset = frozenset()) -> list:
    return await apply_readings(bot, session, readings_from_apify(result), defer_low_alerts)


async def read_api_services() -> dict:
    """Опрашивает Zadarma, DIDWW, Make (только настроенные)."""
    readings = {}
    for name, client in API_CLIENTS.items():
        if not SETTINGS.API_SERVICE_STATUSES.get(name, True):
            continue
        try:
            balance = await client.get_balance()
        except Exception as e:
            readings[name] = Reading(ok=False, error=f"ошибка API: {e}")
            continue
        if balance is None:
            readings[name] = Reading(ok=False, error="API не вернул баланс")
            continue
        reading = Reading(ok=True, balance=balance)
        if isinstance(client, MakeClient):
            reading.reset_at = _parse_reset(client.cached_details.get('reset_at'))
        readings[name] = reading
    return readings


def _parse_reset(value) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # API Make отдаёт UTC
    return dt


async def check_api_services(bot: Bot, session: AsyncSession) -> None:
    await apply_readings(bot, session, await read_api_services())
