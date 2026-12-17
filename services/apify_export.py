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
from urllib.parse import urlsplit

from apify_client import ApifyClientAsync

from config import SETTINGS

logger = logging.getLogger(__name__)

# Насколько дольше таймаута актора бот ждёт окончания запуска, секунды
BOT_WAIT_MARGIN_SECS = 90

# Ссылка на оплату Streamtele
PAYLINK_RUN_TIMEOUT_SECS = 300
PAYLINK_KEY = 'PAYLINK_STREAMTELE'
PAYLINK_HOST = 'secure.wayforpay.com'
STREAMTELE_LOGIN_URL = 'https://crm.streamtele.com/login'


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
    ApifyServiceSpec('didlogic', 'Didlogic', 'BALANCE_DIDLOGIC', 'SCREENSHOT_DIDLOGIC', 'DEBUG_DIDLOGIC_FAIL'),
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


async def _start_and_wait(client, timeout_secs: int, task_input: Optional[dict] = None) -> dict:
    """
    Запускает задачу и ждёт её окончания (с ограничением на стороне бота).
    Возвращает dict: run_id, status, kvs_id, error. Исключения не бросает.
    """
    out = {'run_id': None, 'status': None, 'kvs_id': None, 'error': None}
    bot_wait = timeout_secs + BOT_WAIT_MARGIN_SECS
    try:
        kwargs = {'run_timeout': timedelta(seconds=timeout_secs)}
        if task_input is not None:
            kwargs['task_input'] = task_input
        run = await client.task(SETTINGS.APIFY_ACTOR_ID).start(**kwargs)
    except Exception as e:
        out['error'] = f"не удалось запустить задачу: {e}"
        logger.error("Apify: %s", out['error'])
        return out

    out.update(run_id=run.id, status=run.status, kvs_id=run.default_key_value_store_id)
    run_client = client.run(run.id)
    try:
        finished = await asyncio.wait_for(run_client.wait_for_finish(), timeout=bot_wait)
        if finished is not None:
            out['status'] = finished.status
    except asyncio.TimeoutError:
        out['error'] = f"бот не дождался окончания запуска за {bot_wait} c"
        logger.error("Apify: %s, прерываю запуск %s", out['error'], run.id)
        try:
            out['status'] = (await run_client.abort()).status
        except Exception as e:
            logger.error("Apify: не удалось прервать запуск: %s", e)
    except Exception as e:
        out['error'] = f"ошибка ожидания запуска: {e}"
        logger.error("Apify: %s", out['error'])
        try:
            fresh = await run_client.get()
            if fresh is not None:
                out['status'] = fresh.status
        except Exception:
            pass

    logger.info("Apify: запуск %s завершён, статус %s", out['run_id'], out['status'])
    if out['status'] != 'SUCCEEDED' and not out['error']:
        out['error'] = f"запуск завершился со статусом {out['status']}"
    return out


async def _get_value(client, kvs_id: str, key: str) -> Any:
    try:
        record = await client.key_value_store(kvs_id).get_record(key)
    except Exception as e:
        logger.error("Apify: ошибка чтения записи %s: %s", key, e)
        return None
    return record.get('value') if record else None


async def _run_task() -> ApifyResult:
    result = _empty_result()

    if not SETTINGS.APIFY_TOKEN or not SETTINGS.APIFY_ACTOR_ID:
        result.error = "не заданы APIFY_TOKEN или APIFY_ACTOR_ID"
        logger.error("Apify: %s", result.error)
        return result

    client = _get_client()
    logger.info("Apify: запускаю задачу (таймаут %s c)...", SETTINGS.APIFY_RUN_TIMEOUT_SECS)
    run = await _start_and_wait(client, SETTINGS.APIFY_RUN_TIMEOUT_SECS)
    result.run_id, result.status, result.error = run['run_id'], run['status'], run['error']
    if run['kvs_id'] is None:
        return result
    kvs_id = run['kvs_id']

    # Читаем всё, что успело сохраниться, даже если запуск неуспешен
    async def get_value(key: str) -> Any:
        return await _get_value(client, kvs_id, key)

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


# --- Ссылка на оплату Streamtele ---

@dataclass
class PaylinkResult:
    ok: bool
    url: Optional[str] = None
    amount: Optional[int] = None
    error: Optional[str] = None
    run_id: Optional[str] = None
    status: Optional[str] = None


def validate_paylink(value: Any, amount: int) -> PaylinkResult:
    """Принимает ссылку только с ok: true, https://secure.wayforpay.com/... и совпадающей суммой."""
    if not isinstance(value, dict):
        return PaylinkResult(ok=False, error=f"нет записи {PAYLINK_KEY}")
    if value.get('ok') is not True:
        err = value.get('error')
        return PaylinkResult(ok=False, error=err.strip() if isinstance(err, str) and err.strip()
                             else "актор не смог создать ссылку")
    url = value.get('url')
    if not isinstance(url, str):
        return PaylinkResult(ok=False, error="актор не вернул ссылку")
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return PaylinkResult(ok=False, error="ссылка некорректна")
    if parts.scheme != 'https' or host != PAYLINK_HOST or parts.username or parts.password or port not in (None, 443):
        logger.warning("Apify: ссылка на оплату отклонена, хост %r", host)
        return PaylinkResult(ok=False, error="ссылка отклонена: адрес не secure.wayforpay.com")
    got = _parse_number(value.get('amount'))
    if got is None or got != amount:
        return PaylinkResult(ok=False, error=f"ссылка отклонена: сумма {value.get('amount')!r} вместо {amount}")
    return PaylinkResult(ok=True, url=url.strip(), amount=amount)


async def fetch_streamtele_paylink(amount: int) -> PaylinkResult:
    """
    Отдельный запуск задачи в режиме paylink: актор создаёт заявку на пополнение
    и пишет PAYLINK_STREAMTELE. Каждый вызов = новая заявка в кабинете.
    Использует ту же блокировку, что и проверка балансов. Исключений не бросает.
    """
    async with _lock:
        try:
            return await _run_paylink(amount)
        except Exception as e:
            logger.exception("Apify paylink: непредвиденная ошибка")
            return PaylinkResult(ok=False, error=f"непредвиденная ошибка: {e}")


async def _run_paylink(amount: int) -> PaylinkResult:
    if not SETTINGS.APIFY_TOKEN or not SETTINGS.APIFY_ACTOR_ID:
        return PaylinkResult(ok=False, error="не заданы APIFY_TOKEN или APIFY_ACTOR_ID")
    client = _get_client()

    # Берём сохранённый input задачи и меняем только сайт и режим:
    # не зависим от того, как Apify объединяет поля при переопределении.
    try:
        task_input = dict(await client.task(SETTINGS.APIFY_ACTOR_ID).get_input() or {})
    except Exception as e:
        return PaylinkResult(ok=False, error=f"не удалось прочитать input задачи: {e}")
    task_input['startUrls'] = [{'url': STREAMTELE_LOGIN_URL, 'userData': {'label': 'STREAMTELE'}}]
    task_input['customData'] = {'action': 'paylink', 'amount': amount}

    logger.info("Apify paylink: запускаю (сумма %s, таймаут %s c)...", amount, PAYLINK_RUN_TIMEOUT_SECS)
    run = await _start_and_wait(client, PAYLINK_RUN_TIMEOUT_SECS, task_input=task_input)
    value = await _get_value(client, run['kvs_id'], PAYLINK_KEY) if run['kvs_id'] else None

    result = validate_paylink(value, amount)
    result.run_id, result.status = run['run_id'], run['status']
    if not result.ok and value is None and run['error']:
        result.error = f"{result.error} (Apify: {run['error']})"
    logger.info("Apify paylink: ok=%s, ошибка=%s", result.ok, result.error)
    return result
