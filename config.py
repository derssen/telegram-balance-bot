import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

def _parse_hours(value: str) -> list:
    """'10,18' -> [10, 18]; некорректные значения пропускаются."""
    hours = set()
    for part in (value or "").split(","):
        part = part.strip()
        if part.isdigit() and 0 <= int(part) <= 23:
            hours.add(int(part))
    return sorted(hours)


def _parse_screenshot_mode(value: str) -> str:
    value = (value or "").strip().lower()
    return value if value in ("always", "fallback", "never") else "always"


def _parse_keys(value: str) -> frozenset:
    return frozenset(k.strip().lower() for k in (value or "").split(",") if k.strip())


class Config:
    """Application configuration and constants."""
    
    # Telegram
    BOT_TOKEN: str = os.getenv("BOT_TOKEN")
    TARGET_CHAT_ID: int = int(os.getenv("TARGET_CHAT_ID", -1))
    
    # Database
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///bot_db.sqlite3")
    
    # API Credentials
    ZADARMA_KEY: str = os.getenv("ZADARMA_KEY")
    ZADARMA_SECRET: str = os.getenv("ZADARMA_SECRET")
    WAZZUP_TOKEN: str = os.getenv("WAZZUP_TOKEN")
    DIDWW_KEY: str = os.getenv("DIDWW_KEY")
    
    # Make Credentials & Config
    MAKE_API_KEY: str = os.getenv("MAKE_API_KEY")
    MAKE_ORG_ID: str = os.getenv("MAKE_ORG_ID")
    MAKE_ZONE: str = os.getenv("MAKE_ZONE", "eu1") # eu1 or us1
    
    # Financial Constants
    LOW_BALANCE_THRESHOLD: float = 10.0
    MIN_TOP_UP_AMOUNT: float = 5.0
    
    # Service Costs & Fees
    CALLII_DAILY_COST: float = float(os.getenv("CALLII_DAILY_COST", 2.2))
    WAZZUP_DAILY_COST: float = float(os.getenv("WAZZUP_DAILY_COST", 400.0))
    STREAMTELE_MONTHLY_FEE: float = float(os.getenv("STREAMTELE_MONTHLY_FEE", 1500.0))
    WAZZUP_MONTHLY_FEE: float = float(os.getenv("WAZZUP_MONTHLY_FEE", 6000.0))
    DIDWW_MONTHLY_FEE: float = float(os.getenv("DIDWW_MONTHLY_FEE", 45.0))
    
    # Service Info
    WAZZUP_PHONE: str = os.getenv("WAZZUP_PHONE", "+6281239838440")
    
    # Currency Mapping
    SERVICE_CURRENCIES: dict = {
        'Zadarma': 'USD',
        'Wazzup24 Подписка': 'RUB',
        'Wazzup24 Баланс номера': 'RUB',
        'DIDWW': 'USD',
        'Streamtele': 'UAH',
        'Didlogic': 'USD',
        'Callii': 'USD',
        'Make': 'Ops',
    }
    
    CURRENCY_SIGNS: dict = {
        'USD': '$',
        'UAH': '₴',
        'RUB': '₽',
        'Ops': '⚡',
    }
    
    # API Service Toggle (Auto-detect based on keys)
    API_SERVICE_STATUSES: dict = {
        'Zadarma': bool(os.getenv("ZADARMA_KEY") and os.getenv("ZADARMA_SECRET")),
        'DIDWW': bool(os.getenv("DIDWW_KEY")),
        'Make': bool(os.getenv("MAKE_API_KEY") and os.getenv("MAKE_ORG_ID")),
    }

    # APIFY CONFIG
    # Создайте токен тут: https://console.apify.com/account/integrations
    APIFY_TOKEN: str = os.getenv("APIFY_TOKEN")
    # Несмотря на имя, здесь ID сохранённой задачи (Task), а не актора.
    APIFY_ACTOR_ID: str = os.getenv("APIFY_ACTOR_ID")
    # Таймаут запуска актора на стороне Apify, секунды
    APIFY_RUN_TIMEOUT_SECS: int = int(os.getenv("APIFY_RUN_TIMEOUT_SECS", 600))
    # Часы (часовой пояс планировщика), в которые запускается проверка через Apify
    APIFY_CHECK_HOURS: list = _parse_hours(os.getenv("APIFY_CHECK_HOURS", "10,18"))
    # Час утреннего отчёта (в этот час Apify запускает сам отчёт)
    MORNING_REPORT_HOUR: int = 10

    # Скриншоты в утреннем отчёте: always | fallback | never
    SCREENSHOT_MODE: str = _parse_screenshot_mode(os.getenv("SCREENSHOT_MODE", "always"))

    # Отключённые сервисы Apify (callii, wazzup, streamtele, didlogic): не показываются
    # в отчёте, по ним нет оповещений и скриншотов, значения в БД не обновляются
    DISABLED_SERVICES: frozenset = _parse_keys(os.getenv("DISABLED_SERVICES", "wazzup"))

    # Сумма пополнения Streamtele в ссылке на оплату, ₴ (целое)
    STREAMTELE_TOPUP_AMOUNT: int = int(os.getenv("STREAMTELE_TOPUP_AMOUNT", 1500))

    # Пороги низкого баланса по сервисам (имя сервиса в БД -> порог в его валюте)
    THRESHOLDS: dict = {
        'Callii': float(os.getenv("THRESHOLD_CALLII", 10)),
        'Wazzup24 Баланс номера': float(os.getenv("THRESHOLD_WAZZUP", 600)),
        'Streamtele': float(os.getenv("THRESHOLD_STREAMTELE", 100)),
        'DIDWW': float(os.getenv("THRESHOLD_DIDWW", 45)),
        'Didlogic': float(os.getenv("THRESHOLD_DIDLOGIC", 10)),
        'Zadarma': float(os.getenv("THRESHOLD_ZADARMA", 10)),
        'Make': float(os.getenv("THRESHOLD_MAKE", 2000)),
    }

SETTINGS = Config()

if not SETTINGS.BOT_TOKEN or SETTINGS.TARGET_CHAT_ID == -1:
    raise ValueError("Critical configuration missing: BOT_TOKEN or TARGET_CHAT_ID.")