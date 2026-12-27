"""Уборка диска: что удаляем и, главное, чего НЕ трогаем (на временных папках)."""

import os
import time

from core import housekeeping as hk

DAY = 86400


def _touch(path, data=b"x" * 10, age_days=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    t = time.time() - age_days * DAY
    os.utime(path, (t, t))
    return path


def _age(path, days):
    t = time.time() - days * DAY
    os.utime(path, (t, t))


def test_prune_logs_removes_only_old_screenshots_and_dumps(tmp_path):
    old_png = _touch(tmp_path / "a_01.png", age_days=5)
    old_dom = _touch(tmp_path / "a_01_dom.txt", age_days=5)
    fresh = _touch(tmp_path / "b_01.png", age_days=0)
    botlog = _touch(tmp_path / "bot.log", age_days=30)          # лог бота не трогаем
    n, freed = hk.prune_logs(tmp_path, keep_days=3)
    assert n == 2 and freed == 20
    assert not old_png.exists() and not old_dom.exists()
    assert fresh.exists() and botlog.exists()


def _profile(root, pid, age_days=10, sessions=True, crl_versions=0):
    d = root / pid
    _touch(d / "Default" / "Cookies", age_days=age_days)        # вход — не трогаем
    _touch(d / "Default" / "Local Storage" / "x.ldb", age_days=age_days)
    if sessions:
        _touch(d / "Default" / "Sessions" / "Session_1", b"s" * 100, age_days=age_days)
    for i in range(crl_versions):
        v = _touch(d / "CertificateRevocation" / str(100 + i) / "crl", b"c" * 50, age_days=age_days - i * 0.1)
        _age(v.parent, age_days - i * 0.1)
    _age(d / "Default", age_days)
    _age(d, age_days)
    return d


def test_slim_profile_keeps_login_data_and_latest_crl(tmp_path):
    d = _profile(tmp_path, "P1", crl_versions=3)
    freed = hk.slim_profile(d)
    assert freed > 0
    assert (d / "Default" / "Cookies").exists()
    assert (d / "Default" / "Local Storage" / "x.ldb").exists()
    assert not (d / "Default" / "Sessions").exists()
    assert [v.name for v in (d / "CertificateRevocation").iterdir()] == ["102"]   # свежая осталась


def _snapshots(d, kinds=("Session", "Tabs"), n=5, size=100):
    """Снимки вкладок антика: чем больше номер, тем свежее файл."""
    out = {}
    for kind in kinds:
        out[kind] = [_touch(d / "Default" / "Sessions_Encrypted" / f"{kind}_{1000 + i}", b"s" * size,
                            age_days=10 - i) for i in range(n)]
    return out


def test_old_session_snapshots_are_pruned_but_two_newest_of_each_kind_stay(tmp_path):
    d = _profile(tmp_path, "P1", sessions=False)
    _snapshots(d)
    default_mtime = (d / "Default").stat().st_mtime
    freed = hk.prune_session_snapshots(d)
    assert freed == 600                                         # по 3 старых каждого вида
    left = sorted(f.name for f in (d / "Default" / "Sessions_Encrypted").iterdir())
    assert left == ["Session_1003", "Session_1004", "Tabs_1003", "Tabs_1004"]
    assert (d / "Default").stat().st_mtime == default_mtime    # профиль не выглядит открытым
    assert hk.prune_session_snapshots(d) == 0                   # повторный прогон ничего не трогает


def test_session_snapshots_newest_is_chosen_by_number_in_name_not_by_file_date(tmp_path):
    """Браузер восстанавливает снимок с наибольшим временем в имени; дата файла после
    выгрузки профиля из облака может быть любой. Сравниваем числа, а не строки."""
    d = _profile(tmp_path, "P1", sessions=False)
    se = d / "Default" / "Sessions_Encrypted"
    _touch(se / "Session_9", age_days=1)                        # файл свежее всех, но снимок старый
    _touch(se / "Session_10", age_days=8)
    _touch(se / "Session_11", age_days=9)
    hk.prune_session_snapshots(d, keep=1)
    assert [f.name for f in se.iterdir()] == ["Session_11"]


def test_session_snapshots_with_unknown_names_are_left_alone(tmp_path):
    d = _profile(tmp_path, "P1", sessions=False)
    se = d / "Default" / "Sessions_Encrypted"
    _snapshots(d, kinds=("Session",), n=4)
    odd = [_touch(se / n, age_days=20) for n in ("key", "Session_backup", "123_Session", "Session_12.tmp")]
    _touch(se / "sub" / "Session_1", age_days=20)               # вложенные папки не разбираем
    hk.prune_session_snapshots(d)
    assert all(f.exists() for f in odd) and (se / "sub" / "Session_1").exists()
    assert sorted(f.name for f in se.iterdir() if f.name.startswith("Session_1")) == [
        "Session_1002", "Session_1003", "Session_12.tmp"]


def test_session_snapshots_keep_at_least_one_and_ignore_missing_dir(tmp_path):
    d = _profile(tmp_path, "P1", sessions=False)
    assert hk.prune_session_snapshots(d) == 0                   # папки нет — не падаем
    _snapshots(d, kinds=("Session",), n=3)
    hk.prune_session_snapshots(d, keep=0)                       # ноль не стирает всё
    assert len(list((d / "Default" / "Sessions_Encrypted").iterdir())) == 1


def test_slim_profile_prunes_session_snapshots_and_keeps_login_data(tmp_path):
    d = _profile(tmp_path, "P1")
    _snapshots(d)
    hk.slim_profile(d)
    assert len(list((d / "Default" / "Sessions_Encrypted").iterdir())) == 4
    assert (d / "Default" / "Cookies").exists()
    assert (d / "Default" / "Local Storage" / "x.ldb").exists()


def test_run_prunes_snapshots_only_in_idle_profiles(tmp_path):
    root = tmp_path / "profiles"
    for pid, age in (("IDLE", 5), ("RUN", 5), ("RECENT", 0)):
        _snapshots(_profile(root, pid, age_days=age, sessions=False))
        _age(root / pid / "Default", age)
    for i in range(4):
        _profile(root, f"L{i}", age_days=5)
    profiles = [{"id": f"L{i}"} for i in range(4)] + [
        {"id": "IDLE"}, {"id": "RUN", "status": "Started"}, {"id": "RECENT"}]
    hk.run(root, tmp_path / "logs", lambda: profiles, sleep=lambda s: None)
    count = lambda pid: len(list((root / pid / "Default" / "Sessions_Encrypted").iterdir()))
    assert count("IDLE") == 4 and count("RUN") == 10 and count("RECENT") == 10


def test_orphan_dirs_need_two_snapshots_and_age(tmp_path):
    for i in range(10):
        _profile(tmp_path, f"LIVE{i}")
    gone_old = _profile(tmp_path, "GONE", age_days=5)
    gone_new = _profile(tmp_path, "FRESH", age_days=0)
    flicker = _profile(tmp_path, "FLICK", age_days=5)
    (tmp_path / "service").mkdir()                              # не профиль (нет Default)
    live = {f"LIVE{i}" for i in range(10)}
    out = hk.orphan_profile_dirs(tmp_path, live, live | {"FLICK"}, min_age_days=2)
    assert [d.name for d in out] == ["GONE"]                   # свежий и «мигнувший» — нет
    assert gone_new.exists() and flicker.exists() and gone_old.exists()


def test_orphan_dirs_refuse_when_too_many_look_deleted(tmp_path):
    """Антик вернул неполный список: «удалёнными» выглядят 40% папок — ничего не удаляем
    (иначе стёрли бы живые профили с куками) и объясняем почему."""
    for i in range(6):
        _profile(tmp_path, f"P{i}", age_days=5)
    for i in range(4):
        _profile(tmp_path, f"MISS{i}", age_days=5)
    live = {f"P{i}" for i in range(6)}
    why = []
    assert hk.orphan_profile_dirs(tmp_path, live, live, why=why) == []
    assert why and "неполный" in why[0]


def test_running_by_cloud_id_is_not_slimmed(tmp_path):
    """Папка облачного профиля может называться по cloud_id — открытый не трогаем."""
    root = tmp_path / "profiles"
    for i in range(4):
        _profile(root, f"L{i}", age_days=5)
    _profile(root, "CLOUD1", age_days=5)
    profiles = [{"id": f"L{i}"} for i in range(4)] + [{"id": "X1", "cloud_id": "CLOUD1", "status": "Locked"}]
    hk.run(root, tmp_path / "logs", lambda: profiles, sleep=lambda s: None)
    assert (root / "CLOUD1" / "Default" / "Sessions").exists()


def test_orphan_dirs_skip_when_list_looks_incomplete(tmp_path):
    for i in range(6):
        _profile(tmp_path, f"P{i}", age_days=5)
    # /list узнаёт только 2 папки из 6 — похоже на неполный ответ: никого не удаляем
    assert hk.orphan_profile_dirs(tmp_path, {"P0", "P1"}, {"P0", "P1"}) == []


def test_run_cleans_orphans_and_idle_profiles_but_not_running_or_recent(tmp_path):
    root, logs = tmp_path / "profiles", tmp_path / "logs"
    for i in range(8):
        _profile(root, f"L{i}", age_days=5)
    _profile(root, "RUN", age_days=5)                           # открыт сейчас
    _profile(root, "RECENT", age_days=0)                        # только что закрыт
    _profile(root, "DEAD", age_days=5)                          # удалён в антике
    _touch(logs / "x_01.png", age_days=5)
    profiles = [{"id": f"L{i}"} for i in range(8)] + [
        {"id": "RUN", "status": "Started"}, {"id": "RECENT", "status": "Available"}]
    res = hk.run(root, logs, lambda: profiles, sleep=lambda s: None, delete_orphans=True)
    assert res["logs"] == 1 and res["orphans"] == 1 and res["slimmed"] == 8
    assert not (root / "DEAD").exists()
    assert (root / "RUN" / "Default" / "Sessions").exists()
    assert (root / "RECENT" / "Default" / "Sessions").exists()
    assert not (root / "L0" / "Default" / "Sessions").exists()
    assert (root / "L0" / "Default" / "Cookies").exists()


def test_run_touches_no_profiles_when_antik_is_down(tmp_path):
    root = tmp_path / "profiles"
    _profile(root, "A", age_days=5)

    def down():
        raise RuntimeError("antik down")
    res = hk.run(root, tmp_path / "logs", down, sleep=lambda s: None)
    assert res["orphans"] == 0 and res["slimmed"] == 0
    assert (root / "A" / "Default" / "Sessions").exists()



def test_profiles_of_live_accounts_in_db_are_never_deleted(tmp_path):
    """Папку профиля, который числится в базе за живым аккаунтом, не удаляем, даже
    если антик (неполный список) её не показал."""
    for i in range(10):
        _profile(tmp_path, f"L{i}", age_days=5)
    _profile(tmp_path, "MINE", age_days=5)
    _profile(tmp_path, "GONE", age_days=5)
    live = {f"L{i}" for i in range(10)}
    out = hk.orphan_profile_dirs(tmp_path, live, live, protected={"MINE"})
    assert [d.name for d in out] == ["GONE"]


def test_orphan_deletions_are_capped_per_run(tmp_path, monkeypatch):
    monkeypatch.setattr(hk, "ORPHAN_MAX_PER_RUN", 2)
    for i in range(20):
        _profile(tmp_path, f"L{i}", age_days=5)
    for i in range(4):
        _profile(tmp_path, f"G{i}", age_days=5)
    live = {f"L{i}" for i in range(20)}
    why = []
    assert len(hk.orphan_profile_dirs(tmp_path, live, live, why=why)) == 2
    assert why


def test_run_aborts_profile_cleanup_when_list_has_no_ids(tmp_path):
    root = tmp_path / "profiles"
    _profile(root, "A", age_days=5)
    res = hk.run(root, tmp_path / "logs", lambda: [{"name": "A"}], sleep=lambda s: None)
    assert res["orphans"] == 0 and res["slimmed"] == 0 and res["notes"]
    assert (root / "A" / "Default" / "Sessions").exists()



def test_bot_mode_never_deletes_orphan_profile_dirs(tmp_path):
    """Режим бота (по умолчанию): папки удалённых профилей только считаем — удаляет
    человек. Даже при «правильном» списке: за ними могут быть живые профили."""
    root = tmp_path / "profiles"
    for i in range(8):
        _profile(root, f"L{i}", age_days=5)
    _profile(root, "DEAD", age_days=5)
    res = hk.run(root, tmp_path / "logs", lambda: [{"id": f"L{i}"} for i in range(8)],
                 sleep=lambda s: None)
    assert (root / "DEAD").exists() and res["orphans"] == 0
    assert any("вручную" in n for n in res["notes"])
