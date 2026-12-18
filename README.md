# Telegram-бот мониторинга балансов

Асинхронный бот (aiogram 3, SQLAlchemy + SQLite, APScheduler): следит за балансами сервисов и пишет в один рабочий чат.

| Сервис | Откуда баланс | Когда |
|---|---|---|
| Zadarma, DIDWW, Make | API | каждые 4 часа |
| Callii, Wazzup (баланс номера и подписка), Streamtele, Didlogic | задача Apify (вход в кабинет, число + скриншот) | `APIFY_CHECK_HOURS`, по умолчанию 10:00 и 18:00 (Asia/Makassar) |

## Возможности

* **Утренний отчёт в 10:00**: один запуск Apify, опрос API, один текст по всем сервисам, затем скриншоты (`SCREENSHOT_MODE`).
* **Отключение сервисов**: `DISABLED_SERVICES=wazzup` (по умолчанию) скрывает Wazzup из отчёта, оповещений и скриншотов.
  * 🟢 в норме, 🔴 ниже порога, ⚪ баланс не прочитан: показаны последнее значение, его дата и причина.
  * Для Callii и Wazzup есть прогноз «хватит примерно на N дней» (по `daily_cost`).
  * Для Make показана дата сброса операций.
* **Оповещения**:
  * низкий баланс: одно сообщение, повтор только после подъёма выше порога и нового падения;
  * подписка Wazzup: истекла или до конца осталось 3 дня и меньше, одно сообщение на каждую дату окончания;
  * ошибка чтения: одно сообщение при переходе в ошибку; когда чтение восстановится, это будет отмечено в ближайшем отчёте.
  * Streamtele: в оповещении ссылка на пополнение на `STREAMTELE_TOPUP_AMOUNT` ₴ (WayForPay) и кнопки «💳 Оплатить» и «🔄 Новая ссылка».
  * Оповещения идут только по свежим данным. Если чтение не удалось, старый баланс в БД не меняется.
* **/balance**: сохранённые значения с временем проверки. API-сервисы опрашиваются сразу, Apify не запускается.
* **Доступ**: бот отвечает только в чате `TARGET_CHAT_ID`.

## Apify

`APIFY_ACTOR_ID` содержит ID сохранённой **задачи** (Task). Запуск ограничен `APIFY_RUN_TIMEOUT_SECS`, бот ждёт на 90 с дольше. Даже если запуск не `SUCCEEDED`, бот читает все записи, которые успели сохраниться. Два запуска одновременно не идут.

Ожидаемые записи key-value store:

| Ключ | Содержимое |
|---|---|
| `BALANCE_CALLII`, `BALANCE_WAZZUP`, `BALANCE_STREAMTELE`, `BALANCE_DIDLOGIC` | JSON `{"ok", "balance", "currency", "raw", "checkedAt", "error"}`, у Wazzup ещё `subscriptionEnd`, `subscriptionStatus` |
| `SCREENSHOT_CALLII`, `SCREENSHOT_WAZZUP`, `SCREENSHOT_STREAMTELE`, `SCREENSHOT_DIDLOGIC` | PNG |
| `PAYLINK_STREAMTELE` | JSON `{"ok", "url", "amount", "currency", "createdAt", "error"}`, только в режиме paylink |
| `DEBUG_WAZZUP_FAIL`, `DEBUG_STREAMTELE_FAIL`, `DEBUG_DIDLOGIC_FAIL` | PNG, только при ошибке входа |

### Ссылка на оплату Streamtele

Ссылку бот получает отдельным запуском той же задачи с `customData: {"action": "paylink", "amount": 1500}` и сайтом Streamtele в `startUrls`. Остальные поля берутся из сохранённого input задачи. Актор создаёт заявку на пополнение и пишет `PAYLINK_STREAMTELE`. Платёж он не проводит: оплачивает человек по ссылке.

Каждый запуск создаёт в кабинете новую заявку. Поэтому запуск делается только:
* при новом пересечении порога, уже после обычной проверки или утреннего отчёта;
* по кнопке «Новая ссылка»: только из `TARGET_CHAT_ID`, не чаще раза в 10 минут, параллельные нажатия игнорируются.

Автоматических повторов при ошибке нет. Таймаут запуска 300 с.

Ссылка принимается, только если `ok: true`, адрес `https://secure.wayforpay.com/...` и сумма совпадает с запрошенной. Если ссылку получить не удалось, оповещение всё равно приходит: с причиной и ссылкой на кабинет.

## Установка

```bash
python3 -m venv myvenv
myvenv/bin/pip install -r requirements.txt
cp .env.example .env   # заполнить
myvenv/bin/python main.py
```

Пороги и прочие настройки описаны в `.env.example`. При старте миграция БД добавляет недостающие колонки. Повторный запуск безопасен.

## Тесты

```bash
myvenv/bin/pip install -r requirements-dev.txt
myvenv/bin/python -m pytest
```

Тесты подменяют Telegram, Apify и API и работают на временной БД.

## Структура

* `main.py`: запуск, middleware (доступ, сессия БД), расписание.
* `config.py`: настройки из `.env`.
* `db/models.py`: модель `Service` и миграции.
* `services/api_clients.py`: клиенты Zadarma, DIDWW, Make.
* `services/apify_export.py`: запуск задачи Apify и разбор записей.
* `services/monitor.py`: запись балансов в БД и оповещения.
* `handlers/balance.py`: текст отчёта и `/balance`.
* `handlers/streamtele.py`: кнопка «Новая ссылка».
* `services/streamtele_pay.py`: оповещение Streamtele со ссылкой на оплату.
* `scheduler/jobs.py`: задачи планировщика (утренний отчёт, проверки).
