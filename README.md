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
python main.py                 # первый аккаунт из accounts.json
python main.py "Имя профиля"   # конкретный профиль
```

## Батч-вход (несколько аккаунтов)

```bash
python batch_login.py     # все аккаунты с profile_id из accounts.json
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
| `UNDETECTABLE_TIMEOUT` | таймаут обращения к Undetectable (старт профиля бывает долгим) | `90` |
| `VK_SOURCE` | источник аккаунтов: `json`, `sheet` или `db` | `json` |
| `VK_RECREATE_INTERVAL` | частота пересоздания профилей воркером (с) | `120` |
| `VK_LOGIN_INTERVAL` | частота волн логина воркером (с) | `60` |
| `VK_LOGIN_CONCURRENCY` | сколько профилей логинить параллельно (по RAM VPS) | `1` |
| `VK_CLOUD_GROUP` | облачная группа для НОВЫХ профилей (пусто = оставить локальным; группа должна существовать) | — |
| `VK_PROXY_TYPE` | тип прокси при создании профиля | `http` |
| `VK_CDP_TIMEOUT_SEC` | таймаут подключения к браузеру профиля (битый профиль не держит слот) | `60` |
| `VK_CLOSE_AFTER_LOGIN` | закрывать профиль после входа (сессия остаётся в профиле; `0` — не закрывать) | `1` |
| `VK_LOGIN_WAIT_ATTEMPTS` | сколько ждать смену экрана/куку (× 500мс); больше — для медленных прокси | `60` |
| `VK_FLOOD_COOLDOWN_MIN` | минут не ретраить аккаунт после flood | `25` |
| `VK_FAILED_COOLDOWN_MIN` | минут не ретраить аккаунт после failed (авто-ретрай) | `10` |
| `VK_MAX_LOGIN_ATTEMPTS` | сколько раз авто-ретрай пробует войти, прежде чем сдаться | `3` |
| `VK_RETRY_INTERVAL` | как часто воркер возвращает упавших в очередь (с) | `600` |
| `VK_CHECK_PROXY_ON_ADD` | проверять прокси при добавлении (мёртвые отклоняются) | `1` |
| `VK_PROXY_CHECK_TIMEOUT` | таймаут проверки одного прокси (с) | `12` |

### Замер времени входа (`bench_login.py`)

Разовая диагностика — войти в N аккаунтов **параллельно** и увидеть, сколько
занял каждый вход и вся волна (не продакшн-путь, им занимается воркер в боте):

```bash
python bench_login.py            # все аккаунты из БД, по 3 параллельно
python bench_login.py 10         # первые 10 аккаунтов
python bench_login.py 10 5       # первые 10, по 5 параллельно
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
(маппинг — `DEFAULT_MAPPING` в `sheets.py`). Профиль ищется портабельно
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
поправим селекторы в `vk_login.py` (списки `LOGIN_SELECTORS` / `PASSWORD_SELECTORS` / `SUBMIT_SELECTORS`).

## Структура

| Файл | Назначение |
|------|------------|
| `undetectable.py` | Local API Undetectable: список/старт/стоп профиля, точка CDP |
| `vk_login.py` | Вход в VK через Playwright, определение результата по куке `remixsid` |
| `main.py` | Связывает всё: профиль → запуск → логин |
| `accounts.json` | Локальные данные аккаунтов |
