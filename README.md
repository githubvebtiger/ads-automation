# Ads Automation — MVP логина в VK через Undetectable

Скрипт запускает существующий профиль в **Undetectable** и логинит его в **VK**.
Без таблиц и бота — только ядро входа.

## Требования

- Windows/macOS с установленным и **запущенным** Undetectable (Local API на `127.0.0.1:25325`).
- Профиль уже заведён в общих папках Undetectable.
- Python 3.10+.

## Установка

```bash
pip install -r requirements.txt
playwright install chromium
```

## Настройка

Заполни `accounts.json`:

```json
{
  "accounts": [
    { "profile_id": "ID_или_имя_профиля", "vk_login": "почта_или_телефон", "vk_password": "пароль" }
  ]
}
```

`profile_id` — ID или имя профиля как в Undetectable (скрипт сам найдёт его через `/list`).

## Запуск

```bash
python -m vk.main              # первый аккаунт из accounts.json
python -m vk.main "Имя профиля" # конкретный профиль
```

## Батч-вход (несколько аккаунтов)

```bash
python -m vk.batch_login  # все аккаунты с profile_id из accounts.json
```

Аккаунты обрабатываются **последовательно с паузой** (VK ставит flood control при
частых попытках), при flood — повтор после паузы. Статусы пишутся в `logs/results.jsonl`.
Аккаунты без `profile_id` пропускаются. Настройка через переменные окружения:

| Переменная | Назначение | По умолчанию |
|------------|------------|--------------|
| `VK_PAUSE_BETWEEN_SEC` | пауза между аккаунтами | `1500` (25 мин) |
| `VK_FLOOD_RETRY_SEC` | пауза перед повтором при flood | `1500` |
| `VK_FLOOD_RETRIES` | сколько раз повторять при flood | `1` |
| `VK_RESULTS_FILE` | файл со статусами (JSONL) | `logs/results.jsonl` |
| `UNDETECTABLE_BASE_URL` | адрес Local API | `http://127.0.0.1:25325` |
| `UNDETECTABLE_OPEN_DIR` | где записаны открытые системой окна: по ним закрываются окна, которые остались после падения антика | `data/antik-open` |
| `UNDETECTABLE_TIMEOUT` | таймаут обращения к Undetectable (старт профиля бывает долгим) | `90` |
| `VK_SOURCE` | источник аккаунтов: `json`, `sheet` или `db` | `json` |
| `VK_RECREATE_INTERVAL` | частота пересоздания профилей воркером (с) | `120` |
| `VK_LOGIN_INTERVAL` | темп входов по умолчанию, пока его не задали в панели (с между входами) | `90` |
| `VK_LOGIN_TICK` | как часто бот проверяет, можно ли войти (с); сам темп и окно — в панели, «Сотрудники» → ⏱ | `10` |
| `VK_LOGIN_CONCURRENCY` | сколько профилей логинить сразу, 1 или 2 (команда `python -m vk.login_schedule 2` важнее) | `1` |
| `VK_SLOTS_DIR` | где лежат замки общего счёта открытых профилей; сам предел (2 на входы, правки, проверку и Telegram вместе) — команда `python -m profiles.profile_slots 2` | `data/antik-slots` |
| `VK_AUTH_URL` | прямой вход через форму `id.vk.ru/auth` (со свежим `{uuid}` на каждый вход), минуя лендинг и клик «Войти»; форма не появилась — откат на `VK_HOME_URL`. Пусто = только лендинг | `id.vk.ru/auth?…` |
| `VK_CLOUD_GROUP` | облачная группа для НОВЫХ профилей (пусто = оставить локальным; группа должна существовать) | — |
| `VK_PROXY_TYPE` | тип прокси при создании профиля | `http` |
| `VK_CDP_TIMEOUT_SEC` | таймаут подключения к браузеру профиля (битый профиль не держит слот) | `60` |
| `VK_CLOSE_AFTER_LOGIN` | закрывать профиль после входа (сессия остаётся в профиле; `0` — не закрывать) | `1` |
| `VK_LOGIN_WAIT_ATTEMPTS` | сколько ждать смену экрана/куку (× 500мс); больше — для медленных прокси | `60` |
| `VK_FLOOD_COOLDOWN_MIN` | минут не ретраить аккаунт после flood | `25` |
| `VK_FAILED_COOLDOWN_MIN` | минут не ретраить аккаунт после failed (авто-ретрай) | `10` |
| `VK_BAD_PROXY_COOLDOWN_MIN` | минут не ретраить аккаунт после bad_proxy | `30` |
| `VK_MAX_LOGIN_ATTEMPTS` | сколько раз авто-ретрай пробует войти, прежде чем сдаться | `3` |
| `VK_RETRY_INTERVAL` | как часто воркер возвращает упавших в очередь (с) | `600` |
| `VK_CHECK_PROXY_ON_ADD` | проверять прокси при добавлении (мёртвые отклоняются) | `1` |
| `VK_PROXY_CHECK_TIMEOUT` | таймаут проверки одного прокси (с) | `12` |
| `VK_SWEEP_INTERVAL` | как часто гасить зависшие профили (с); `0` — выключить | `600` |
| `VK_BOT_LOCK_PORT` | порт single-instance-лока бота | `50571` |
| `VK_BACKUP_KEEP` | сколько копий БД хранить (`backup_db.py`) | `14` |
| `VK_ROLES_CACHE_TTL` | кэш ролей в боте (с), снижает нагрузку на БД | `5` |
| `VK_WEBAPP_URL` | публичный HTTPS-адрес Mini App (пусто = веб-интерфейс выкл.) | — |
| `VK_TEST_WEBAPP_URL` | адрес тестовой копии сайта для команды `/testsite` (пусто = команды нет) | — |
| `VK_WEBAPP_PORT` | локальный порт бэкенда Mini App (uvicorn) | `8080` |
| `VK_WEBAPP_INIT_MAX_AGE` | макс. возраст подписи Telegram (initData) и старых сессий без продления, с | `86400` |
| `VK_WEBAPP_SESSION_MAX_AGE` | сессия сайта в браузере: сколько живёт с последнего захода, с | `2592000` (30 дней) |
| `VK_WEBAPP_SESSION_RENEW_AFTER` | как часто продлевать сессию (перевыпуск cookie), с | `43200` (12 ч) |
| `VK_BOT_USERNAME` | имя бота без `@` — для кнопки «Войти через Telegram» на сайте | — |
| `VK_WEBAPP_SECRET` | секрет подписи cookie-сессии (по умолчанию — производный от токена) | — |

### Замер времени входа (`vk/bench_login.py`)

Разовая диагностика — войти в N аккаунтов **параллельно** и увидеть, сколько
занял каждый вход и вся волна (не продакшн-путь, им занимается воркер в боте):

```bash
python -m vk.bench_login         # все аккаунты из БД, по 3 параллельно
python -m vk.bench_login 10      # первые 10 аккаунтов
python -m vk.bench_login 10 5    # первые 10, по 5 параллельно
```

Выводит мин/среднее/макс времени входа, общее wall-clock волны и долю успешных.
`VK_BENCH_CONCURRENCY` задаёт параллельность по умолчанию. Тайминги также пишутся
в `logs/results.jsonl` (поле `seconds`) при батч-входе и логируются ботом.

### Источник Google Sheets (`VK_SOURCE=sheet`)

Читает аккаунты из таблицы и пишет статус входа в колонку `status` напротив каждой
строки. Доступ — через Service Account; таблица расшарена на его email (роль Editor).

| Переменная | Назначение |
|------------|------------|
| `GOOGLE_SHEETS_KEY` | путь к JSON-ключу сервис-аккаунта (хранить вне репозитория) |
| `GSHEET_ID` | ID таблицы из URL `.../spreadsheets/d/<ID>/edit` |
| `GSHEET_WORKSHEET` | имя листа (по умолчанию — первый) |
| `GSHEET_STATUS_COL` | заголовок колонки статуса (по умолчанию `status`) |

Колонки листа: `name, login, password, proxy, cloud_id, profile_id, status`
(маппинг — `DEFAULT_MAPPING` в `core/sheets.py`). Профиль ищется портабельно
(`cloud_id → name → profile_id`), поэтому `name` должен быть задан.

## Тесты

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## Что увидишь

- `✅ Успешно залогинился` / `✅ Уже был залогинен`
- `⚠️ Требуется SMS/подтверждение` — в MVP не обрабатывается
- `❌ Не удалось войти` — смотри скриншоты в `logs/`

## Если вход не сработал

Форма VK ID периодически меняет вёрстку. На каждом шаге скрипт кладёт скриншоты в `logs/`
(`01_login_page.png`, `03_after_login.png`, `05_after_password.png` …). По ним точечно
поправим селекторы в `vk/vk_login.py` (списки `LOGIN_SELECTORS` / `PASSWORD_SELECTORS` / `SUBMIT_SELECTORS`).

## Эксплуатация (24/7 на VPS) — runbook

### Автозапуск как «служба» (Планировщик задач)
Один раз, из PowerShell **от администратора**:
```powershell
powershell -ExecutionPolicy Bypass -File ops\install-autostart.ps1
```
Регистрирует:
- **AdsBot** — запускает `python bot.py` **напрямую** при старте системы;
  Планировщик перезапускает при падении (RestartCount). Прямой запуск важен:
  при `Stop-ScheduledTask` гасится именно процесс бота, без «осиротевшего» python,
  который держал бы порт-лок.
- **AdsBotBackup** — ежедневный бэкап БД в 04:00 (`backup_db.py --keep 30`).

Запустить сейчас: `Start-ScheduledTask -TaskName AdsBot`.
Остановить: `Stop-ScheduledTask -TaskName AdsBot`. Снять: `Unregister-ScheduledTask -TaskName AdsBot,AdsBotBackup -Confirm:$false`.

**После `git pull` — перезапуск одной командой** (останавливает задачу, добивает
любой висящий `bot.py`, стартует заново, показывает хвост лога):
```powershell
powershell -ExecutionPolicy Bypass -File ops\restart-bot.ps1
```
`ops\run-bot.ps1` оставлен для ручного запуска в консоли (отладка) — задача его не использует.

Бот держит **single-instance lock** (порт `VK_BOT_LOCK_PORT`, по умолчанию 50571):
второй экземпляр не стартует (иначе Telegram даёт 409 Conflict). Если видишь в логе
«Бот уже запущен» — где-то висит старый процесс, сними задачу/процесс и запусти заново.

### Веб-интерфейс (Telegram Mini App)
Удобные экраны для сотрудника/выдающего/админа прямо в Telegram. Бот остаётся
мотором (воркер + уведомления), сайт пишет в ту же базу. Вход — через подпись
Telegram (отдельных паролей нет).

1. Зависимости: `pip install -r requirements.txt` (добавляет fastapi/uvicorn).
2. Запустить бэкенд как службу (слушает только localhost):
   ```powershell
   powershell -ExecutionPolicy Bypass -File ops\install-webapp.ps1
   Start-ScheduledTask -TaskName AdsWebApp
   ```
3. Опубликовать по HTTPS. Вариант **Caddy** (без Cloudflare, авто-сертификат):
   ```powershell
   winget install CaddyServer.Caddy            # затем переоткрыть PowerShell
   # скопируй ops\Caddyfile.example -> ops\Caddyfile, впиши свой hostname
   powershell -ExecutionPolicy Bypass -File ops\install-caddy.ps1
   Start-ScheduledTask -TaskName AdsCaddy
   ```
   Нужно: A-запись `app.ВАШ-ДОМЕН → IP VPS` и открытые порты **80 и 443**
   (скрипт открывает их в брандмауэре Windows; в панели VPS-провайдера тоже разреши 80/443).
   Caddy сам получит и продлит сертификат Let's Encrypt. Адрес: `https://app.ВАШ-ДОМЕН`.

   Альтернатива — **Cloudflare Tunnel** (наружу порты не открываем, но домен на Cloudflare):
   - Быстрый тест (без аккаунта/домена) — даёт временный адрес `https://…trycloudflare.com`:
     ```powershell
     cloudflared tunnel --url http://127.0.0.1:8080
     ```
   - Постоянный адрес (рекомендуется, нужен домен на Cloudflare):
     ```powershell
     cloudflared tunnel login                         # авторизовать домен (откроется браузер)
     cloudflared tunnel create ads                    # создаст туннель + credentials .json (запомни UUID)
     # скопируй ops\cloudflared-config.example.yml в %USERPROFILE%\.cloudflared\config.yml,
     # подставь UUID, путь к .json и hostname (app.ВАШ-ДОМЕН)
     cloudflared tunnel route dns ads app.ВАШ-ДОМЕН   # создаст DNS-запись
     cloudflared tunnel run ads                        # проверить вручную
     cloudflared service install                       # поставить как службу Windows (автозапуск)
     ```
     Стабильный адрес будет `https://app.ВАШ-ДОМЕН` — его и пропиши в `VK_WEBAPP_URL`.
4. Прописать адрес Mini App боту (в окружении, под которым работает задача) и перезапустить:
   ```powershell
   [Environment]::SetEnvironmentVariable('VK_WEBAPP_URL','https://ВАШ-АДРЕС','Machine')
   powershell -ExecutionPolicy Bypass -File ops\restart-bot.ps1
   ```
   После этого у бота появляется кнопка-меню «Открыть» и кнопка «🚀 Открыть приложение».

Важно: URL Mini App должен быть HTTPS и доступен с телефонов команды; бэкенд при этом
слушает только `127.0.0.1` — наружу его публикует туннель. Токен бота используется и
ботом, и веб-приложением (один и тот же файл/переменная).

### Вход через сайт в браузере (Login Widget)
Тот же адрес работает и как **обычный сайт** (для ПК и любого браузера), вход —
кнопкой «Log in with Telegram». В Telegram (Mini App) — вход по initData, в браузере —
по виджету + cookie-сессия; оба сводятся к той же системе ролей.

Нужно один раз:
1. В **@BotFather**: `/setdomain` → выбрать бота → ввести домен `app.elarapro.com`
   (без этого виджет входа Telegram не работает).
2. Указать имя бота для кнопки и перезапустить веб-приложение:
   ```powershell
   [Environment]::SetEnvironmentVariable('VK_BOT_USERNAME','имя_бота_без_@','Machine')
   Stop-ScheduledTask -TaskName AdsWebApp; Start-ScheduledTask -TaskName AdsWebApp
   ```
Теперь `https://app.elarapro.com` открывается в браузере: кнопка «Войти через Telegram» →
после входа ставится сессия (cookie) и видны экраны под роль. Выход — `/auth/logout`.

### Бэкап и восстановление БД
БД (`data/ads.db`) — единственный источник правды. Копии кладутся в `data/backups/`.
```powershell
python backup_db.py            # разовая копия (VACUUM INTO, консистентно при живом боте)
python backup_db.py --keep 30  # хранить последние 30
```
Восстановление: останови бота (`Stop-ScheduledTask -TaskName AdsBot`), скопируй нужный
`data\backups\ads-*.db` в `data\ads.db`, запусти снова.

### Защита от утечки браузеров
Профиль закрывается после входа; если стоп не сработал, метёлка (`VK_SWEEP_INTERVAL`,
по умолчанию 600с) гасит зависшие **управляемые** профили между волнами. Выключить: `VK_SWEEP_INTERVAL=0`.

### Если что-то не так
- **409 Conflict в логе** — запущено два бота: оставь один (см. lock выше).
- **Логи**: `logs\bot.log` (ротация 1 МБ × 3), `logs\supervisor.log` (перезапуски). В боте — кнопка «🪵 Логи».
- **VK rate-limit**: при частых входах VK ставит flood — пауза ~25 мин (кулдаун `VK_FLOOD_COOLDOWN_MIN`).

## Структура

| Файл | Назначение |
|------|------------|
| `core/` | Общее: база (`db`), Local API антика (`undetectable`), таблицы (`sheets`), прокси, уборка диска, корень проекта (`paths`) |
| `vk/` | VK: вход (`vk_login`, `main`), правка профиля (`vk_edit`), проверка аккаунтов (`vk_check`), темп входов (`login_schedule`) |
| `profiles/` | Профили в антике: пересоздание (`sync_profiles`), имена, папки, брони, удаление |
| `tg/` | Аккаунты Telegram: файлы сессий, задачи, коды, вход, папки антика |
| `service/` | Telegram-бот (`bot`) и фоновый исполнитель заявок (`worker`) |
| `panel/` | Сайт: API (`webapp`), вход на сайт (`webauth`), подключение ИИ-агента (`agent_mcp`) |
| `webapp/` | Страница сайта и значки |
| `tests/` | Тесты |
| `bot.py`, `webapp.py`, `backup_db.py` | Точки запуска задач планировщика AdsBot, AdsWebApp и AdsBotBackup — остаются в корне |
| `ops/` | PowerShell: автозапуск-служба и супервайзер с перезапуском |
| `accounts.json` | Локальные данные аккаунтов |
