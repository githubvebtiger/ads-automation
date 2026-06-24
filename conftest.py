"""Гарантирует, что корень проекта в sys.path, чтобы тесты импортировали модули."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))
