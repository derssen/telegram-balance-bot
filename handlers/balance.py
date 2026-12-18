# handlers/balance.py
import html

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from db.models import Service
from services.monitor import (
    SUBSCRIPTION_SERVICE, check_api_services, disabled_db_names, display_name, fmt_amount, fmt_dt,
    fmt_threshold, forecast_text, now_local, plural_days, subscription_state, threshold_for,
)

router = Router()

DISPLAY_ORDER = [
    'Zadarma', 'DIDWW', 'Didlogic', 'Make', 'Streamtele',
    'Callii', 'Wazzup24 Баланс номера', 'Wazzup24 Подписка',
]


def _subscription_line(service: Service) -> str:
    end = service.subscription_end
    end_str = end.strftime('%d.%m.%Y') if end else None
    expired, days_left = subscription_state(end, service.subscription_status)
    if expired:
        return f"🔴 {display_name(service.name)}: истекла" + (f" {end_str}" if end_str else "")
    if days_left is None:
        status = html.escape(service.subscription_status or "нет даты окончания")
        return f"⚪ {display_name(service.name)}: {status}"
    if days_left <= 3:
        return (f"🔴 {display_name(service.name)}: заканчивается {end_str} "
                f"(через {days_left} {plural_days(days_left)})")
    return f"🟢 {display_name(service.name)}: до {end_str}"


def _service_line(service: Service, show_times: bool) -> str:
    name = display_name(service.name)

    # Баланс не прочитан при последней проверке или ещё ни разу не читался
    if service.last_check_error is not None or service.balance_updated_at is None:
        reason = html.escape(service.last_check_error) if service.last_check_error else "ещё не проверялся"
        if service.balance_updated_at is None:
            return f"⚪ {name}: нет данных, {reason}"
        if service.name == SUBSCRIPTION_SERVICE:
            end = service.subscription_end.strftime('%d.%m.%Y') if service.subscription_end else "дата неизвестна"
            last = f"окончание {end}, проверено {fmt_dt(service.balance_updated_at)}"
        else:
            last = f"{fmt_amount(service.last_balance, service.currency)} от {fmt_dt(service.balance_updated_at)}"
        return f"⚪ {name}: не прочитан ({last}), {reason}"

    if service.name == SUBSCRIPTION_SERVICE:
        line = _subscription_line(service)
    else:
        threshold = threshold_for(service.name)
        low = threshold is not None and service.last_balance < threshold
        line = f"{'🔴' if low else '🟢'} {name}: {fmt_amount(service.last_balance, service.currency)}"
        if low:
            line += f" (порог {fmt_threshold(threshold, service.currency)})"
        if service.name == 'Make' and service.next_monthly_alert:
            line += f" (сброс {service.next_monthly_alert.strftime('%d.%m.%Y')})"
        forecast = forecast_text(service.last_balance, service.daily_cost)
        if forecast:
            line += f", {forecast}"

    if service.read_recovered_at:
        line += " ✅ чтение восстановлено"
    if show_times:
        line += f" <i>({fmt_dt(service.balance_updated_at)})</i>"
    return line


async def get_balance_report_text(session: AsyncSession, show_times: bool = False) -> str:
    """Один текст (HTML) по всем сервисам из сохранённых значений БД."""
    services = {s.name: s for s in (await session.execute(select(Service))).scalars().all()}
    parts = [f"💰 <b>Балансы на {now_local().strftime('%d.%m.%Y %H:%M')}</b>", ""]
    disabled = disabled_db_names()
    for name in DISPLAY_ORDER:
        if name in disabled:
            continue
        service = services.get(name)
        if service:
            parts.append(_service_line(service, show_times))
    return "\n".join(parts)


@router.message(Command("balance"))
async def handle_balance_command(message: Message, session: AsyncSession, bot: Bot):
    # API-сервисы опрашиваются сразу; сервисы Apify — сохранённые значения (Apify не запускается)
    await check_api_services(bot, session)
    text = await get_balance_report_text(session, show_times=True)
    await message.answer(text)
