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
    "ZADARMA_KEY": "", "ZADARMA_SECRET": "", "DIDWW_KEY": "",
    "MAKE_API_KEY": "", "MAKE_ORG_ID": "", "WAZZUP_TOKEN": "",
    "CALLII_DAILY_COST": "2.2", "WAZZUP_DAILY_COST": "400",
    "THRESHOLD_CALLII": "10", "THRESHOLD_WAZZUP": "600", "THRESHOLD_STREAMTELE": "1500",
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
        self.messages = []
        self.photos = []
        self.fail = False

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text))

    async def send_photo(self, chat_id, photo, caption=None, **kwargs):
        if self.fail:
            raise RuntimeError("telegram down")
        self.photos.append((chat_id, caption))


class FakeApify:
    """Вместо ApifyClientAsync: отдаёт заданные записи и статус."""
    def __init__(self, records, status="SUCCEEDED", wait_event=None):
        self.records = records
        self.status = status
        self.wait_event = wait_event
        self.starts = 0
        self.start_kwargs = None

    def task(self, task_id):
        fake = self

        class _Task:
            async def start(self, **kwargs):
                fake.starts += 1
                fake.start_kwargs = kwargs
                return SimpleNamespace(id=f"run{fake.starts}", status="RUNNING",
                                       default_key_value_store_id="kvs1")
        return _Task()

    def run(self, run_id):
        fake = self

        class _Run:
            async def wait_for_finish(self):
                if fake.wait_event is not None:
                    await fake.wait_event.wait()
                return SimpleNamespace(id=run_id, status=fake.status, default_key_value_store_id="kvs1")

            async def abort(self):
                return SimpleNamespace(id=run_id, status="ABORTED", default_key_value_store_id="kvs1")

            async def get(self):
                return SimpleNamespace(id=run_id, status=fake.status, default_key_value_store_id="kvs1")
        return _Run()

    def key_value_store(self, kvs_id):
        fake = self

        class _Kvs:
            async def get_record(self, key):
                if key not in fake.records:
                    return None
                return {"key": key, "value": fake.records[key], "content_type": "x"}
        return _Kvs()


PNG = b"\x89PNG\r\n\x1a\nfake"


def make_records(callii=98.65, wazzup=1881.76, streamtele=677.42,
                 sub_end="2026-09-29", sub_status="Истекла"):
    rec = {}
    for key, val, cur in (("CALLII", callii, "USD"), ("WAZZUP", wazzup, "RUB"), ("STREAMTELE", streamtele, "UAH")):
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
    return sf
