"""Правка импортов в ручных скриптах data/ после раскладки проекта по папкам."""

import ast

import pytest

from ops import fix_data_imports as fx

WHERE = fx.modules()


@pytest.mark.parametrize("old, new", [
    ("import undetectable as u\n", "from core import undetectable as u\n"),
    ("import os, shutil, undetectable\n", "import os, shutil; from core import undetectable\n"),
    ("import db, undetectable as u\r\n", "from core import db; from core import undetectable as u\r\n"),
    ("import vk_login       # noqa: E402\n", "from vk import vk_login       # noqa: E402\n"),
    ("if 1:\n    import housekeeping as hk; x = 1\n", "if 1:\n    from core import housekeeping as hk; x = 1\n"),
    ("from db import (connect,\n    init)\ny = 2\n", "from core.db import connect, init\ny = 2\n"),
])
def test_project_imports_get_their_folder(old, new):
    got, changed = fx.convert(old, WHERE)
    assert got == new and changed and ast.parse(got)
    assert fx.convert(got, WHERE) == (got, [])          # второй раз менять нечего


def test_other_imports_stay(tmp_path):
    same = "import os, sys\nimport check_vk       # лежит в ops, путь прежний\nfrom pathlib import Path\n"
    assert fx.convert(same, WHERE) == (same, [])


def test_files_change_only_with_apply_and_the_old_ones_are_kept(tmp_path):
    f, old = tmp_path / "a.py", "# отчёт\r\nimport undetectable as u\r\n".encode()
    f.write_bytes(old)
    (tmp_path / "broken.py").write_text("import (", encoding="utf-8")
    assert fx.run(tmp_path, False, WHERE) == 1 and f.read_bytes() == old
    assert fx.run(tmp_path, True, WHERE) == 1
    assert f.read_bytes() == "# отчёт\r\nfrom core import undetectable as u\r\n".encode()
    assert (tmp_path / "old_imports" / "a.py").read_bytes() == old
    assert fx.run(tmp_path, True, WHERE) == 0
