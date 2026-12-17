import asyncio
import shutil
import sqlite3
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.future import select

from conftest import FakeApify, TEST_CHAT_ID, make_records, PNG
from db.models import Service, init_db, initialize_services
from handlers.balance import get_balance_report_text, handle_balance_command
from scheduler.jobs import check_apify_balances, send_morning_report
from services.monitor import Reading
import services.monitor as monitor


async def get(sf, name):
    async with sf() as s:
        return (await s.execute(select(Service).where(Service.name == name))).scalar_one()


async def set_fields(sf, name, **fields):
    async with sf() as s:
        svc = (await s.execute(select(Service).where(Service.name == name))).scalar_one()
        for k, v in fields.items():
            setattr(svc, k, v)
        await s.commit()


def low_alerts(bot, name):
    return [t for _, t in bot.messages if "Низкий баланс" in t and name in t]


# 1. Все три баланса прочитаны
async def test_all_three_read(bot, session_factory, use_apify, monkeypatch):
    async def fake_api():
        return {
            "Zadarma": Reading(ok=True, balance=25.40),
            "DIDWW": Reading(ok=True, balance=61.0),
            "Make": Reading(ok=True, balance=14200, reset_at=datetime(2027, 1, 3, 4, 0)),
        }
    monkeypatch.setattr(monitor, "read_api_services", fake_api)
    use_apify(FakeApify(make_records()))

    await send_morning_report(bot, session_factory)

    report = [t for _, t in bot.messages if t.startswith("💰")]
    assert len(report) == 1
    text = report[0]
    expected = [
        "🟢 Zadarma: $25.40",
        "🟢 DIDWW: $61.00",
        "🟢 Make: 14 200 ⚡ (сброс 03.01.2027)",
        "🔴 Streamtele: ₴677.42 (порог ₴1500)",
        "🟢 Callii: $98.65, хватит примерно на 44 дня",
        "🟢 Wazzup, баланс номера: ₽1 881.76, хватит примерно на 4 дня",
        "🔴 Wazzup, подписка: истекла 29.09.2026",
    ]
    lines = text.split("\n")
    for line in expected:
        assert line in lines, f"нет строки {line!r} в\n{text}"
    assert lines[2:] == expected  # порядок

    assert (await get(session_factory, "Callii")).last_balance == 98.65
    assert (await get(session_factory, "Wazzup24 Баланс номера")).last_balance == 1881.76
    st = await get(session_factory, "Streamtele")
    assert st.last_balance == 677.42
    assert st.balance_updated_at == datetime(2026, 12, 17, 10, 3, 4)  # checkedAt в Asia/Makassar
    sub = await get(session_factory, "Wazzup24 Подписка")
    assert sub.subscription_end == date(2026, 9, 29) and sub.subscription_status == "Истекла"
    # SCREENSHOT_MODE=always: три скриншота после текста
    assert len(bot.photos) == 3
    assert all(chat == TEST_CHAT_ID for chat, _ in bot.messages + bot.photos)


# 2. Порог Streamtele: одно оповещение, без повтора, снова после восстановления и падения
async def test_streamtele_threshold_cycle(bot, session_factory, use_apify):
    fake = use_apify(FakeApify(make_records(streamtele=677.42)))
    await check_apify_balances(bot, session_factory)
    assert len(low_alerts(bot, "Streamtele")) == 1
    alert = low_alerts(bot, "Streamtele")[0]
    assert "₴677.42" in alert and "₴1500" in alert

    await check_apify_balances(bot, session_factory)
    assert len(low_alerts(bot, "Streamtele")) == 1  # без повтора

    fake.records = make_records(streamtele=2000)
    await check_apify_balances(bot, session_factory)
    assert len(low_alerts(bot, "Streamtele")) == 1
    assert (await get(session_factory, "Streamtele")).low_balance_alert_sent is False

    fake.records = make_records(streamtele=900)
    await check_apify_balances(bot, session_factory)
    assert len(low_alerts(bot, "Streamtele")) == 2


async def test_alert_flag_only_after_successful_send(bot, session_factory, use_apify):
    use_apify(FakeApify(make_records(streamtele=500)))
    bot.fail = True
    await check_apify_balances(bot, session_factory)
    assert (await get(session_factory, "Streamtele")).low_balance_alert_sent is False
    bot.fail = False
    await check_apify_balances(bot, session_factory)
    assert len(low_alerts(bot, "Streamtele")) == 1
    assert (await get(session_factory, "Streamtele")).low_balance_alert_sent is True


# 3. ok:false и отсутствующая запись
async def test_failed_and_missing_records_keep_old_balance(bot, session_factory, use_apify):
    old_time = datetime(2026, 12, 16, 18, 0)
    await set_fields(session_factory, "Callii", last_balance=5.0, balance_updated_at=old_time)
    await set_fields(session_factory, "Streamtele", last_balance=100.0, balance_updated_at=old_time)

    records = make_records(streamtele=None)
    records["BALANCE_CALLII"] = {"ok": False, "balance": None, "currency": "USD", "raw": None,
                                 "checkedAt": "2026-12-17T02:00:00Z",
                                 "error": "login_failed: <form> не найден"}
    use_apify(FakeApify(records))
    await check_apify_balances(bot, session_factory)

    callii = await get(session_factory, "Callii")
    st = await get(session_factory, "Streamtele")
    assert callii.last_balance == 5.0 and callii.balance_updated_at == old_time
    assert st.last_balance == 100.0 and st.balance_updated_at == old_time
    assert "login_failed" in callii.last_check_error
    assert "BALANCE_STREAMTELE" in st.last_check_error
    assert low_alerts(bot, "Callii") == [] and low_alerts(bot, "Streamtele") == []

    errors = [t for _, t in bot.messages if "Не удалось прочитать" in t]
    assert len(errors) == 1
    assert "Callii" in errors[0] and "Streamtele" in errors[0]
    assert "&lt;form&gt;" in errors[0]  # HTML экранирован

    # Повторная неудача — без нового сообщения
    await check_apify_balances(bot, session_factory)
    assert len([t for _, t in bot.messages if "Не удалось прочитать" in t]) == 1

    # Отчёт показывает ⚪ с последним значением и причиной
    async with session_factory() as s:
        text = await get_balance_report_text(s)
    assert "⚪ Callii: не прочитан ($5.00 от 16.12.2026 18:00), login_failed: &lt;form&gt; не найден" in text

    # Восстановление отмечается в ближайшем отчёте, и только в нём
    use_apify(FakeApify(make_records(callii=50, streamtele=3000)))
    await send_morning_report(bot, session_factory)
    report = [t for _, t in bot.messages if t.startswith("💰")][-1]
    assert "🟢 Callii: $50.00, хватит примерно на 22 дня ✅ чтение восстановлено" in report
    async with session_factory() as s:
        assert "восстановлено" not in await get_balance_report_text(s)


# 4. TIMED-OUT с двумя записями из трёх
async def test_timed_out_partial(bot, session_factory, use_apify):
    use_apify(FakeApify(make_records(callii=None), status="TIMED-OUT"))
    result = await check_apify_balances(bot, session_factory)

    assert result.status == "TIMED-OUT"
    assert result.services["wazzup"].ok and result.services["streamtele"].ok
    assert not result.services["callii"].ok
    assert "TIMED-OUT" in result.services["callii"].error
    assert (await get(session_factory, "Streamtele")).last_balance == 677.42
    assert (await get(session_factory, "Wazzup24 Баланс номера")).last_balance == 1881.76
    callii = await get(session_factory, "Callii")
    assert callii.balance_updated_at is None and callii.last_check_error

    async with session_factory() as s:
        text = await get_balance_report_text(s)
    assert "⚪ Callii: нет данных" in text


# 5. Подписка Wazzup истекла: одно оповещение на дату
async def test_subscription_expired_alert_once(bot, session_factory, use_apify):
    fake = use_apify(FakeApify(make_records(wazzup=5000)))
    await check_apify_balances(bot, session_factory)
    await check_apify_balances(bot, session_factory)
    subs = [t for _, t in bot.messages if "Подписка Wazzup" in t]
    assert len(subs) == 1 and "истекла" in subs[0] and "29.09.2026" in subs[0]
    sub = await get(session_factory, "Wazzup24 Подписка")
    assert sub.subscription_alert_for == date(2026, 9, 29)
    assert not low_alerts(bot, "подписка")  # порог по балансу для подписки не проверяется

    # Новая дата окончания, до которой > 3 дней: оповещения нет
    fake.records = make_records(wazzup=5000, sub_end="2099-01-01", sub_status="Активна")
    await check_apify_balances(bot, session_factory)
    assert len([t for _, t in bot.messages if "Подписка Wazzup" in t]) == 1


# 6. Миграция на копии рабочей БД дважды
async def test_migration_twice_on_prod_copy(tmp_path):
    backups = sorted(Path.home().glob("backups/telegram-balance-bot_*/bot_db_*.sqlite3"))
    if not backups:
        pytest.skip("нет копии рабочей БД")
    db = tmp_path / "copy.sqlite3"
    shutil.copy(backups[-1], db)

    def snapshot():
        con = sqlite3.connect(db)
        rows = con.execute("SELECT id, name, last_balance, currency, daily_cost, monthly_fee, "
                           "next_alert_date, next_monthly_alert, last_alert_at FROM services ORDER BY id").fetchall()
        flags = dict(con.execute("SELECT name, low_balance_alert_sent FROM services").fetchall())
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        cols = {r[1] for r in con.execute("PRAGMA table_info(services)")}
        con.close()
        return rows, flags, ver, cols

    before, flags_before, _, _ = snapshot()

    sf = await init_db(f"sqlite+aiosqlite:///{db}")
    await initialize_services(sf)
    after1, flags1, ver1, cols1 = snapshot()
    assert after1 == before  # данные не потеряны
    assert ver1 == 1
    assert {"balance_updated_at", "last_check_error", "subscription_end", "subscription_status",
            "subscription_alert_for"} <= cols1
    for name in ("Callii", "Streamtele", "Wazzup24 Баланс номера", "Wazzup24 Подписка"):
        assert flags1[name] == 0
    assert flags1["Zadarma"] == flags_before["Zadarma"]  # прочие флаги не трогаем

    # Флаг выставлен уже по реальному балансу — повторный старт не должен его сбросить
    con = sqlite3.connect(db)
    con.execute("UPDATE services SET low_balance_alert_sent = 1 WHERE name = 'Streamtele'")
    con.commit()
    con.close()

    await initialize_services(sf)
    after2, flags2, ver2, cols2 = snapshot()
    assert after2 == before and ver2 == 1 and cols2 == cols1
    assert flags2["Streamtele"] == 1


# 7. Доступ только из TARGET_CHAT_ID
async def test_target_chat_filter():
    from aiogram import types
    from main import TargetChatFilter

    called = []

    async def handler(event, data):
        called.append(event)
        return "ok"

    mw = TargetChatFilter()
    chat = lambda cid: types.Chat(id=cid, type="private")  # noqa: E731
    msg = lambda cid: types.Message(message_id=1, date=datetime.now(), chat=chat(cid), text="/balance")  # noqa: E731
    user = types.User(id=1, is_bot=False, first_name="x")

    assert await mw(handler, msg(42), {}) is None
    assert called == []
    assert await mw(handler, msg(TEST_CHAT_ID), {}) == "ok"
    assert len(called) == 1

    cb_foreign = types.CallbackQuery(id="1", from_user=user, chat_instance="c", message=msg(42), data="x")
    cb_ok = types.CallbackQuery(id="2", from_user=user, chat_instance="c", message=msg(TEST_CHAT_ID), data="x")
    assert await mw(handler, cb_foreign, {}) is None
    assert await mw(handler, cb_ok, {}) == "ok"
    assert len(called) == 2


async def test_dispatcher_ignores_foreign_chat(session_factory):
    """Полный путь через Dispatcher: чужой /balance не обрабатывается."""
    from aiogram import types
    from main import setup_dispatcher

    dp = setup_dispatcher(session_factory)
    answered = []

    async def fake_answer(self, text, **kw):
        answered.append(self.chat.id)

    from unittest.mock import patch
    with patch.object(types.Message, "answer", fake_answer):
        for cid in (42, TEST_CHAT_ID):
            upd = types.Update(update_id=cid & 0xFFFF, message=types.Message(
                message_id=1, date=datetime.now(), chat=types.Chat(id=cid, type="group"), text="/balance"))
            await dp.feed_update(SimpleNamespace(id=1), upd)
    assert answered == [TEST_CHAT_ID]


# 8. Во время ожидания Apify бот отвечает на /balance
async def test_balance_responsive_during_apify(bot, session_factory, use_apify):
    gate = asyncio.Event()
    fake = use_apify(FakeApify(make_records(), wait_event=gate))
    job = asyncio.create_task(check_apify_balances(bot, session_factory))
    await asyncio.sleep(0.05)
    assert fake.starts == 1 and not job.done()

    answers = []

    class Msg:
        async def answer(self, text, **kw):
            answers.append(text)

    async with session_factory() as s:
        await asyncio.wait_for(handle_balance_command(Msg(), s, bot), timeout=2)
    assert len(answers) == 1 and answers[0].startswith("💰")
    assert not job.done()

    gate.set()
    await asyncio.wait_for(job, timeout=2)


# Дополнительно
async def test_single_apify_run_for_concurrent_calls(bot, session_factory, use_apify):
    gate = asyncio.Event()
    fake = use_apify(FakeApify(make_records(), wait_event=gate))
    t1 = asyncio.create_task(check_apify_balances(bot, session_factory))
    t2 = asyncio.create_task(check_apify_balances(bot, session_factory))
    await asyncio.sleep(0.05)
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert fake.starts == 1 and r1 is r2
    assert fake.start_kwargs["run_timeout"].total_seconds() == 600


async def test_screenshot_modes(bot, use_apify):
    from scheduler.jobs import send_screenshots
    from services.apify_export import fetch_apify_balances

    records = make_records()
    records["BALANCE_STREAMTELE"] = {"ok": False, "balance": None, "currency": "UAH", "error": "звонок"}
    del records["SCREENSHOT_STREAMTELE"]
    records["DEBUG_STREAMTELE_FAIL"] = PNG
    use_apify(FakeApify(records))
    result = await fetch_apify_balances()

    await send_screenshots(bot, result, mode="never")
    assert bot.photos == []
    await send_screenshots(bot, result, mode="fallback")
    assert len(bot.photos) == 1 and "ошибка входа" in bot.photos[0][1]
    bot.photos.clear()
    await send_screenshots(bot, result, mode="always")
    assert len(bot.photos) == 3


async def test_apify_start_failure_marks_all_unread(bot, session_factory, use_apify):
    class Broken(FakeApify):
        def task(self, task_id):
            class _T:
                async def start(self, **kw):
                    raise RuntimeError("401 Unauthorized")
            return _T()
    use_apify(Broken({}))
    await check_apify_balances(bot, session_factory)
    for name in ("Callii", "Streamtele", "Wazzup24 Баланс номера", "Wazzup24 Подписка"):
        assert "401" in (await get(session_factory, name)).last_check_error
    assert len([t for _, t in bot.messages if "Не удалось прочитать" in t]) == 1
