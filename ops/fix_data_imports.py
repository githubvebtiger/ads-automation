"""Ручные скрипты в data/ (их нет в git) после раскладки проекта по папкам: заменить
старые `import undetectable as u` на `from core import undetectable as u`.

    python ops\\fix_data_imports.py           # показать, что изменится
    python ops\\fix_data_imports.py --apply   # исправить; прежние файлы — в data/old_imports

Повторный запуск безопасен: уже исправленные файлы не трогает.
"""

import ast
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("core", "vk", "profiles", "tg", "service", "panel")


def modules(root: Path = ROOT) -> dict[str, str]:
    """{модуль: папка, где он теперь лежит}"""
    return {f.stem: p for p in PACKAGES for f in sorted((root / p).glob("*.py")) if f.stem != "__init__"}


def convert(text: str, where: dict[str, str]) -> tuple[str, list[str]]:
    """Текст с новыми импортами и список новых строк. Остальное — байт в байт."""
    lines, changed = text.splitlines(keepends=True), []
    found = [n for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    for n in sorted(found, key=lambda n: (n.lineno, n.col_offset), reverse=True):
        raw = lines[n.lineno - 1].encode("utf-8")
        if isinstance(n, ast.Import):
            if not any(a.name in where for a in n.names):
                continue
            plain = [a for a in n.names if a.name not in where]
            parts = ["import " + ", ".join(_as(a) for a in plain)] if plain else []
            parts += [f"from {where[a.name]} import {_as(a)}" for a in n.names if a.name in where]
            new = "; ".join(parts)
        elif n.level == 0 and n.module in where:
            new = f"from {where[n.module]}.{n.module} import " + ", ".join(_as(a) for a in n.names)
        else:
            continue
        tail = lines[n.end_lineno - 1].encode("utf-8")[n.end_col_offset:]
        lines[n.lineno - 1:n.end_lineno] = [(raw[:n.col_offset] + new.encode("utf-8") + tail).decode("utf-8")]
        changed.insert(0, new)
    return "".join(lines), changed


def _as(a) -> str:
    return a.name + (f" as {a.asname}" if a.asname else "")


def run(data: Path, apply: bool, where: dict[str, str]) -> int:
    count = 0
    for f in sorted(data.glob("*.py")):
        try:
            raw = f.read_bytes()
            bom = raw.startswith(b"\xef\xbb\xbf")
            new, changed = convert(raw[3 if bom else 0:].decode("utf-8"), where)
            ast.parse(new)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            print(f"{f.name}: пропущен, не прочитан ({type(exc).__name__})")
            continue
        if not changed:
            continue
        count += 1
        print(f"{f.name}: " + " | ".join(changed))
        if apply:
            keep = data / "old_imports" / f.name
            keep.parent.mkdir(exist_ok=True)
            if not keep.exists():
                shutil.copy2(f, keep)
            f.write_bytes((b"\xef\xbb\xbf" if bom else b"") + new.encode("utf-8"))
    return count


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    apply = "--apply" in sys.argv[1:]
    n = run(ROOT / "data", apply, modules())
    print(f"Исправлено файлов: {n}" if apply else f"Нужно исправить файлов: {n}. Выполнить: "
          "python ops\\fix_data_imports.py --apply")


if __name__ == "__main__":
    main()
