"""Синхронизация профилей по командам из таблицы (через БД).

Поток:
  1. ingest: читаем все вкладки таблицы → upsert в БД (новые аккаунты + команды action).
  2. process_actions: берём из БД очередь action (create/delete/replace), выполняем
     через Undetectable, пишем cloud_id/status обратно в БД, чистим action.

По умолчанию DRY-RUN — печатает, что будет сделано, но НЕ выполняет (удаление
необратимо). Реальное выполнение — с флагом --apply.

Запуск на сервере:
    python -m profiles.sync_profiles            # сухой прогон (показать намеченное)
    python -m profiles.sync_profiles --apply    # выполнить
"""

import logging
import os
import random
import re
import sys
import time

from core import db, redact, sheets, undetectable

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
               find_by_name=None, old_ids=(),
               problems: list | None = None) -> tuple[str | None, str | None]:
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

    problems — сюда причины словами антика, если профиль НЕ оказался в cloud_group.
    Раньше их глотали: профили оставались локальными без папки, а почему — не узнать.
    """
    errors = []

    def send_to_cloud():
        try:
            to_cloud([pid], group=cloud_group)
        except Exception as exc:
            errors.append(f"перенос в папку: {exc}")
    config = {"name": undetectable.clean_name(acc["name"]), "os": "Windows", "browser": "Chrome"}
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
            errors.append(f"создание в папке: {exc}")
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
                    except Exception as exc:
                        errors.append(f"перенос в папку: {exc}")
                    else:
                        if undetectable.MOVE_VERIFY_PAUSE:      # облако применяет не сразу
                            time.sleep(undetectable.MOVE_VERIFY_PAUSE)
                        info = read_info() or info
                decided = True
            elif info.get("cloud_id") and not created_cloud:
                # облачный (тоcloud отката прошёл), папка ещё не заполнена — проверим позже
                pass
            elif not created_cloud and not info.get("cloud_id"):
                send_to_cloud()
                decided = True
                continue                       # перечитаем — за cloud_id
        if decided and info.get("cloud_id"):
            break
    if not decided:
        if not info.get("cloud_id"):
            # облачные поля так и не появились (старый антик не понял type) — страхуемся
            send_to_cloud()
        info = read_info() or info
    elif cloud_group and not info.get("cloud_id"):
        # tocloud отправили на последнем чтении — перечитываем за cloud_id
        if undetectable.MOVE_VERIFY_PAUSE:
            time.sleep(undetectable.MOVE_VERIFY_PAUSE)
        info = read_info() or info
    if cloud_group and problems is not None:
        now_in = undetectable._folder_of(info)
        # облачный с ещё не заполненной папкой, если перенос не отклонён, — не тревога:
        # поле приходит позже
        refused = any(e.startswith("перенос") for e in errors)
        if now_in != cloud_group and (now_in or refused or not info.get("cloud_id")):
            problems.extend(dict.fromkeys(redact.clean(e)[:300] for e in errors)
                            or [f"профиль оказался в папке «{now_in}»" if now_in else
                                "антик ответил «успешно», но профиль остался без папки"])
    return pid, info.get("cloud_id")


class NoProxy(Exception):
    """Прокси нет ни в панели, ни в старом профиле: новый вышел бы на реальный IP сервера."""


class ProfileConflict(Exception):
    """Непонятно, какой профиль антика принадлежит аккаунту: ничего не удаляем и не
    создаём, решает человек. Текст — причина словами, её увидит админ."""


# Статусы, при которых по аккаунту точно ничего не идёт: ни заявки, ни входа, ни повтора,
# ни ручной работы в профиле (капча, код из SMS, разморозка страницы, вход руками; пауза
# могла лечь поверх любого из них). Незнакомый статус сюда не входит — считаем занятым.
IDLE_STATUSES = {"", "logged_in", "already_logged_in", "cancelled", "no_account",
                 "no_profile", "wrong_password", "auth_forbidden"}


def _old_record(name: str, other: dict) -> bool:
    """other — прежняя запись того же аккаунта: профиль в антике переименовали («4.4.3
    Валерий Геннадьевич» → «4.4.3 Валерий Романович»), а строка в панели осталась. Номер и
    имя те же, отличается только отчество, и по старой строке ничего не идёт. Вызывать,
    когда профиль в антике уже называется name."""
    a = undetectable.norm_name(name).split()
    b = undetectable.norm_name(other.get("name")).split()
    if not (len(a) == len(b) == 3 and a[:2] == b[:2] and re.fullmatch(r"\d+(\.\d+)+", a[0])):
        return False
    busy = (other.get("request") or other.get("action") or other.get("held_action") or "").strip()
    return not busy and (other.get("status") or "").strip() in IDLE_STATUSES


def _old_profiles(conn, acc, find_by_name, find_own, renamed=None,
                  spared=None) -> list[dict]:
    """Профили, которые можно удалить перед пересозданием; свой (по id из базы) — первым.
    ProfileConflict, если удаление могло бы снести чужой профиль:
      * профиль, который помнит панель, в антике назван иначе, а с нужным именем профиля
        нет — его могли отдать другому аккаунту, а создать рядом новый — получить дубль;
      * профилей с таким именем несколько, и они в разных папках — возможно, это разные
        аккаунты. Исключение — папка выбрана в заявке явно (не угадана по пачке) и в ней
        есть такой профиль: удаляем только профили из неё, остальные не трогаем и
        складываем в spared. В одной папке — настоящий дубль, удаляем все;
      * найденный профиль привязан и к другому аккаунту панели (кроме случая, когда у того
        в антике есть свой профиль с его именем — тогда привязка устарела, — и кроме прежней
        записи этого же аккаунта, см. _old_record) — или мог бы: аккаунт
        записан в панели дважды (лишний пробел, регистр), а профиль по id не наш.
    renamed — список, куда сложить имена прежних записей; None — не делать для них
    исключения (удаление без пересоздания)."""
    name = acc["name"]
    ids = {str(i) for i in (acc.get("profile_id"), acc.get("cloud_id")) if i}

    def own(p):
        return bool(ids & {str(p.get("id") or ""), str(p.get("cloud_id") or "")})

    matches = sorted(find_by_name(name) or [], key=lambda p: not own(p))
    # «чужие», которые прошлый проход решил не трогать (remember_spared), — не трогаем и сейчас
    known = {str(i) for i in db.old_profile(acc).get("spared") or []}
    if known:
        if spared is not None:
            spared.extend(m for m in matches if str(m.get("id")) in known)
        matches = [m for m in matches if str(m.get("id")) not in known]
    if ids and not any(own(m) for m in matches):
        p = find_own(ids)
        if p and undetectable.norm_name(p.get("name")) == undetectable.norm_name(name):
            matches.insert(0, p)                # появился между двумя чтениями списка
        elif p and not matches:
            raise ProfileConflict(f"профиль аккаунта в антике называется «{p.get('name')}»")
    folder_of = lambda m: str(undetectable._folder_of(m) or "").strip()  # noqa: E731
    folders = sorted({folder_of(m) for m in matches})
    if len(folders) > 1:
        chosen = "" if acc.get("folder_guess") else (acc.get("folder") or "").strip()
        mine = [m for m in matches if chosen and folder_of(m) == chosen]
        if not mine:
            listed = ", ".join(f"«{f}»" if f else "без папки" for f in folders)
            hint = (f"; в выбранной в заявке папке «{chosen}» такого профиля нет" if chosen else
                    " — выберите в заявке папку этого аккаунта: удалится профиль из неё, "
                    "остальные не тронем")
            raise ProfileConflict(f"в антике профилей с этим именем: {len(matches)}, и они "
                                  f"в разных папках: {listed}{hint}")
        if spared is not None:
            spared.extend(m for m in matches if m not in mine)
        matches = mine
    mids = [str(i) for m in matches for i in (m.get("id"), m.get("cloud_id")) if i]
    if mids:
        marks = ",".join("?" * len(mids))
        others = conn.execute(
            f"SELECT * FROM accounts WHERE name<>? AND COALESCE(status,'')<>'deleted' "
            f"AND (profile_id IN ({marks}) OR cloud_id IN ({marks}))",
            (name, *mids, *mids)).fetchall()
        for other in map(dict, others):
            if [p for p in find_by_name(other["name"]) if str(p.get("id")) not in mids]:
                continue
            # помнит панель у аккаунта другой профиль — значит, это два аккаунта, а не один
            if renamed is not None and (not ids or all(own(m) for m in matches)) \
                    and _old_record(name, other):
                renamed.append(other["name"])
                continue
            raise ProfileConflict(
                f"этот же профиль привязан в панели к аккаунту «{other['name']}». "
                "Если это прежняя запись того же аккаунта, уберите её в боте: "
                "«🗑 Убрать из очереди»")
    if not all(own(m) for m in matches):
        want = undetectable.norm_name(name)
        for r in conn.execute("SELECT name FROM accounts WHERE name<>? "
                              "AND COALESCE(status,'')<>'deleted'", (name,)):
            if undetectable.norm_name(r["name"]) == want:
                raise ProfileConflict(f"аккаунт записан в панели дважды: «{name}» и «{r['name']}» — "
                                      "уберите лишнюю запись в боте: «🗑 Убрать из очереди»")
    return matches


# Сколько раз перечитываем /list после удаления: облачный профиль пропадает не мгновенно.
DELETE_VERIFY_TRIES = 5


def _do_delete(matches, stop_profile, delete_by_id, present) -> bool:
    """Удаляет профили matches (их выбрал _old_profiles) — только ПО ID: имя в антике
    могли успеть отдать другому профилю. Запущенные сначала останавливает. Пусто — не
    ошибка (уже удалён). Затем убеждаемся, что их больше нет в списке: иначе создали бы
    второй профиль рядом с неудалённым. Не пропали — исключение: действие останется в
    очереди, следующий проход повторит."""
    if not matches:
        return False                        # нечего удалять — считаем удалённым
    for m in matches:                       # гасим ВСЕ запущенные (на случай дублей)
        if str(m.get("status")).lower() == "started":
            stop_profile(str(m.get("id")))
    for m in matches:
        delete_by_id(str(m.get("id")))
    ids, problem = [str(m.get("id")) for m in matches], None
    for attempt in range(DELETE_VERIFY_TRIES):
        if attempt and undetectable.MOVE_VERIFY_PAUSE:
            time.sleep(undetectable.MOVE_VERIFY_PAUSE)
        try:
            if not present(ids):
                return True
            problem = None
        except undetectable.UndetectableError as exc:
            problem = exc                   # список не прочитался — пробуем ещё
    raise undetectable.UndetectableError(
        f"не удалось проверить удаление старого профиля: {problem}" if problem else
        "старый профиль не удалился: антик принял команду, но профиль остался в списке")


def _log_spared(conn, name: str, spared: list[dict], now) -> None:
    """Одноимённые профили из других папок, которые замена не тронула: запоминаем их
    (следующий проход их тоже не тронет) и пишем в лог — один раз, а не каждый проход."""
    if not spared:
        return
    db.remember_spared(conn, name, [m.get("id") for m in spared])
    where = ", ".join(sorted({f"«{undetectable._folder_of(m)}»" if undetectable._folder_of(m)
                              else "без папки" for m in spared}))
    note = ("профиль с этим именем есть и в папке " + where +
            " — его не трогаем: удаляем только из папки, выбранной в заявке")
    last = next((e["detail"] for e in db.account_log(conn, name, 20) if e["kind"] == "note"), "")
    if last != note:
        db.log_event(conn, name, "note", note, now)


CONFLICT_STATUS = "profile_conflict"
_CONFLICT_NOTE = "замена остановлена: "


def _mark_conflict(conn, name: str, reason: str, now) -> bool:
    """Ставит статус «проверьте профиль в антике». action НЕ снимаем: с ним аккаунт не
    уйдёт во вход (новые данные попали бы в чужой профиль), а когда профиль в антике
    поправят, замена продолжится сама. True — об этой причине ещё не сообщали."""
    note = _CONFLICT_NOTE + reason
    cur = db.get_account(conn, name) or {}
    if cur.get("status") == CONFLICT_STATUS:
        last = next((e["detail"] for e in db.account_log(conn, name, 50)
                     if e["kind"] == "note" and (e["detail"] or "").startswith(_CONFLICT_NOTE)), "")
        if last == note:
            return False
    elif not _set_status_unless_paused(conn, name, CONFLICT_STATUS, now):
        return False
    db.log_event(conn, name, "note", note, now)
    return True


def _conflict_text(conflicts: list[tuple[str, str]], limit: int = 15) -> str:
    """Сообщение админам — одно на проход."""
    lines = [f"• {n}: {why}" for n, why in conflicts[:limit]]
    if len(conflicts) > limit:
        lines.append(f"…и ещё {len(conflicts) - limit}")
    return ("⚠ Замена остановлена, чтобы не удалить чужой профиль:\n" + "\n".join(lines)
            + "\nПоправьте в антике: имя профиля должно совпадать с именем в панели, и "
              "профиль с таким именем должен быть один. Верное имя — в антике? Сайт: «Аккаунты» → "
              "отметить → «Ещё» → «Имя из антика». Если прежний профиль теперь у "
              "другого аккаунта, его не трогайте: создайте профиль с именем из панели и "
              "нужным прокси. Замена продолжится сама.")


def _no_folder_text(items: list[tuple[str, str, str]], limit: int = 15) -> str:
    """Сообщение админам: профили созданы, но не в своей папке. Причины — по разу."""
    lines = [f"• {n} — «{g}»" for n, g, _ in items[:limit]]
    if len(items) > limit:
        lines.append(f"…и ещё {len(items) - limit}")
    whys = list(dict.fromkeys(w for _, _, w in items))[:3]
    return ("⚠ Профили созданы, но в папку не попали:\n" + "\n".join(lines)
            + "\nОтвет антика: " + "\n".join(whys)
            + "\nКогда причина устранена, назначьте папку на сайте: «Аккаунты» → отметить → "
              "«В папку…».")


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
                    to_cloud=undetectable.to_cloud,
                    get_profile=undetectable.get_profile,
                    update_profile=undetectable.update_profile,
                    find_by_name=undetectable.find_profiles_like,
                    find_own=undetectable.find_profile_by_ids,
                    present=undetectable.profiles_present,
                    stop_profile=undetectable.stop_profile,
                    get_info=undetectable.get_profile_info,
                    delete_by_id=undetectable.delete_profile,
                    proxy_type=PROXY_TYPE, cloud_group=CLOUD_GROUP,
                    notify=()) -> list[dict]:
    """Обрабатывает очередь action из БД. apply=False — только показать (dry-run).
    notify — chat_id админов: им уходит сообщение об остановленных заменах.

    Ошибка по одному аккаунту не роняет остальные (пишется в status).
    """
    results, conflicts, no_folder = [], [], []
    for acc in db.pending_actions(conn):
        name = acc["name"]
        if apply:
            # очередь прочитана в начале прохода, а он идёт минуты: за это время могли
            # вписать прокси или нажать «Стоп»
            acc = db.get_account(conn, name) or {}
            if not (acc.get("action") or "").strip():
                continue
        action = (acc["action"] or "").strip().lower()

        if not apply:
            results.append({"name": name, "action": action, "result": "dry_run"})
            continue

        stopped = acc.get("status") == CONFLICT_STATUS    # остановка ещё не снята
        try:
            if action == "delete":
                spared = []
                matches = _old_profiles(conn, acc, find_by_name, find_own, spared=spared)
                stopped = False
                _log_spared(conn, name, spared, now)
                conn.commit()
                _do_delete(matches, stop_profile, delete_by_id, present)
                db.set_status(conn, name, "deleted", now)
                db.clear_action(conn, name, now)
                res = "deleted"
            elif action in ("replace", "create"):
                # Нужен ЧИСТЫЙ профиль под выданные креды: старый удаляем и создаём заново
                # (и при create — НЕ переиспользуем: остались бы прежние сессия, куки и
                # прокси, а аккаунт теперь другой). Папка — где лежал старый профиль
                # (_recreate_group). Если create упадёт — action НЕ очистится (следующий
                # прогон до-создаст; само-восстановление).
                renamed, spared = [], []
                matches = _old_profiles(conn, acc, find_by_name, find_own, renamed, spared)
                stopped = False
                # старый профиль мог удалить прошлый, сорвавшийся проход — берём то, что
                # он запомнил (ниже перекроется живым профилем, если тот на месте)
                kept, has_db_proxy = db.old_profile(acc), bool((acc.get("proxy") or "").strip())
                proxy_override = None if has_db_proxy else (kept.get("proxy") or None)
                group = kept.get("group") or (acc.get("folder") or "").strip() or cloud_group
                old_id = str(matches[0].get("id")) if matches else ""
                # остаток прошлого прохода — второй дубль или новый профиль, созданный
                # наполовину: его прокси и папка нам не указ. А профиль, который создал
                # человек (разбирая остановку), — указ.
                leftover = (kept.get("id") not in (None, "", old_id)
                            and old_id in {*(kept.get("dups") or ()), str(acc.get("profile_id") or "")})
                if matches and not leftover:
                    info = get_info(old_id) or {}
                    pending = db.folder_move_pending(conn, name)
                    if pending or undetectable._folder_of(info) or not kept.get("group"):
                        group = _recreate_group(acc, info, cloud_group, pending)
                    # прокси из панели (БД) — источник истины; прокси старого профиля
                    # берём ТОЛЬКО если в БД его нет (чтобы не потерять рабочий прокси и
                    # не выпустить профиль на реальный IP сервера)
                    if not has_db_proxy:
                        proxy_override = info.get("proxy") or proxy_override
                    db.remember_old_profile(conn, name, old_id, proxy_override, group,
                                            [str(m.get("id")) for m in matches[1:]])
                    conn.commit()
                if not (has_db_proxy or proxy_override):
                    raise NoProxy()             # до удаления: старый профиль остаётся цел
                # Прежнюю запись закрываем ДО удаления: профиль уже под новым именем, а живая
                # запись без профиля привела бы к дублю. Сорвёмся дальше — эта запись так и
                # останется закрытой, а замену доделает следующий проход.
                for old in renamed:
                    db.log_event(conn, name, "note", f"профиль в антике раньше назывался «{old}» — "
                                 "заменяем его", now)
                    db.log_event(conn, old, "note", f"профиль в антике переименован в «{name}» — "
                                 "заменяется под этим именем", now)
                    db.set_status(conn, old, "deleted", now)
                _log_spared(conn, name, spared, now)
                conn.commit()
                _do_delete(matches, stop_profile, delete_by_id, present)
                # id удалённого профиля не держим: прервётся создание — строка честно «без профиля»
                db.set_cloud_id(conn, name, None, now)
                db.set_profile_id(conn, name, None, now)
                conn.commit()                   # дальше сеть: не держим блокировку записи
                problems = []
                pid, cid = _do_create(
                    acc, create_profile, to_cloud, get_profile, proxy_type,
                    proxy_override=proxy_override, cloud_group=group,
                    on_created=lambda p: _save_pid(conn, name, p, now),   # пишет profile_id
                    update_profile=update_profile, find_by_name=find_by_name,
                    # одноимённый профиль из чужой папки — не «наш новый», даже если
                    # создание облачным сорвалось и мы ищем, не появился ли профиль
                    old_ids=[m.get("id") for m in (*matches, *spared)], problems=problems)
                if problems:
                    why = "; ".join(problems)
                    db.log_event(conn, name, "note",
                                 f"профиль создан, но не в папке «{group}»: {why}", now)
                    logging.getLogger("vkbot").warning(          # logs\\bot.log: вывод print
                        "[folder] %s: не в папке «%s»: %s", name, group, why)   # туда не идёт
                    no_folder.append((name, group, why))
                res = ("replaced" if action == "replace" else "created") + ("" if cid else "_no_cloud_id")
                # нет cloud_id — стираем старый: он от удалённого профиля и сбивал бы
                # сопоставление по cloud_id (сверка осколков, папок)
                db.set_cloud_id(conn, name, cid or None, now)
                _set_status_unless_paused(conn, name, res, now)
                db.reset_attempts(conn, name, now)   # новые креды → бюджет ретраев заново
                db.clear_action(conn, name, now)
            else:
                db.set_status(conn, name, f"unknown_action:{action}", now)
                db.clear_action(conn, name, now)   # снять с очереди, чтобы не крутилось
                res = "unknown_action"
        except ProfileConflict as exc:
            res = CONFLICT_STATUS
            if _mark_conflict(conn, name, str(exc), now):
                conflicts.append((name, str(exc)))
        except NoProxy:
            # ждём человека: впишет прокси и нажмёт «Заменить»/«Повторить»
            res = "no_profile"
            db.hold_action(conn, name, now)
            db.log_event(conn, name, "note", "нет прокси ни в панели, ни в старом профиле — "
                         "профиль не тронут, впишите прокси и повторите", now)
            _set_status_unless_paused(conn, name, res, now)
        except Exception as exc:  # один аккаунт не роняет весь прогон
            if stopped and isinstance(exc, undetectable.UndetectableError):
                # антик недоступен, профили проверить не смогли — остановка в силе:
                # попытки не тратим, статус не меняем
                results.append({"name": name, "action": action, "result": CONFLICT_STATUS})
                conn.commit()
                continue
            res = f"error: {exc.__class__.__name__}: {exc}"
            # action намеренно НЕ чистим — следующий прогон до-делает (само-восстановление).
            # Но считаем попытки: иначе постоянная ошибка крутится вечно каждые 2 минуты.
            tries = db.increment_attempts(conn, name, now)
            if tries is not None and tries >= RECREATE_MAX_ATTEMPTS:
                db.hold_action(conn, name, now)       # снять с очереди — нужен человек
                res = f"error_final: {exc.__class__.__name__}: {exc}"
            _set_status_unless_paused(conn, name, res, now)

        results.append({"name": name, "action": action, "result": res})
        conn.commit()   # фиксируем каждый аккаунт: при сбое позже не теряем сделанное

    if conflicts or no_folder:
        for chat in sorted(notify or ()):
            if conflicts:
                db.enqueue_notify(conn, chat, _conflict_text(conflicts))
            if no_folder:
                db.enqueue_notify(conn, chat, _no_folder_text(no_folder))
        conn.commit()
    return results


def main() -> None:
    apply = "--apply" in sys.argv[1:]
    with db.connect() as conn:
        accounts = sheets.read_all_accounts()
        skipped: list = []
        from service import worker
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
