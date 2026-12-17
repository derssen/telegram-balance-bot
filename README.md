# Telegram-бот мониторинга балансов

Асинхронный бот (aiogram 3, SQLAlchemy + SQLite, APScheduler): следит за балансами сервисов и пишет в один рабочий чат.

| Сервис | Откуда баланс | Когда |
|---|---|---|
| Zadarma, DIDWW, Make | API | каждые 4 часа |
| Callii, Wazzup (баланс номера и подписка), Streamtele | задача Apify (вход в кабинет, число + скриншот) | `APIFY_CHECK_HOURS`, по умолчанию 10:00 и 18:00 (Asia/Makassar) |

## Возможности

* **Утренний отчёт в 10:00**: один запуск Apify, опрос API, один текст по всем сервисам, затем скриншоты (`SCREENSHOT_MODE`).
  * 🟢 в норме, 🔴 ниже порога, ⚪ баланс не прочитан: показаны последнее значение, его дата и причина.
  * Для Callii и Wazzup есть прогноз «хватит примерно на N дней» (по `daily_cost`).
  * Для Make показана дата сброса операций.
* **Оповещения**:
  * низкий баланс: одно сообщение, повтор только после подъёма выше порога и нового падения;
  * подписка Wazzup: истекла или до конца осталось 3 дня и меньше, одно сообщение на каждую дату окончания;
  * ошибка чтения: одно сообщение при переходе в ошибку; когда чтение восстановится, это будет отмечено в ближайшем отчёте.
  * Оповещения идут только по свежим данным. Если чтение не удалось, старый баланс в БД не меняется.
* **/balance**: сохранённые значения с временем проверки. API-сервисы опрашиваются сразу, Apify не запускается.
* **Доступ**: бот отвечает только в чате `TARGET_CHAT_ID`.

## Apify

`APIFY_ACTOR_ID` содержит ID сохранённой **задачи** (Task). Запуск ограничен `APIFY_RUN_TIMEOUT_SECS`, бот ждёт на 90 с дольше. Даже если запуск не `SUCCEEDED`, бот читает все записи, которые успели сохраниться. Два запуска одновременно не идут.

Ожидаемые записи key-value store:

| Ключ | Содержимое |
|---|---|
| `BALANCE_CALLII`, `BALANCE_WAZZUP`, `BALANCE_STREAMTELE` | JSON `{"ok", "balance", "currency", "raw", "checkedAt", "error"}`, у Wazzup ещё `subscriptionEnd`, `subscriptionStatus` |
| `SCREENSHOT_CALLII`, `SCREENSHOT_WAZZUP`, `SCREENSHOT_STREAMTELE` | PNG |
| `DEBUG_WAZZUP_FAIL`, `DEBUG_STREAMTELE_FAIL` | PNG, только при ошибке входа |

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
* `scheduler/jobs.py`: задачи планировщика (утренний отчёт, проверки).
