"""vk_check.py — проверка аккаунтов, запущенная с сайта: настоящий скрипт, поддельный антик."""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from core import db, undetectable
from vk import vk_check

ROOT = Path(vk_check.__file__).resolve().parent.parent


@pytest.fixture
def real(monkeypatch, tmp_path):
    """Скрипт запускается по-настоящему; профили «залочены», поэтому браузер не нужен."""
    opened, delay = [], [0.0]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            data = {}
            if self.path.startswith("/list"):
                time.sleep(delay[0])              # список скрипт спрашивает и перед каждым
                data = {f"p{i}": {"name": f"1.1.{i} Дима", "status": "Locked",
                                  "cloud_group": "[Гоблин] Демвос 1"} for i in range(1, 9)}
            else:
                opened.append(self.path)
            body = json.dumps({"code": 0, "status": "success", "data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # обёртка уводит итоги и брони во временную папку: настоящие файлы тест не трогает
    script = tmp_path / "wrap.py"
    script.write_text(f"""import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from core import undetectable
from profiles import manual_hold
from ops import check_vk
tmp = Path({str(tmp_path)!r})
manual_hold.FILE, check_vk.OUT = tmp / "hold.json", tmp / "out.csv"
check_vk._disk_low = lambda: False
undetectable.BASE_URL = "http://127.0.0.1:{srv.server_port}"
sys.stdout.reconfigure(encoding="utf-8"); sys.stderr.reconfigure(encoding="utf-8")
check_vk.main()
""", encoding="utf-8")
    monkeypatch.setenv("VK_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(vk_check, "SCRIPT", script)
    monkeypatch.setattr(vk_check, "LOG", tmp_path / "log.txt")
    monkeypatch.setattr(vk_check, "_proc", None)
    monkeypatch.setattr(vk_check, "START_WAIT", 40.0)     # занятый компьютер: старт бывает долгим
    yield tmp_path, opened, delay
    if vk_check._proc and vk_check._proc.poll() is None:
        vk_check._proc.kill()
        vk_check._proc.wait(10)
    srv.shutdown()


def _finished():
    until = time.monotonic() + 40
    while time.monotonic() < until:
        st = vk_check.status()
        if st and not st["running"]:
            return st
        time.sleep(0.05)
    raise AssertionError((vk_check.status(), vk_check.LOG.read_text(encoding="utf-8")))


def test_real_script_runs_and_reports(real):
    tmp, opened, _ = real
    assert vk_check.start(["p1", "p2", "p3"], "Демвос", "agent:1", 2) == {}, \
        vk_check.LOG.read_text(encoding="utf-8")
    st = _finished()
    assert (st["done"], st["total"], st["counts"]) == (3, 3, {"занят": 3}), st
    assert st["by"] == "agent:1" and st["what"] == "Демвос" and not st.get("stopped")
    rows = (tmp / "out.csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(rows) == 4 and {r.split(";")[-1] for r in rows[1:]} == {"p1", "p2", "p3"}
    assert not vk_check.running() and not opened          # залоченные не открывали


def test_real_script_stops_when_asked_and_second_is_refused(real):
    _, opened, delay = real
    delay[0] = 0.4
    assert vk_check.start([f"p{i}" for i in range(1, 9)], "Демвос", "agent:1", 1) == {}
    assert vk_check.start(["p1"], "ещё", "agent:1") == {"error": "проверка уже идёт"}
    vk_check.ask_stop()
    st = _finished()
    assert st["stopped"] == "остановлена" and st["done"] < 8
    vk_check._proc.wait(10)
    assert not vk_check.stop_asked()                      # следующую не остановит


def test_start_that_fails_says_why(real):
    r = vk_check.start(["нет такого"], "Демвос", "agent:1")
    assert "в антике уже нет" in r["error"]
    st = vk_check.status()
    assert not st["running"] and "уже нет" in st["stopped"]
