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
