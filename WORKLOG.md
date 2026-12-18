# Журнал работы: перевод бота на реальные балансы из Apify

Задание: `prompt-balance-bot.md`. Ветка: `feature/apify-real-balances`. Секреты (токены, пароли) сюда не пишем.

## 17.12.2026

### Состояние сервера до начала
- Бот не работал с 15.09.2026: user-юнит `~/.config/systemd/user/estetico_balance_bot.service` в `failed` / `disabled`.
  Причина: `venv/` перенесён с другого сервера (`/home/bot/...`, Python 3.12), а здесь Python 3.11, поэтому `import aiogram` падал.
  Рабочее окружение здесь: `myvenv/` (Python 3.11).
- Код со скриншотами Apify лежал незакоммиченным; зафиксирован коммитом `3ae1f1f` как исходная точка.
- `.github/workflows/deploy.yml` деплоит при push в `main` на `/home/bot/telegram-balance-bot` (не этот сервер) и перезапускает системный сервис.
- Расчётные балансы в БД ушли в минус (Callii −432, Wazzup −74 523).

### Бэкапы: `~/backups/telegram-balance-bot_2026-12-17/`
- `code.tar.gz`: код без venv;
- `bot_db_2026-12-17.sqlite3`: БД до миграции;
- `estetico_balance_bot.service`: исходный юнит;
- `env_before_token_change`: `.env` до замены токена Apify (права 600).

### Сделано
- В `myvenv` поставлены `apscheduler==3.11.2`, `apify-client==3.6.0`, `pytest`, `pytest-asyncio`.
- Коммит `3c3d070`, по файлам:
  - `services/apify_export.py`: ApifyClientAsync, один запуск за раз, таймауты, чтение записей при неуспешном статусе;
  - `services/monitor.py`: запись балансов в БД и оповещения;
  - `db/models.py`: миграция и одноразовый сброс флагов (`PRAGMA user_version = 1`);
  - `handlers/balance.py`: HTML-отчёт;
  - `scheduler/jobs.py`: задачи планировщика;
  - `main.py`: middleware доступа, расписание;
  - тесты, README, `.env.example`.
  - Удалены месячные напоминания, ежедневное списание, кнопки оплаты, `handlers/callii.py`, `handlers/wazzup.py`.
- Тесты: 13 прошли. Миграция дважды прогнана на копии рабочей БД без потерь.
- Реальные запуски Task:
  1. `znBF8jFVbjYs4wghh` и `PebHpQoq5SGAA21Kl`: в Task был старый input (нет `BALANCE_*`, нет Streamtele).
  2. После сохранения Task, запуск `fDCKX5vBFKOdIxQNW`, SUCCEEDED: Callii $93.08, Wazzup ₽1 881.76, подписка Wazzup истекла 29.09.2026, Streamtele ₴677.42. Все числа совпали со скриншотами.
- Подключён Apify MCP (HTTP, область `local`, `~/.claude.json`): `https://mcp.apify.com/?tools=apify/puppeteer-scraper`.
  Без npx, на сервере нет Node.js.
- `APIFY_TOKEN` в `.env` заменён на новый токен (тот же аккаунт Apify).
- Запуск (по «да» пользователя):
  - в юните `ExecStart` переключён на `myvenv/bin/python main.py`;
  - выполнены `systemctl --user enable --now estetico_balance_bot`;
  - миграция на рабочей БД прошла: добавлено 7 колонок, флаги сброшены;
  - расписание: отчёт 10:00, Apify 18:00, API каждые 4 часа (Asia/Makassar);
  - на этом сервере один экземпляр.
- **Проблема:** `TelegramConflictError`. С этим токеном опрашивает Telegram ещё один экземпляр бота, не на этом сервере (вероятно, сервер из `deploy.yml`).
- Разовый отчёт в Telegram отправлен вручную. Скриншот Callii не отправлялся: на нём видны логин и пароль.
  - Запуск Apify `xf00iBDaXLaf29p3b`: SUCCEEDED.
  - Отчёт за 17.12.2026 21:05:
    - Zadarma $4.21 🔴;
    - DIDWW $51.64;
    - Make 7 822 ⚡ (сброс 04.01.2027);
    - Streamtele ₴677.42 🔴;
    - Callii $93.08 (~42 дня);
    - Wazzup ₽1 881.76 (~4 дня);
    - подписка Wazzup истекла 29.09.2026 🔴.
  - Оповещения: низкий баланс Streamtele, истекла подписка Wazzup.
    По Zadarma оповещения нет: флаг «отправлено» остался с прошлых времён, а сброс касался только сервисов Apify.

- 13:15 UTC: по команде пользователя `SCREENSHOT_MODE=fallback` (копия `.env`: `env_before_screenshot_mode`).
  Бот перезапущен, работает один экземпляр, режим в конфиге `fallback`.
  Теперь скриншот уходит, только если число по сервису не прочитано; при ошибке входа уходит DEBUG-снимок.

- Коммит `5575eed` (журнал, `.gitignore`) по команде пользователя.
  **Push не выполнен:** у сервера нет доступа к GitHub (HTTPS без логина, SSH-ключ `~/.ssh/id_rsa` не добавлен в GitHub).

## 17.12.2026, часть 2 (`prompt-balance-bot-2.md`)

### Сделано
- Файлы `apify-input*.json` (там пароли) перенесены в `~/backups/telegram-balance-bot_2026-12-17/` с правами 600, маска добавлена в `.gitignore`. Проверено: в истории git их нет, паролей из них тоже нет.
- Didlogic:
  - сервис в БД (USD, `monthly_fee` 8);
  - запись `BALANCE_DIDLOGIC`, скриншоты по `SCREENSHOT_MODE`;
  - строка в отчёте сразу после DIDWW;
  - порог `THRESHOLD_DIDLOGIC` (10).
- Streamtele: порог по умолчанию 100, в `.env` записано `THRESHOLD_STREAMTELE=100` (копия: `env_before_prompt2`). Старый флаг сбрасывается при первом свежем балансе выше порога.
- Ссылка на оплату Streamtele (`services/streamtele_pay.py`, `handlers/streamtele.py`):
  - отдельный запуск задачи: input берётся из сохранённой задачи, меняются только `startUrls` и `customData`; таймаут 300 с, та же блокировка;
  - запускается только при новом пересечении порога, после обычной проверки или утреннего отчёта, либо по кнопке; без автоповторов;
  - ссылка принимается, только если `https`, хост ровно `secure.wayforpay.com`, без userinfo и чужого порта, и сумма совпадает;
  - при ошибке в оповещении будут причина и ссылка на кабинет;
  - кнопка «Новая ссылка»: только из `TARGET_CHAT_ID`, раз в 10 минут, параллельные нажатия отклоняются. Место занимается синхронно, так что гонки между нажатиями нет.
- Миграция v2 (`PRAGMA user_version = 2`): сброс флагов Zadarma, DIDWW, Make. Флаги v1 не повторяются.
- Коммит `738536e`.

### Проверки
- Тесты: 32 прошли. Миграция проверена на двух копиях: исходной (v0) и текущей рабочей (v1), у которой флаг Streamtele = 1 от старого порога 1500.
- Чтобы убедиться, что тесты ловят ошибки, нарочно ломал код: без проверки хоста, без интервала 10 минут, без откладывания оповещения. Каждый раз тесты падали.
- Миграция дважды на копии рабочей БД: без потерь, Didlogic добавлен.
- Реальный обычный запуск `hNEQBvipncSsOCBmo`, SUCCEEDED, все числа совпали со скриншотами:
  - Callii $93.08;
  - Wazzup ₽1 881.76, подписка истекла 29.09.2026;
  - Streamtele ₴677.42;
  - Didlogic $64.37.
- Скриншот Callii теперь показывает только строку «Баланс», логина и пароля на нём нет.
- `TelegramConflictError` продолжается: второй экземпляр бота жив.
- Бэкап БД перед перезапуском: `bot_db_before_v2.sqlite3`.

### Запуск (по команде пользователя)
- Реальный `paylink` `fqJIUkwP7gY4fdUdf`:
  - статус SUCCEEDED, ссылка прошла проверку (хост `secure.wayforpay.com`, сумма 1500), отправлена только пользователю;
  - на запуск ушло ~1,5 минуты;
  - в кабинете Streamtele создана заявка на 1500 ₴.
- 13:33 UTC: бот перезапущен на коммите `edc6bb9`:
  - миграция v2 прошла (флаги Zadarma, DIDWW, Make сброшены, Didlogic добавлен);
  - работает один экземпляр.
  - Оповещение по Zadarma придёт при первой API-проверке: через 4 часа после старта или в утреннем отчёте.
  - Флаг Streamtele (=1 от старого порога) сбросится при первой проверке Apify (677.42 > 100).
- Push снова не прошёл (ни SSH, ни HTTPS): нужен доступ к GitHub.
- Остановить бота на старом сервере отсюда нельзя: адрес и ключ есть только в секретах GitHub Actions. Конфликт продолжается.

### Новый токен, push (17.12.2026, вечер)
- Пользователь отозвал токен в @BotFather и вписал новый в `.env`. Копия `.env` с новым токеном: `env_after_token_revoke`.
- 13:48 UTC: бот перезапущен, `TelegramConflictError` больше нет, работает один экземпляр. Старый экземпляр на другом сервере отключён отзывом токена.
- Push: ключ `~/.ssh/id_rsa` (`github-actions`, SHA256:maENBv…) GitHub не принимает.
  Создан отдельный deploy-ключ `~/.ssh/telegram_balance_bot_deploy` (ed25519, SHA256:eKQpH/…) и SSH-алиас `github-balance-bot` в `~/.ssh/config`. Ждём, когда ключ добавят в Deploy keys с правом записи.
- В чат отправлен свежий отчёт и проверочное сообщение Streamtele с уже полученной ссылкой (без нового `paylink`).
- Пользователь добавил deploy-ключ `telegram_balance_bot_deploy`. Ветка `feature/apify-real-balances` запушена на GitHub.
  `origin` теперь смотрит на `github-balance-bot:derssen/telegram-balance-bot.git`. Merge в `main` не делался.

### deploy.yml под этот сервер
- Путь `/home/botdev/telegram-balance-bot`, окружение `myvenv`, пользовательский сервис `systemctl --user` (без sudo, linger включён).
- Шаги деплоя:
  1. сначала job `test` (pytest на Python 3.11);
  2. затем `git merge --ff-only origin/main`: при локальных правках деплой падает и ничего не теряет;
  3. `pip install -r requirements.txt`;
  4. бэкап БД в `~/backups/telegram-balance-bot-deploy/` (хранятся последние 30);
  5. перезапуск и проверка, что сервис `active`.
- `concurrency`: два деплоя одновременно не идут.
- Секреты нужно сверить:
  - `HOST` = 5.188.21.174;
  - `USERNAME` = botdev;
  - `SSH_KEY` = приватный ключ `github-actions` (его публичная часть есть в `authorized_keys`).
- Проверено: YAML и скрипт синтаксически корректны. На чистой копии без `.env` 30 тестов прошли, 2 пропущены (нет копий БД).

### Отключение Wazzup (18.12.2026)
- Новая настройка `DISABLED_SERVICES` (ключи Apify через запятую), по умолчанию `wazzup`.
- Отключённый сервис: не показывается в отчёте и `/balance`, по нему нет оповещений (баланс, подписка, ошибки чтения) и скриншотов, значения в БД не обновляются.
- Task в Apify не менялся: актор по-прежнему заходит в Wazzup, бот просто игнорирует результат.
- Вернуть: `DISABLED_SERVICES=` в `.env` и перезапуск бота.
- Тесты: 33 passed (новый `test_disabled_wazzup_hidden`). Отчёт по копии рабочей БД — без строк Wazzup.
- Бот перезапущен (active, без ошибок), ветка запушена (`a259871`).

### Открытые вопросы
- [x] Второй экземпляр отключён отзывом токена.
- [x] `deploy.yml` переведён на этот сервер.
- [ ] Сверить секреты `HOST`, `USERNAME`, `SSH_KEY` в GitHub перед первым merge в `main`.
- [x] Обрезка скриншота Callii исправлена в Task: теперь видна только строка «Баланс».
- [ ] Сменить пароли Wazzup, Streamtele, Callii и токен Apify: они засветились в переписке.
- [x] `apify-input*.json` перенесены в бэкапы, маска в `.gitignore`.
- [ ] Дать серверу доступ к GitHub для push (deploy key или токен). Merge в `main` + push запустит деплой.

### Откат
```bash
# к состоянию до части 2: git checkout 5575eed; БД: bot_db_before_v2.sqlite3
systemctl --user stop estetico_balance_bot
cd /home/botdev/telegram-balance-bot && git checkout main
cp ~/backups/telegram-balance-bot_2026-12-17/bot_db_2026-12-17.sqlite3 bot_db.sqlite3
cp ~/backups/telegram-balance-bot_2026-12-17/estetico_balance_bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
```
