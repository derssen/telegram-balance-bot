import logging

from sqlalchemy import Column, Integer, String, Float, Boolean, DateTime, Date, Text, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.future import select
import pytz
from config import SETTINGS

logger = logging.getLogger(__name__)

TIMEZONE = pytz.timezone('Asia/Makassar')

Base = declarative_base()

# Сервисы, чьи балансы с v1 читаются через Apify (флаги сброшены миграцией v1)
APIFY_SERVICE_NAMES = ('Callii', 'Streamtele', 'Wazzup24 Баланс номера', 'Wazzup24 Подписка')
# API-сервисы, чьи старые флаги сбрасывает миграция v2
API_SERVICE_NAMES = ('Zadarma', 'DIDWW', 'Make')

# Версия схемы в PRAGMA user_version: одноразовые шаги миграции не повторяются
SCHEMA_VERSION = 2


class Service(Base):
    __tablename__ = 'services'
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    last_balance = Column(Float, default=0.0)
    low_balance_alert_sent = Column(Boolean, default=False)
    currency = Column(String, default="USD")
    daily_cost = Column(Float, nullable=True)
    monthly_fee = Column(Float, nullable=True)
    # Устаревшие колонки (больше не используются, кроме next_monthly_alert = дата сброса Make)
    next_alert_date = Column(DateTime, nullable=True)
    next_monthly_alert = Column(DateTime, nullable=True)
    last_alert_at = Column(DateTime, nullable=True)
    # Реальные балансы
    balance_updated_at = Column(DateTime, nullable=True)   # время последнего успешного чтения (местное)
    last_check_error = Column(Text, nullable=True)         # текст ошибки последней проверки, None = ок
    subscription_end = Column(Date, nullable=True)
    subscription_status = Column(Text, nullable=True)
    subscription_alert_for = Column(Date, nullable=True)   # дата окончания, по которой уже оповестили
    read_error_alert_sent = Column(Boolean, default=False)  # сообщение об ошибке чтения уже отправлено
    read_recovered_at = Column(DateTime, nullable=True)    # чтение восстановилось, ещё не показано в отчёте

    def __repr__(self):
        return f"<Service(name='{self.name}', balance={self.last_balance})>"


# Колонки, которые могут отсутствовать в старой БД: имя -> тип SQLite
MIGRATION_COLUMNS = {
    'currency': 'VARCHAR',
    'daily_cost': 'FLOAT',
    'monthly_fee': 'FLOAT',
    'next_monthly_alert': 'DATETIME',
    'last_alert_at': 'DATETIME',
    'balance_updated_at': 'DATETIME',
    'last_check_error': 'TEXT',
    'subscription_end': 'DATE',
    'subscription_status': 'TEXT',
    'subscription_alert_for': 'DATE',
    'read_error_alert_sent': 'BOOLEAN DEFAULT 0',
    'read_recovered_at': 'DATETIME',
}


async def init_db(database_url: str):
    engine = create_async_engine(database_url, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


async def initialize_services(SessionLocal):
    async with SessionLocal() as session:
        # Миграция схемы: добавляем недостающие колонки, существующие данные не трогаем
        result = await session.execute(text("PRAGMA table_info(services)"))
        columns = {row[1] for row in result.fetchall()}
        alter_statements = [
            f"ALTER TABLE services ADD COLUMN {col} {ctype}"
            for col, ctype in MIGRATION_COLUMNS.items()
            if col not in columns
        ]
        for stmt in alter_statements:
            try:
                await session.execute(text(stmt))
            except Exception as e:
                logger.error(f"Ошибка миграции ({stmt}): {e}")
        if alter_statements:
            await session.commit()
            logger.info(f"Миграция: добавлено колонок: {len(alter_statements)}")

        # Начальные данные (только для отсутствующих сервисов)
        services_to_add = [
            {'name': 'Zadarma', 'last_balance': 0.0, 'currency': 'USD'},
            {'name': 'DIDWW', 'last_balance': 0.0, 'currency': 'USD', 'monthly_fee': SETTINGS.DIDWW_MONTHLY_FEE},
            {'name': 'Make', 'last_balance': 0.0, 'currency': 'Ops'},
            {'name': 'Wazzup24 Подписка', 'last_balance': 0.0, 'currency': 'RUB', 'monthly_fee': SETTINGS.WAZZUP_MONTHLY_FEE},
            {'name': 'Wazzup24 Баланс номера', 'last_balance': 0.0, 'currency': 'RUB', 'daily_cost': SETTINGS.WAZZUP_DAILY_COST},
            {'name': 'Callii', 'last_balance': 0.0, 'currency': 'USD', 'daily_cost': SETTINGS.CALLII_DAILY_COST},
            {'name': 'Streamtele', 'last_balance': 0.0, 'currency': 'UAH', 'monthly_fee': SETTINGS.STREAMTELE_MONTHLY_FEE},
            {'name': 'Didlogic', 'last_balance': 0.0, 'currency': 'USD', 'monthly_fee': 8.0},
        ]

        for data in services_to_add:
            stmt = select(Service).where(Service.name == data['name'])
            exists = (await session.execute(stmt)).scalar_one_or_none()
            if not exists:
                session.add(Service(name=data['name'], **{k: v for k, v in data.items() if k != 'name'}))

        await session.commit()

        # Одноразовые шаги миграции
        version = (await session.execute(text("PRAGMA user_version"))).scalar() or 0
        if version < 1:
            # Флаги низкого баланса были посчитаны от расчётных балансов: сбрасываем один раз
            names = ", ".join(f"'{n}'" for n in APIFY_SERVICE_NAMES)
            await session.execute(text(
                f"UPDATE services SET low_balance_alert_sent = 0 WHERE name IN ({names})"
            ))
            logger.info("Миграция v1: сброшены флаги низкого баланса Callii, Streamtele, Wazzup.")
        if version < 2:
            # Флаги Zadarma, DIDWW, Make остались с прежней логики (до порогов по сервисам)
            names = ", ".join(f"'{n}'" for n in API_SERVICE_NAMES)
            await session.execute(text(
                f"UPDATE services SET low_balance_alert_sent = 0 WHERE name IN ({names})"
            ))
            logger.info("Миграция v2: сброшены флаги низкого баланса Zadarma, DIDWW, Make.")
        if version < SCHEMA_VERSION:
            await session.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))
            await session.commit()
