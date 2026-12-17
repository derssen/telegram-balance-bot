# services/apify_export.py
"""
Запуск сохранённой задачи (Task) Apify и чтение её результатов:
балансы Callii, Wazzup, Streamtele (JSON) и скриншоты (PNG).

Рассчитано на apify-client 3.x (ApifyClientAsync, run_timeout: timedelta, Run — объект).
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from apify_client import ApifyClientAsync

from config import SETTINGS

logger = logging.getLogger(__name__)

# Насколько дольше таймаута актора бот ждёт окончания запуска, секунды
BOT_WAIT_MARGIN_SECS = 90


@dataclass(frozen=True)
class ApifyServiceSpec:
    key: str
    label: str
    balance_key: str
    screenshot_key: str
    debug_key: Optional[str]


SERVICE_SPECS = (
    ApifyServiceSpec('callii', 'Callii', 'BALANCE_CALLII', 'SCREENSHOT_CALLII', None),
    ApifyServiceSpec('wazzup', 'Wazzup', 'BALANCE_WAZZUP', 'SCREENSHOT_WAZZUP', 'DEBUG_WAZZUP_FAIL'),
    ApifyServiceSpec('streamtele', 'Streamtele', 'BALANCE_STREAMTELE', 'SCREENSHOT_STREAMTELE', 'DEBUG_STREAMTELE_FAIL'),
)


@dataclass
class ApifyServiceData:
    """Результат по одному сервису из key-value store запуска."""
    key: str
    label: str
    record_found: bool = False
    ok: bool = False
    balance: Optional[float] = None
    currency: Optional[str] = None
    raw: Optional[str] = None
    checked_at: Optional[datetime] = None      # aware (UTC), из checkedAt
    error: Optional[str] = None
    # Только для Wazzup
    subscription_end: Optional[date] = None
    subscription_status: Optional[str] = None
    subscription_found: bool = False
    # Картинки
    screenshot: Optional[bytes] = None
    debug_screenshot: Optional[bytes] = None


@dataclass
class ApifyResult:
    """Результат одного запуска задачи Apify."""
    started_at: datetime
    finished_at: Optional[datetime] = None
    run_id: Optional[str] = None
    status: Optional[str] = None               # SUCCEEDED, FAILED, TIMED-OUT, ABORTED, ...
    error: Optional[str] = None                # ошибка уровня запуска
    services: dict = field(default_factory=dict)  # key -> ApifyServiceData

    @property
    def succeeded(self) -> bool:
        return self.status == 'SUCCEEDED'


# --- Разбор записей ---

def _parse_datetime(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_date(value: Any) -> Optional[date]:
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    for fmt in ('%Y-%m-%d', '%d.%m.%Y'):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except ValueError:
            continue
    dt = _parse_datetime(value)
    return dt.date() if dt else None


def _parse_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace('\xa0', '').replace(' ', '').replace(',', '.'))
        except ValueError:
            return None
    return None


def parse_balance_record(data: ApifyServiceData, value: Any) -> None:
    """Заполняет data из JSON-записи BALANCE_*. Не бросает исключений."""
    if not isinstance(value, dict):
        data.ok = False
        data.error = "запись баланса в неожиданном формате"
        return

    data.record_found = True
    data.currency = value.get('currency')
    data.raw = value.get('raw') if isinstance(value.get('raw'), str) else None
    data.checked_at = _parse_datetime(value.get('checkedAt'))

    balance = _parse_number(value.get('balance'))
    err = value.get('error')
    if value.get('ok') is True and balance is not None:
        data.ok = True
        data.balance = balance
        data.error = None
    else:
        data.ok = False
        data.balance = None
        if isinstance(err, str) and err.strip():
            data.error = err.strip()
        elif value.get('ok') is True:
            data.error = "актор не вернул число баланса"
        else:
            data.error = "актор сообщил об ошибке без описания"

    # Подписка (есть только у Wazzup)
    if 'subscriptionEnd' in value or 'subscriptionStatus' in value:
        data.subscription_end = _parse_date(value.get('subscriptionEnd'))
        status = value.get('subscriptionStatus')
        data.subscription_status = status.strip() if isinstance(status, str) and status.strip() else None
        data.subscription_found = data.subscription_end is not None or data.subscription_status is not None


# --- Запуск ---

_lock = asyncio.Lock()
_last_result: Optional[ApifyResult] = None
_last_finished_mono: float = 0.0
_client: Optional[ApifyClientAsync] = None


def _get_client() -> ApifyClientAsync:
    global _client
    if _client is None:
        _client = ApifyClientAsync(SETTINGS.APIFY_TOKEN)
    return _client


def _empty_result() -> ApifyResult:
    return ApifyResult(
        started_at=datetime.now(timezone.utc),
        services={s.key: ApifyServiceData(key=s.key, label=s.label) for s in SERVICE_SPECS},
    )


async def fetch_apify_balances() -> ApifyResult:
    """
    Запускает задачу Apify и возвращает ApifyResult. Никогда не бросает исключений.
    Одновременно идёт не больше одного запуска: если запуск уже идёт,
    вызов дожидается его и получает тот же результат.
    """
    global _last_result, _last_finished_mono
    requested_at = time.monotonic()
    async with _lock:
        if _last_result is not None and _last_finished_mono >= requested_at:
            logger.info("Apify: использую результат запуска, завершившегося во время ожидания.")
            return _last_result
        try:
            result = await _run_task()
        except Exception as e:  # страховка: функция не должна падать
            logger.exception("Apify: непредвиденная ошибка")
            result = _empty_result()
            result.error = f"непредвиденная ошибка: {e}"
        result.finished_at = datetime.now(timezone.utc)
        _finalize_errors(result)
        _last_result = result
        _last_finished_mono = time.monotonic()
        return result


async def _run_task() -> ApifyResult:
    result = _empty_result()

    if not SETTINGS.APIFY_TOKEN or not SETTINGS.APIFY_ACTOR_ID:
        result.error = "не заданы APIFY_TOKEN или APIFY_ACTOR_ID"
        logger.error("Apify: %s", result.error)
        return result

    client = _get_client()
    run_timeout = timedelta(seconds=SETTINGS.APIFY_RUN_TIMEOUT_SECS)
    bot_wait = SETTINGS.APIFY_RUN_TIMEOUT_SECS + BOT_WAIT_MARGIN_SECS

    # 1. Старт
    try:
        logger.info("Apify: запускаю задачу (таймаут %s c)...", SETTINGS.APIFY_RUN_TIMEOUT_SECS)
        run = await client.task(SETTINGS.APIFY_ACTOR_ID).start(run_timeout=run_timeout)
    except Exception as e:
        result.error = f"не удалось запустить задачу: {e}"
        logger.error("Apify: %s", result.error)
        return result

    result.run_id = run.id
    result.status = run.status
    kvs_id = run.default_key_value_store_id
    run_client = client.run(run.id)

    # 2. Ожидание (с ограничением на стороне бота)
    try:
        finished = await asyncio.wait_for(run_client.wait_for_finish(), timeout=bot_wait)
        if finished is not None:
            run = finished
            result.status = run.status
    except asyncio.TimeoutError:
        result.error = f"бот не дождался окончания запуска за {bot_wait} c"
        logger.error("Apify: %s, прерываю запуск %s", result.error, run.id)
        try:
            run = await run_client.abort()
            result.status = run.status
        except Exception as e:
            logger.error("Apify: не удалось прервать запуск: %s", e)
    except Exception as e:
        result.error = f"ошибка ожидания запуска: {e}"
        logger.error("Apify: %s", result.error)
        try:
            fresh = await run_client.get()
            if fresh is not None:
                result.status = fresh.status
        except Exception:
            pass

    logger.info("Apify: запуск %s завершён, статус %s", result.run_id, result.status)
    if result.status != 'SUCCEEDED' and not result.error:
        result.error = f"запуск завершился со статусом {result.status}"

    # 3. Читаем всё, что успело сохраниться, даже если запуск неуспешен
    kvs = client.key_value_store(kvs_id)

    async def get_value(key: str) -> Any:
        try:
            record = await kvs.get_record(key)
        except Exception as e:
            logger.error("Apify: ошибка чтения записи %s: %s", key, e)
            return None
        return record.get('value') if record else None

    for spec in SERVICE_SPECS:
        data = result.services[spec.key]
        value = await get_value(spec.balance_key)
        if value is not None:
            parse_balance_record(data, value)
        shot = await get_value(spec.screenshot_key)
        data.screenshot = shot if isinstance(shot, (bytes, bytearray)) and shot else None
        if spec.debug_key:
            dbg = await get_value(spec.debug_key)
            data.debug_screenshot = dbg if isinstance(dbg, (bytes, bytearray)) and dbg else None
        logger.info(
            "Apify: %s: запись=%s ok=%s баланс=%s скриншот=%s",
            spec.label, data.record_found, data.ok, data.balance, bool(data.screenshot),
        )

    return result


def _finalize_errors(result: ApifyResult) -> None:
    """Для сервисов без записи баланса подставляет понятную причину."""
    for spec in SERVICE_SPECS:
        data = result.services[spec.key]
        if data.record_found or data.error:
            continue
        data.ok = False
        if result.error:
            data.error = f"нет записи {spec.balance_key} (Apify: {result.error})"
        else:
            data.error = f"нет записи {spec.balance_key}"
