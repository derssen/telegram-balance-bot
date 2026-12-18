"""
Тестовое окружение: подменяем переменные до импорта config,
чтобы тесты не трогали рабочую БД, Telegram, Apify и внешние API.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_CHAT_ID = -1001234567890

os.environ.update({
    "BOT_TOKEN": "123456:TEST",
    "TARGET_CHAT_ID": str(TEST_CHAT_ID),
    "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
    "APIFY_TOKEN": "test-token",
    "APIFY_ACTOR_ID": "test-task",
    "APIFY_RUN_TIMEOUT_SECS": "600",
    "SCREENSHOT_MODE": "always",
    "DISABLED_SERVICES": "",
    "ZADARMA_KEY": "", "ZADARMA_SECRET": "", "DIDWW_KEY": "",
    "MAKE_API_KEY": "", "MAKE_ORG_ID": "", "WAZZUP_TOKEN": "",
    "CALLII_DAILY_COST": "2.2", "WAZZUP_DAILY_COST": "400",
    "THRESHOLD_CALLII": "10", "THRESHOLD_WAZZUP": "600", "THRESHOLD_STREAMTELE": "100",
    "THRESHOLD_DIDLOGIC": "10", "STREAMTELE_TOPUP_AMOUNT": "1500",
    "THRESHOLD_DIDWW": "45", "THRESHOLD_ZADARMA": "10", "THRESHOLD_MAKE": "2000",
})

import asyncio  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from db.models import init_db, initialize_services  # noqa: E402
import services.apify_export as apify_export  # noqa: E402


class FakeBot:
    """Вместо Telegram: запоминает сообщения."""
    def __init__(self):
        self.id = 1
        self.messages = []
        self.markups = []
        self.photos = []
        self.fail = False

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        if self.fail:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text))
        self.markups.append(reply_markup)

    async def send_photo(self, chat_id, photo, caption=None, **kwargs):
        if self.fail:
            raise RuntimeError("telegram down")
        self.photos.append((chat_id, caption))


SAVED_TASK_INPUT = {
    "startUrls": [{"url": "https://my.callii.com/login"}, {"url": "https://crm.streamtele.com/login"}],
    "pageFunction": "async function pageFunction(context) {}",
    "pageFunctionTimeoutSecs": 300,
    "customData": {},
}


class FakeApify:
    """
    Вместо ApifyClientAsync: обычный запуск отдаёт records/status,
    запуск с customData.action == 'paylink' отдаёт paylink_records/paylink_status.
    """
    def __init__(self, records, status="SUCCEEDED", wait_event=None,
                 paylink=None, paylink_status="SUCCEEDED", paylink_wait=None):
        self.records = records
        self.status = status
        self.wait_event = wait_event
        self.paylink_records = {} if paylink is None else {"PAYLINK_STREAMTELE": paylink}
        self.paylink_status = paylink_status
        self.paylink_wait = paylink_wait
        self.starts = 0            # обычные запуски
        self.paylink_starts = 0    # запуски paylink
        self.start_kwargs = None
        self.paylink_kwargs = None
        self.events = []           # порядок событий: start/finish/paylink_start/paylink_finish
        self._runs = {}

    def task(self, task_id):
        fake = self

        class _Task:
            async def get_input(self):
                return dict(SAVED_TASK_INPUT)

            async def start(self, **kwargs):
                ti = kwargs.get("task_input") or {}
                is_pay = (ti.get("customData") or {}).get("action") == "paylink"
                if is_pay:
                    fake.paylink_starts += 1
                    fake.paylink_kwargs = kwargs
                    run_id = f"pay{fake.paylink_starts}"
                    fake.events.append("paylink_start")
                else:
                    fake.starts += 1
                    fake.start_kwargs = kwargs
                    run_id = f"run{fake.starts}"
                    fake.events.append("start")
                fake._runs[run_id] = is_pay
                return SimpleNamespace(id=run_id, status="RUNNING", default_key_value_store_id=f"kvs-{run_id}")
        return _Task()

    def run(self, run_id):
        fake = self
        is_pay = fake._runs.get(run_id, False)
        status = (lambda: fake.paylink_status) if is_pay else (lambda: fake.status)

        class _Run:
            async def wait_for_finish(self):
                ev = fake.paylink_wait if is_pay else fake.wait_event
                if ev is not None:
                    await ev.wait()
                fake.events.append("paylink_finish" if is_pay else "finish")
                return SimpleNamespace(id=run_id, status=status(), default_key_value_store_id=f"kvs-{run_id}")

            async def abort(self):
                return SimpleNamespace(id=run_id, status="ABORTED", default_key_value_store_id=f"kvs-{run_id}")

            async def get(self):
                return SimpleNamespace(id=run_id, status=status(), default_key_value_store_id=f"kvs-{run_id}")
        return _Run()

    def key_value_store(self, kvs_id):
        fake = self
        is_pay = kvs_id.startswith("kvs-pay")

        class _Kvs:
            async def get_record(self, key):
                src = fake.paylink_records if is_pay else fake.records
                if key not in src:
                    return None
                return {"key": key, "value": src[key], "content_type": "x"}
        return _Kvs()


PNG = b"\x89PNG\r\n\x1a\nfake"


GOOD_PAYLINK = {"ok": True, "url": "https://secure.wayforpay.com/page?vkh=abc123", "amount": 1500,
                "currency": "UAH", "createdAt": "2026-12-17T02:10:00Z"}


def make_records(callii=98.65, wazzup=1881.76, streamtele=677.42, didlogic=64.38,
                 sub_end="2026-09-29", sub_status="Истекла"):
    rec = {}
    for key, val, cur in (("CALLII", callii, "USD"), ("WAZZUP", wazzup, "RUB"),
                          ("STREAMTELE", streamtele, "UAH"), ("DIDLOGIC", didlogic, "USD")):
        if val is None:
            continue
        rec[f"BALANCE_{key}"] = {"ok": True, "balance": val, "currency": cur, "raw": str(val),
                                 "checkedAt": "2026-12-17T02:03:04.000Z"}
        rec[f"SCREENSHOT_{key}"] = PNG
    if "BALANCE_WAZZUP" in rec:
        rec["BALANCE_WAZZUP"].update({"subscriptionEnd": sub_end, "subscriptionStatus": sub_status,
                                      "subscriptionsFound": 1})
    return rec


@pytest.fixture
def bot():
    return FakeBot()


@pytest.fixture(autouse=True)
def reset_apify_state(monkeypatch):
    monkeypatch.setattr(apify_export, "_last_result", None)
    monkeypatch.setattr(apify_export, "_last_finished_mono", 0.0)
    monkeypatch.setattr(apify_export, "_lock", asyncio.Lock())
    # Никогда не ходим в реальный Apify
    monkeypatch.setattr(apify_export, "_get_client", lambda: pytest.fail("реальный Apify в тесте"))
    import services.streamtele_pay as sp
    monkeypatch.setattr(sp, "_busy", False)
    monkeypatch.setattr(sp, "_last_started", None)


@pytest.fixture(autouse=True)
def no_real_api(monkeypatch):
    import services.monitor as monitor

    async def fake_read_api_services():
        return {}
    monkeypatch.setattr(monitor, "read_api_services", fake_read_api_services)


@pytest.fixture
def use_apify(monkeypatch):
    def _install(fake):
        monkeypatch.setattr(apify_export, "_get_client", lambda: fake)
        return fake
    return _install


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    sf = await init_db(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite3'}")
    await initialize_services(sf)
    yield sf
    await sf.kw["bind"].dispose()


@pytest.fixture(autouse=True)
def detach_routers():
    """Роутеры модульные: в тестах setup_dispatcher вызывается много раз."""
    from handlers import balance, streamtele
    for r in (balance.router, streamtele.router):
        r._parent_router = None
    yield
    for r in (balance.router, streamtele.router):
        r._parent_router = None
