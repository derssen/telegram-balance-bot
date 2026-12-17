import asyncio
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import types
from sqlalchemy.future import select

from conftest import FakeApify, GOOD_PAYLINK, SAVED_TASK_INPUT, TEST_CHAT_ID, make_records
from db.models import Service, init_db, initialize_services
from handlers import streamtele as streamtele_handlers
from handlers.balance import get_balance_report_text, handle_balance_command
from scheduler.jobs import check_apify_balances, send_morning_report
from services.apify_export import validate_paylink
from services.streamtele_pay import CABINET_URL, CALLBACK_NEW_LINK


async def get(sf, name):
    async with sf() as s:
        return (await s.execute(select(Service).where(Service.name == name))).scalar_one()


async def set_fields(sf, name, **fields):
    async with sf() as s:
        svc = (await s.execute(select(Service).where(Service.name == name))).scalar_one()
        for k, v in fields.items():
            setattr(svc, k, v)
        await s.commit()


def alerts(bot, name):
    return [(t, m) for (_, t), m in zip(bot.messages, bot.markups) if "Низкий баланс" in t and name in t]


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


# 1. Didlogic
async def test_didlogic_balance_report_and_threshold(bot, session_factory, use_apify):
    fake = use_apify(FakeApify(make_records(didlogic=64.38)))
    await check_apify_balances(bot, session_factory)
    d = await get(session_factory, "Didlogic")
    assert d.last_balance == 64.38 and d.currency == "USD" and d.monthly_fee == 8.0
    assert alerts(bot, "Didlogic") == []

    async with session_factory() as s:
        lines = (await get_balance_report_text(s)).split("\n")
    names = [l.split(" ", 1)[1].split(":")[0] for l in lines[2:]]
    assert names.index("Didlogic") == names.index("DIDWW") + 1  # рядом с DIDWW, это разные строки
    assert "🟢 Didlogic: $64.38" in lines
    assert any(l.startswith("⚪ DIDWW") for l in lines)  # DIDWW не подменён значением Didlogic

    fake.records = make_records(didlogic=7.5)
    await check_apify_balances(bot, session_factory)
    found = alerts(bot, "Didlogic")
    assert len(found) == 1 and "$7.50 (порог $10)" in found[0][0]
    assert fake.paylink_starts == 0  # ссылка только для Streamtele
    await check_apify_balances(bot, session_factory)
    assert len(alerts(bot, "Didlogic")) == 1


# 2. Streamtele 677.42 при пороге 100: старый флаг сброшен, оповещения нет
async def test_streamtele_old_flag_reset_at_new_threshold(bot, session_factory, use_apify):
    await set_fields(session_factory, "Streamtele", low_balance_alert_sent=True, last_balance=677.42)
    fake = use_apify(FakeApify(make_records(streamtele=677.42), paylink=GOOD_PAYLINK))
    await check_apify_balances(bot, session_factory)
    assert alerts(bot, "Streamtele") == []
    assert fake.paylink_starts == 0
    assert (await get(session_factory, "Streamtele")).low_balance_alert_sent is False

    # и при падении ниже 100 оповещение придёт
    fake.records = make_records(streamtele=95.10)
    await check_apify_balances(bot, session_factory)
    assert len(alerts(bot, "Streamtele")) == 1


# 3. 95.10: один paylink, одно сообщение с кнопками; 90: ничего
async def test_streamtele_paylink_on_crossing(bot, session_factory, use_apify):
    fake = use_apify(FakeApify(make_records(streamtele=95.10), paylink=GOOD_PAYLINK))
    await check_apify_balances(bot, session_factory)

    assert fake.paylink_starts == 1 and fake.starts == 1
    # ссылка запускается после окончания обычной проверки
    assert fake.events == ["start", "finish", "paylink_start", "paylink_finish"]
    kw = fake.paylink_kwargs
    assert kw["run_timeout"].total_seconds() == 300
    ti = kw["task_input"]
    assert ti["startUrls"] == [{"url": "https://crm.streamtele.com/login", "userData": {"label": "STREAMTELE"}}]
    assert ti["customData"] == {"action": "paylink", "amount": 1500}
    assert ti["pageFunction"] == SAVED_TASK_INPUT["pageFunction"]  # остальное из сохранённой задачи

    found = alerts(bot, "Streamtele")
    assert len(found) == 1
    text, markup = found[0]
    assert text == ("⚠️ <b>Низкий баланс: Streamtele</b>\n"
                    "Остаток: ₴95.10 (порог ₴100)\n"
                    "Пополнение на ₴1500, комиссия WayForPay добавится при оплате.")
    pay, new = buttons(markup)
    assert pay.text == "💳 Оплатить" and pay.url == GOOD_PAYLINK["url"]
    assert new.text == "🔄 Новая ссылка" and new.callback_data == CALLBACK_NEW_LINK
    assert (await get(session_factory, "Streamtele")).low_balance_alert_sent is True

    fake.records = make_records(streamtele=90)
    n_msgs = len(bot.messages)
    await check_apify_balances(bot, session_factory)
    assert fake.paylink_starts == 1 and len(bot.messages) == n_msgs


async def test_morning_report_crossing_sends_link_after_report(bot, session_factory, use_apify):
    fake = use_apify(FakeApify(make_records(streamtele=95.10), paylink=GOOD_PAYLINK))
    await asyncio.wait_for(send_morning_report(bot, session_factory), timeout=5)  # нет взаимной блокировки
    texts = [t for _, t in bot.messages]
    report_i = next(i for i, t in enumerate(texts) if t.startswith("💰"))
    alert_i = next(i for i, t in enumerate(texts) if "Низкий баланс: Streamtele" in t)
    assert report_i < alert_i and fake.paylink_starts == 1

    # следующий отчёт при том же низком балансе ссылку не запрашивает
    await send_morning_report(bot, session_factory)
    assert fake.paylink_starts == 1


# 4. Ошибки paylink: оповещение со ссылкой на кабинет, повторного запуска нет
@pytest.mark.parametrize("paylink, status, reason", [
    ({"ok": False, "url": None, "error": "Не найдено: поле суммы.", "createdAt": "x"}, "SUCCEEDED",
     "Не найдено: поле суммы."),
    (None, "TIMED-OUT", "TIMED-OUT"),
    (None, "SUCCEEDED", "нет записи PAYLINK_STREAMTELE"),
])
async def test_paylink_failure_still_alerts(bot, session_factory, use_apify, paylink, status, reason):
    fake = use_apify(FakeApify(make_records(streamtele=95.10), paylink=paylink, paylink_status=status))
    await check_apify_balances(bot, session_factory)
    found = alerts(bot, "Streamtele")
    assert len(found) == 1
    text, markup = found[0]
    assert reason in text and CABINET_URL in text and "₴95.10 (порог ₴100)" in text
    assert [b.url for b in buttons(markup) if b.url] == [CABINET_URL]
    assert fake.paylink_starts == 1

    await check_apify_balances(bot, session_factory)
    assert fake.paylink_starts == 1 and len(alerts(bot, "Streamtele")) == 1


async def test_paylink_bot_side_timeout(bot, session_factory, use_apify, monkeypatch):
    import services.apify_export as ax
    monkeypatch.setattr(ax, "PAYLINK_RUN_TIMEOUT_SECS", 0)
    monkeypatch.setattr(ax, "BOT_WAIT_MARGIN_SECS", 0.05)
    fake = use_apify(FakeApify(make_records(streamtele=95.10), paylink=None,
                               paylink_wait=asyncio.Event()))  # не завершится сам, записи нет
    await asyncio.wait_for(check_apify_balances(bot, session_factory), timeout=5)
    text, _ = alerts(bot, "Streamtele")[0]
    assert "не дождался" in text and CABINET_URL in text
    assert fake.paylink_starts == 1


# 5. Проверка ссылки
@pytest.mark.parametrize("url", [
    "https://secure.wayforpay.com.evil.com/page?vkh=1",
    "http://secure.wayforpay.com/page?vkh=1",
    "https://secure.wayforpay.com@evil.com/page?vkh=1",
    "https://evil.com/?u=https://secure.wayforpay.com/page",
    "https://secure.wayforpay.com:8443/page?vkh=1",
    "javascript:alert(1)",
])
def test_paylink_rejects_foreign_urls(url):
    r = validate_paylink({**GOOD_PAYLINK, "url": url}, 1500)
    assert not r.ok and r.url is None


def test_paylink_validation_rules():
    assert validate_paylink(GOOD_PAYLINK, 1500).ok
    assert validate_paylink({**GOOD_PAYLINK, "url": "https://SECURE.wayforpay.com/page?vkh=1"}, 1500).ok
    assert not validate_paylink({**GOOD_PAYLINK, "amount": 15000}, 1500).ok
    assert not validate_paylink({**GOOD_PAYLINK, "amount": None}, 1500).ok
    assert not validate_paylink({**GOOD_PAYLINK, "ok": False}, 1500).ok
    assert not validate_paylink(None, 1500).ok


async def test_foreign_host_not_sent(bot, session_factory, use_apify):
    evil = {**GOOD_PAYLINK, "url": "https://secure.wayforpay.com.evil.com/page?vkh=1"}
    use_apify(FakeApify(make_records(streamtele=95.10), paylink=evil))
    await check_apify_balances(bot, session_factory)
    text, markup = alerts(bot, "Streamtele")[0]
    assert "evil.com" not in text and all("evil" not in (b.url or "") for b in buttons(markup))
    assert "secure.wayforpay.com" in text and CABINET_URL in text


# 6. Кнопка «Новая ссылка»
def _callback_update(chat_id, uid):
    msg = types.Message(message_id=1, date=datetime.now(), chat=types.Chat(id=chat_id, type="group"), text="x")
    cb = types.CallbackQuery(id=str(uid), from_user=types.User(id=1, is_bot=False, first_name="x"),
                             chat_instance="c", message=msg, data=CALLBACK_NEW_LINK)
    return types.Update(update_id=uid, callback_query=cb)


async def test_new_link_button(bot, session_factory, use_apify):
    from main import setup_dispatcher
    gate = asyncio.Event()
    fake = use_apify(FakeApify(make_records(streamtele=95.10), paylink=GOOD_PAYLINK, paylink_wait=gate))
    await set_fields(session_factory, "Streamtele", last_balance=95.10, balance_updated_at=datetime(2026, 12, 17, 10, 0))
    dp = setup_dispatcher(session_factory)
    answers = []

    async def fake_answer(self, text=None, show_alert=None, **kw):
        answers.append((self.message.chat.id, text))

    with patch.object(types.CallbackQuery, "answer", fake_answer):
        # чужой чат: игнор
        await dp.feed_update(bot, _callback_update(42, 1))
        assert answers == [] and fake.paylink_starts == 0

        # свой чат: сразу ответ, ссылка готовится в фоне
        await asyncio.wait_for(dp.feed_update(bot, _callback_update(TEST_CHAT_ID, 2)), timeout=1)
        assert answers[-1] == (TEST_CHAT_ID, "Готовлю ссылку, 1–2 минуты")
        await asyncio.sleep(0.05)
        assert fake.paylink_starts == 1

        # параллельное нажатие во время подготовки: отказ, нового запуска нет
        await dp.feed_update(bot, _callback_update(TEST_CHAT_ID, 3))
        assert "уже готовится" in answers[-1][1]

        # бот отвечает на /balance, пока готовится ссылка
        class Msg:
            async def answer(self, text, **kw):
                answers.append(("balance", text))
        async with session_factory() as s:
            await asyncio.wait_for(handle_balance_command(Msg(), s, bot), timeout=2)
        assert answers[-1][0] == "balance"

        gate.set()
        await asyncio.gather(*list(streamtele_handlers._tasks))
        sent = [(t, m) for (_, t), m in zip(bot.messages, bot.markups) if "Новая ссылка на пополнение" in t]
        assert len(sent) == 1
        assert buttons(sent[0][1])[0].url == GOOD_PAYLINK["url"]

        # повтор раньше 10 минут: отказ
        await dp.feed_update(bot, _callback_update(TEST_CHAT_ID, 4))
        assert "через 10 мин" in answers[-1][1]
        assert fake.paylink_starts == 1


async def test_new_link_allowed_after_cooldown(bot, session_factory, use_apify, monkeypatch):
    import services.streamtele_pay as sp
    from main import setup_dispatcher
    fake = use_apify(FakeApify(make_records(), paylink=GOOD_PAYLINK))
    dp = setup_dispatcher(session_factory)

    async def fake_answer(self, *a, **kw):
        pass
    with patch.object(types.CallbackQuery, "answer", fake_answer):
        await dp.feed_update(bot, _callback_update(TEST_CHAT_ID, 1))
        await asyncio.gather(*list(streamtele_handlers._tasks))
        monkeypatch.setattr(sp, "_last_started", sp._last_started - 601)
        await dp.feed_update(bot, _callback_update(TEST_CHAT_ID, 2))
        await asyncio.gather(*list(streamtele_handlers._tasks))
    assert fake.paylink_starts == 2


# 7. Миграция дважды на копиях рабочей БД: исходной (v0) и текущей (уже после v1)
BACKUP_DIR = Path.home() / "backups" / "telegram-balance-bot_2026-12-17"


@pytest.mark.parametrize("backup_name", ["bot_db_2026-12-17.sqlite3", "bot_db_before_v2.sqlite3"])
async def test_migration_v2_twice_on_prod_copy(tmp_path, backup_name):
    src = BACKUP_DIR / backup_name
    if not src.exists():
        pytest.skip(f"нет копии {backup_name}")
    db = tmp_path / "copy.sqlite3"
    shutil.copy(src, db)

    def snapshot():
        con = sqlite3.connect(db)
        rows = con.execute("SELECT id, name, last_balance, currency, daily_cost, monthly_fee, "
                           "next_alert_date, next_monthly_alert, last_alert_at FROM services ORDER BY id").fetchall()
        flags = dict(con.execute("SELECT name, low_balance_alert_sent FROM services").fetchall())
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        cols = {r[1] for r in con.execute("PRAGMA table_info(services)")}
        con.close()
        return rows, flags, ver, cols

    before, flags_before, ver_before, _ = snapshot()
    assert flags_before["Zadarma"] == 1  # старый флаг, из-за которого не было оповещения

    sf = await init_db(f"sqlite+aiosqlite:///{db}")
    await initialize_services(sf)
    after1, flags1, ver1, cols1 = snapshot()
    assert after1[:len(before)] == before  # старые строки не изменились
    assert [r[1] for r in after1[len(before):]] == ["Didlogic"]
    assert after1[-1][3:6] == ("USD", None, 8.0)
    assert ver1 == 2
    for name in ("Zadarma", "DIDWW", "Make"):
        assert flags1[name] == 0
    for name in ("Callii", "Streamtele", "Wazzup24 Баланс номера", "Wazzup24 Подписка"):
        # v0: сбрасывает v1; v1: флаги уже по новым правилам, v2 их не трогает
        assert flags1[name] == (0 if ver_before == 0 else flags_before[name])

    # флаг, выставленный уже по новым правилам, второй старт не трогает
    con = sqlite3.connect(db)
    con.execute("UPDATE services SET low_balance_alert_sent = 1 WHERE name IN ('Zadarma', 'Streamtele')")
    con.commit()
    con.close()
    await initialize_services(sf)
    after2, flags2, ver2, cols2 = snapshot()
    assert after2 == after1 and ver2 == 2 and cols2 == cols1
    assert flags2["Zadarma"] == 1 and flags2["Streamtele"] == 1
    await sf.kw["bind"].dispose()


async def test_migration_from_v1(tmp_path):
    """БД, уже прошедшая v1 (как сейчас на сервере): v1 не повторяется, v2 выполняется."""
    db = tmp_path / "v1.sqlite3"
    sf = await init_db(f"sqlite+aiosqlite:///{db}")
    await initialize_services(sf)
    con = sqlite3.connect(db)
    con.execute("UPDATE services SET low_balance_alert_sent = 1")
    con.execute("PRAGMA user_version = 1")
    con.commit()
    con.close()
    await initialize_services(sf)
    con = sqlite3.connect(db)
    flags = dict(con.execute("SELECT name, low_balance_alert_sent FROM services").fetchall())
    assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    con.close()
    assert flags["Zadarma"] == flags["DIDWW"] == flags["Make"] == 0
    assert flags["Streamtele"] == flags["Callii"] == 1  # v1 не повторилась
    await sf.kw["bind"].dispose()
