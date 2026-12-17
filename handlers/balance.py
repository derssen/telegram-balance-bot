# handlers/balance.py
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from db.models import Service
from services.api_clients import API_CLIENTS
from config import SETTINGS

router = Router()

CURRENCY_SYMBOLS = {
    'USD': '$', 'EUR': '€', 'RUB': '₽', 'UAH': '₴', 'Ops': '⚡',
}

DISPLAY_ORDER = [
    'Zadarma', 'DIDWW', 'Make', 'Streamtele', 
    'Callii', 'Wazzup24 Подписка', 'Wazzup24 Баланс номера'
]

async def get_balance_report_text(session: AsyncSession, exclude_names: list = None) -> str:
    """
    Генерирует текстовый отчет.
    exclude_names: список названий сервисов, которые НЕ надо включать в отчет.
    """
    if exclude_names is None:
        exclude_names = []

    stmt = select(Service)
    result = await session.execute(stmt)
    services_unsorted = result.scalars().all()
    services_map = {s.name: s for s in services_unsorted}
    
    response_parts = ["💰 **Текущие балансы сервисов:**"]
    
    for name in DISPLAY_ORDER:
        # Пропускаем исключенные сервисы
        if name in exclude_names:
            continue
            
        service = services_map.get(name)
        if not service: continue
            
        sym = CURRENCY_SYMBOLS.get(service.currency, '$')
        display_amount = 0.0
        status_suffix = ""
        is_subscription = False
        
        # Логика определения типа сервиса (API / Подписка / Ручной)
        if name in API_CLIENTS:
            # (Логика API такая же, как была...)
            client = API_CLIENTS[name]
            try:
                real_balance = await client.get_balance()
                if real_balance is not None:
                    service.last_balance = real_balance
                    display_amount = real_balance
                    status_suffix = "(API)"
                else:
                    display_amount = service.last_balance
                    status_suffix = "(Ошибка API)"
            except Exception:
                display_amount = service.last_balance
                status_suffix = "(Сбой API)"
        elif service.monthly_fee and service.monthly_fee > 0:
            display_amount = service.monthly_fee
            is_subscription = True
        else:
            display_amount = service.last_balance
            status_suffix = "(примерно)"

        # Форматирование и обновление БД
        if name in API_CLIENTS and status_suffix == "(API)":
             # Сохраняем актуальный баланс только если API сработал
             await session.commit() 

        amount_fmt = f"{int(display_amount)}" if service.currency == 'Ops' else f"{display_amount:.2f}"
        
        if is_subscription:
            line = f"• **{name}:** Подписка: `{sym}{amount_fmt}`"
        else:
            line = f"• **{name}:** `{sym}{amount_fmt}` {status_suffix}"
            
        response_parts.append(line)

        # Даты
        alert_date = service.next_alert_date or service.next_monthly_alert
        if alert_date:
            date_str = alert_date.strftime('%Y-%m-%d')
            label = "Сброс:" if name == 'Make' else "След. оплата:"
            response_parts.append(f"  _{label}_ {date_str}")

    return '\n'.join(response_parts)

@router.message(Command("balance"))
async def handle_balance_command(message: Message, session: AsyncSession):
    # Обычный вызов - показываем ВСЕ сервисы (exclude_names=[])
    text = await get_balance_report_text(session)
    await message.answer(text)