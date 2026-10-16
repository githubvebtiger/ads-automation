"""Синхронизация профилей по командам из таблицы (через БД).

Поток:
  1. ingest: читаем все вкладки таблицы → upsert в БД (новые аккаунты + команды action).
  2. process_actions: берём из БД очередь action (create/delete/replace), выполняем
     через Undetectable, пишем cloud_id/status обратно в БД, чистим action.

По умолчанию DRY-RUN — печатает, что будет сделано, но НЕ выполняет (удаление
необратимо). Реальное выполнение — с флагом --apply.

Запуск на сервере:
    python sync_profiles.py            # сухой прогон (показать намеченное)
    python sync_profiles.py --apply    # выполнить
"""

import os
import random
import sys
import time

import db
import sheets
import undetectable

PROXY_TYPE = os.environ.get("VK_PROXY_TYPE", "http")
# Облачная группа для НОВЫХ профилей (create). Пусто = оставить локальным (без tocloud).
# При replace группа берётся со старого профиля (getinfo), не отсюда.
CLOUD_GROUP = os.environ.get("VK_CLOUD_GROUP") or None
# Сайт, под которым сохраняем логин/пароль в профиль (поле accounts) — чтобы человек,
# открыв профиль вручную, видел подставленные креды и мог войти.
SAVED_SITE = os.environ.get("VK_SAVED_SITE", "https://vk.ru/")
# Сколько раз пробуем выполнить команду (create/replace), прежде чем снять с очереди:
# без ограничения постоянная ошибка крутится вечно каждые VK_RECREATE_INTERVAL.
RECREATE_MAX_ATTEMPTS = int(os.environ.get("VK_RECREATE_MAX_ATTEMPTS", "5"))
# Разрешение экрана новых профилей. Без этого поля Undetectable подбирает его сам и
# иногда выдаёт мелкое (1280x720, 1366x768) — на таком окне ВК рисует мобильную
# вёрстку и кнопки входа уезжают. Ставим всем единое 1920x1080 (самое массовое
# десктопное разрешение, не выделяется). Переопределяется VK_PROFILE_SCREENS
# (через запятую — тогда берётся случайное из списка), пустая строка = не задавать.
_SCREENS_DEFAULT = "1920x1080"
PROFILE_SCREENS = [s.strip() for s in
                   os.environ.get("VK_PROFILE_SCREENS", _SCREENS_DEFAULT).split(",")
                   if s.strip()]


def pick_screen(screens=None, rnd=random.choice) -> str | None:
    """Разрешение для нового профиля (None — не задавать, пусть решает Undetectable)."""
    lst = PROFILE_SCREENS if screens is None else screens
    return rnd(lst) if lst else None

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def ingest(conn, accounts, now=None, skipped: list | None = None, antik=None) -> int:
    """Таблица → БД: upsert всех аккаунтов с именем. Возвращает число записанных.
    Строку, чей логин уже стоит у ДРУГОГО аккаунта, пропускаем (один VK-аккаунт не
    должен жить в двух строках) — она уходит в skipped как (имя, [владельцы]).
    Строку, которая уже держала этот логин (старый дубль), обновлять можно — иначе её
    нельзя было бы даже снять через action=delete в таблице."""
    return db.upsert_accounts_checked(conn, accounts, now=now, skipped=skipped, antik=antik)


def _save_pid(conn, name: str, pid: str, now) -> None:
    """Пишет profile_id и СРАЗУ коммитит.

    Коммит здесь не про сохранность (её даёт коммит в конце аккаунта), а про
    блокировку: сразу после этой записи идут облачные вызовы, и открытая
    транзакция держала бы единственный слот писателя SQLite всё время ожидания
    сети. Тогда веб-панель, где в этот момент работает человек, получает
    'database is locked', ошибку 500 и откат уже введённых кредов.
    """
    db.set_profile_id(conn, name, pid, now)
    conn.commit()


def _do_create(acc, create_profile, to_cloud, get_profile, proxy_type,
               proxy_override: str | None = None,
               cloud_group: str | None = None,
               on_created=None, update_profile=None,
               find_by_name=None, old_ids=()) -> tuple[str | None, str | None]:
    """Создаёт профиль с прокси; если задана cloud_group — СРАЗУ облачным в этой папке
    (/profile/create {type: cloud, group}), а не локальным с последующим «в облако»:
    так профиль ни секунды не локальный и не остаётся им, если второй шаг сорвался.
    Антик отказал облачному созданию (нет такой папки и т.п.) — прежний путь: локальный
    профиль, затем tocloud. Возвращает (profile_id, cloud_id).

    proxy_override (строка type://host:port:login:pass) важнее поля БД —
    при replace сохраняет прокси старого профиля. Без cloud_group в облако НЕ
    отправляем (профиль остаётся локальным) — иначе Undetectable даёт 'Unknown group'.

    on_created(pid) (опц.) вызывается СРАЗУ после создания профиля — чтобы записать
    profile_id в БД до облачных шагов: при падении посреди процесса не потеряем
    созданный профиль и не создадим дубль на следующем прогоне.
    """
    config = {"name": acc["name"], "os": "Windows", "browser": "Chrome"}
    _screen = pick_screen()
    if _screen:
        # Оба имени сразу. Раньше Undetectable понимал «screen», после обновления —
        # только «resolution»; прислав оба, не зависим от того, какая версия стоит.
        config["screen"] = _screen
        config["resolution"] = _screen
    if proxy_override:
        config["proxy"] = proxy_override
    elif acc.get("proxy"):
        config["proxy"] = f"{proxy_type}://{acc['proxy']}"
    # логин/пароль сразу в профиль (поле accounts) — чтобы человек, открыв профиль,
    # видел сохранённые креды и мог войти вручную в любом случае
    _login = (acc.get("vk_login") or "").strip()
    _pw = (acc.get("vk_password") or "").strip()
    if _login and _pw:
        config["accounts"] = [{"website": SAVED_SITE, "username": _login, "password": _pw}]
    # Куки (если загружены): кладём в профиль при создании — он откроется уже
    # залогиненным, и шаг входа по паролю пропускается (пароль остаётся в запасе,
    # если куки протухли). Битый JSON не должен сорвать создание профиля.
    # Только куки текущего логина: куки прежнего аккаунта открыли бы профиль в нём.
    parsed = db.cookies_to_inject(acc)
    if parsed:
        config["cookies"] = parsed
    pid, reused, created_cloud = None, False, False
    if cloud_group:
        try:
            pid = create_profile({**config, "type": "cloud", "group": cloud_group})
            created_cloud = True
        except Exception as exc:
            print(f"   ⚠ {acc['name']}: облачное создание не прошло ({exc}) — создаю локальный")
            # Ошибка могла прийти, когда профиль уже создан (таймаут ответа, 502, сбой
            # выгрузки) — антик дозавершает создание и после ответа. Не плодим дубль:
            # несколько раз с паузой смотрим, не появился ли он. Запрос не дошёл до антика
            # (not_sent: антик не запущен) — профиля точно нет, ждать нечего. Только НОВЫЙ:
            # старый профиль (old_ids), если его удаление не прошло, не подхватываем.
            # Ждать имеет смысл только при сбое СВЯЗИ, когда запрос ушёл (таймаут ответа,
            # обрыв): антик уже не уложился в таймаут — даём ему ~25 с. Явный отказ API
            # («нет такой группы») или «антик не запущен» — профиля нет: одна проверка.
            transient = (isinstance(exc, undetectable.UndetectableTransportError)
                         and not exc.not_sent)
            skip = {str(i) for i in old_ids}
            for attempt in range(5 if transient else 1):
                if attempt and undetectable.MOVE_VERIFY_PAUSE:
                    time.sleep(undetectable.MOVE_VERIFY_PAUSE * 2)
                try:
                    hit = [h for h in (find_by_name or (lambda n: []))(acc["name"])
                           if str(h.get("id")) not in skip]
                except Exception:
                    hit = []
                if hit:
                    # создавался облачным — ждём его облачных полей, а не шлём «в облако»
                    pid, reused, created_cloud = str(hit[0].get("id")), True, True
                    break
    if pid is None:
        pid = create_profile(config)
    if pid and on_created:
        try:
            # Коллбэк обязан ЗАКОММИТИТЬ запись: дальше идут облачные вызовы, а
            # незакрытая транзакция SQLite держала бы блокировку записи всё это
            # время — веб-панель в этот момент ловит 'database is locked'.
            on_created(str(pid))     # зафиксировать profile_id немедленно (crash-safe)
        except Exception:
            pass
    upd = update_profile or undetectable.update_profile
    if reused:
        # «полусозданный» профиль: прокси/логин/куки могли не примениться — задаём заново.
        # Не вышло — действие НЕ считаем выполненным (исключение наверх): следующий проход
        # пересоздаст профиль, а не пустит вход без прокси (реальный IP сервера).
        fix = {k: config[k] for k in ("proxy", "accounts", "cookies") if k in config}
        if fix:
            upd(pid, fix)
    # Дальше облако и cloud_id — best-effort: их сбой НЕ должен пробрасываться выше,
    # иначе action не очистится и следующий прогон удалит+пересоздаст только что
    # созданный профиль (бесконечный цикл при replace).
    def read_info():
        try:
            return get_profile(pid) or {}
        except Exception:
            return {}

    # Один цикл: читаем профиль (до 3 раз с паузой) и по нему решаем, нужен ли перенос.
    # Созданный облачным, но ещё без облачных полей (выгрузка идёт) — ждём следующего
    # чтения, а не шлём «в облако»; поля так и не появились — страхуемся tocloud (старый
    # антик мог не понять type). Локальный (откат) — сразу «в облако». Облачный не в той
    # папке — update {group}: tocloud облачный в другую группу не переносит.
    info, decided = {}, not cloud_group
    for attempt in range(3 if cloud_group else 1):
        if attempt and undetectable.MOVE_VERIFY_PAUSE:
            time.sleep(undetectable.MOVE_VERIFY_PAUSE)
        info = read_info()
        if not info:
            continue
        if not decided:
            if info.get("cloud_group"):
                # облачный и папка уже известна — переносим, только если не та
                if undetectable._folder_of(info) != cloud_group:
                    try:
                        upd(pid, {"group": cloud_group})
                    except Exception:
                        pass
                decided = True
            elif info.get("cloud_id") and not created_cloud:
                # облачный (тоcloud отката прошёл), папка ещё не заполнена — проверим позже
                pass
            elif not created_cloud and not info.get("cloud_id"):
                try:
                    to_cloud([pid], group=cloud_group)
                except Exception:
                    pass
                decided = True
                continue                       # перечитаем — за cloud_id
        if decided and info.get("cloud_id"):
            break
    if not decided:
        if not info.get("cloud_id"):
            # облачные поля так и не появились (старый антик не понял type) — страхуемся
            try:
                to_cloud([pid], group=cloud_group)
            except Exception:
                pass
        info = read_info() or info
    elif cloud_group and not info.get("cloud_id"):
        # tocloud отправили на последнем чтении — перечитываем за cloud_id
        if undetectable.MOVE_VERIFY_PAUSE:
            time.sleep(undetectable.MOVE_VERIFY_PAUSE)
        info = read_info() or info
    return pid, info.get("cloud_id")

def _do_delete(acc, find_by_name, stop_profile, delete_by_name,
               ignore_missing=False, delete_by_id=None) -> bool:
    """Удаляет профиль(и) по имени; запущенные — сначала останавливает. Идемпотентно:
    нет профиля — не ошибка (уже удалён). Дубли одного имени (>1) удаляем ПО ID, а не
    по имени — иначе delete_by_name кидает «имя не уникально» и аккаунт застревает в
    error навсегда. ignore_missing оставлен для совместимости (поведение и так «нет —
    ок»)."""
    matches = find_by_name(acc["name"])
    if not matches:
        return False                        # нечего удалять — считаем удалённым
    for m in matches:                       # гасим ВСЕ запущенные (на случай дублей)
        if str(m.get("status")).lower() == "started":
            stop_profile(str(m.get("id")))
    if len(matches) > 1 and delete_by_id:   # дубли имени — только по ID (безопасно)
        for m in matches:
            delete_by_id(str(m.get("id")))
    else:
        delete_by_name(acc["name"], confirm=True)
    return True


def _set_status_unless_paused(conn, name: str, status: str, now=None) -> bool:
    """Пока шло пересоздание (десятки секунд), оператор мог нажать «Стоп» — не
    перетираем паузу результатом операции (иначе аккаунт снова уйдёт логиниться).
    Тот же приём, что в worker.login_batch."""
    cur = db.get_account(conn, name)
    if cur and (cur.get("status") or "") == "paused":
        db.log_event(conn, name, "note",
                     f"операция завершилась '{status}', но аккаунт на паузе — статус не меняем", now)
        return False
    db.set_status(conn, name, status, now)
    return True


def _recreate_group(acc: dict, info: dict, cloud_group: str | None,
                    panel_pending: bool = False) -> str | None:
    """Папка нового профиля при пересоздании, когда старый профиль есть: туда, где он
    лежит в антике. Профили перекладывают и папки переименовывают прямо в антике, а
    в панели оставалось старое название — новый профиль уезжал в старую папку или,
    если её переименовали, антик отвечал «нет такой группы», и профиль оставался
    локальным (команда его не видела). Назначение из панели переносит живой профиль
    сразу, так что его папка — и выбор оператора. Исключение — panel_pending: выбор
    из панели, чей перенос в антике не прошёл (db.folder_move_pending), — он главнее.
    Папка старого профиля пуста (локальный) — выбор из панели, затем дефолт."""
    panel = (acc.get("folder") or "").strip()
    if panel_pending and panel:
        return panel
    return (str(undetectable._folder_of(info) or "").strip() or panel or cloud_group)


def process_actions(conn, *, apply: bool = False, now=None,
                    create_profile=undetectable.create_profile,
                    delete_by_name=undetectable.delete_profile_by_name,
                    to_cloud=undetectable.to_cloud,
                    get_profile=undetectable.get_profile,
                    update_profile=undetectable.update_profile,
                    find_by_name=undetectable.find_profiles_by_name,
                    stop_profile=undetectable.stop_profile,
                    get_info=undetectable.get_profile_info,
                    delete_by_id=undetectable.delete_profile,
                    proxy_type=PROXY_TYPE, cloud_group=CLOUD_GROUP) -> list[dict]:
    """Обрабатывает очередь action из БД. apply=False — только показать (dry-run).

    Ошибка по одному аккаунту не роняет остальные (пишется в status).
    """
    results = []
    for acc in db.pending_actions(conn):
        name = acc["name"]
        action = (acc["action"] or "").strip().lower()

        if not apply:
            results.append({"name": name, "action": action, "result": "dry_run"})
            continue

        try:
            if action == "delete":
                _do_delete(acc, find_by_name, stop_profile, delete_by_name,
                           delete_by_id=delete_by_id)
                db.set_status(conn, name, "deleted", now)
                db.clear_action(conn, name, now)
                res = "deleted"
            elif action == "replace":
                # replace: вытянуть прокси/группу со старого профиля (getinfo),
                # удалить его и создать заново. Если create упадёт — action НЕ
                # очистится (следующий прогон до-создаст; само-восстановление).
                matches = find_by_name(name)
                proxy_override = None
                group = (acc.get("folder") or "").strip() or cloud_group
                has_db_proxy = bool((acc.get("proxy") or "").strip())
                if matches:
                    info = get_info(str(matches[0].get("id"))) or {}
                    group = _recreate_group(acc, info, cloud_group,
                                            db.folder_move_pending(conn, name))
                    # прокси из панели (БД) — источник истины; прокси старого профиля
                    # берём ТОЛЬКО если в БД его нет (чтобы не потерять рабочий прокси)
                    if not has_db_proxy:
                        proxy_override = info.get("proxy") or None
                _do_delete(acc, find_by_name, stop_profile, delete_by_name,
                           ignore_missing=True, delete_by_id=delete_by_id)
                # id удалённого профиля не держим: прервётся создание — строка честно «без профиля»
                db.set_cloud_id(conn, name, None, now)
                db.set_profile_id(conn, name, None, now)
                pid, cid = _do_create(
                    acc, create_profile, to_cloud, get_profile, proxy_type,
                    proxy_override=proxy_override, cloud_group=group,
                    on_created=lambda p: _save_pid(conn, name, p, now),
                    update_profile=update_profile, find_by_name=find_by_name,
                    old_ids=[m.get("id") for m in matches or []])
                res = "replaced" + ("" if cid else "_no_cloud_id")
                # нет cloud_id — стираем старый: он от удалённого профиля и сбивал бы
                # сопоставление по cloud_id (сверка осколков, папок)
                db.set_cloud_id(conn, name, cid or None, now)
                _set_status_unless_paused(conn, name, res, now)
                db.reset_attempts(conn, name, now)   # новые креды → бюджет ретраев заново
                db.clear_action(conn, name, now)
            elif action == "create":
                # Нужен ЧИСТЫЙ профиль под выданные креды: если профиль с таким именем
                # уже есть — удаляем и создаём заново (НЕ переиспользуем). Иначе остались
                # бы старая сессия/куки и старый прокси — а аккаунт теперь другой.
                # delete+create — тот же приём и те же предосторожности, что у replace:
                # папка — где лежал старый профиль (_recreate_group); прокси старого
                # профиля берём, ТОЛЬКО если в БД его нет (иначе профиль уехал бы без
                # прокси — на реальном IP сервера).
                matches = find_by_name(name)
                group = (acc.get("folder") or "").strip() or cloud_group
                proxy_override = None
                has_db_proxy = bool((acc.get("proxy") or "").strip())
                if matches:
                    info = get_info(str(matches[0].get("id"))) or {}
                    group = _recreate_group(acc, info, cloud_group,
                                            db.folder_move_pending(conn, name))
                    if not has_db_proxy:
                        proxy_override = info.get("proxy") or None
                _do_delete(acc, find_by_name, stop_profile, delete_by_name,
                           ignore_missing=True, delete_by_id=delete_by_id)
                # id удалённого профиля не держим: прервётся создание — строка честно «без профиля»
                db.set_cloud_id(conn, name, None, now)
                db.set_profile_id(conn, name, None, now)
                pid, cid = _do_create(
                    acc, create_profile, to_cloud, get_profile, proxy_type,
                    proxy_override=proxy_override, cloud_group=group,
                    on_created=lambda p: _save_pid(conn, name, p, now),
                    update_profile=update_profile, find_by_name=find_by_name,
                    old_ids=[m.get("id") for m in matches or []])  # _save_pid пишет profile_id
                res = "created" + ("" if cid else "_no_cloud_id")
                db.set_cloud_id(conn, name, cid or None, now)   # без cloud_id — старый не держим
                _set_status_unless_paused(conn, name, res, now)
                db.reset_attempts(conn, name, now)
                db.clear_action(conn, name, now)
            else:
                db.set_status(conn, name, f"unknown_action:{action}", now)
                db.clear_action(conn, name, now)   # снять с очереди, чтобы не крутилось
                res = "unknown_action"
        except Exception as exc:  # один аккаунт не роняет весь прогон
            res = f"error: {exc.__class__.__name__}: {exc}"
            # action намеренно НЕ чистим — следующий прогон до-делает (само-восстановление).
            # Но считаем попытки: иначе постоянная ошибка крутится вечно каждые 2 минуты.
            tries = db.increment_attempts(conn, name, now)
            if tries is not None and tries >= RECREATE_MAX_ATTEMPTS:
                db.clear_action(conn, name, now)      # снять с очереди — нужен человек
                res = f"error_final: {exc.__class__.__name__}: {exc}"
            _set_status_unless_paused(conn, name, res, now)

        results.append({"name": name, "action": action, "result": res})
        conn.commit()   # фиксируем каждый аккаунт: при сбое позже не теряем сделанное

    return results


def main() -> None:
    apply = "--apply" in sys.argv[1:]
    with db.connect() as conn:
        accounts = sheets.read_all_accounts()
        skipped: list = []
        import worker
        antik = worker.antik_snapshot()   # осколки по живому /list: их логин не держится
        n = ingest(conn, accounts, skipped=skipped, antik=antik)
        conn.commit()   # снять блокировку записи до сетевых вызовов process_actions
        print(f"→ Ингест: {n} аккаунтов из таблицы в БД")
        for nm, owners in skipped:
            print(f"   ⛔ пропущен {nm}: логин уже выдан — {', '.join(owners)}")

        results = process_actions(conn, apply=apply)
        mode = "ВЫПОЛНЕНО" if apply else "DRY-RUN (изменений нет; добавь --apply для выполнения)"
        print(f"→ Обработка действий [{mode}]: {len(results)}")
        for r in results:
            print(f"   {r['name']}: {r['action']} -> {r['result']}")


if __name__ == "__main__":
    main()
