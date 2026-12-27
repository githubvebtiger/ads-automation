"""Запуск сайта: python -m uvicorn webapp:app (задача планировщика AdsWebApp).

Сам сайт — в panel/webapp.py, страница — webapp/index.html."""

from panel.webapp import app  # noqa: F401
