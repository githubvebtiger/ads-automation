"""Чтение QR-кода входа Telegram Web (tg://login?token=…) с картинки.

Telegram рисует код скруглёнными точками, со скруглёнными угловыми квадратами и
логотипом в центре — обычный детектор OpenCV такой не узнаёт. Поэтому код
перерисовываем: находим его границы, перебираем размер сетки (21, 25, … модулей),
берём цвет в центре каждого модуля, ставим угловые квадраты в стандартном виде и
отдаём чистую картинку детектору. Ошибочный размер сетки не прочитается: у QR своя
проверка целостности. Логотип закрывает часть модулей — их восстанавливает коррекция
ошибок самого кода.
"""

from __future__ import annotations


def decode(png: bytes) -> str | None:
    """Текст QR-кода с картинки (PNG/JPEG) или None, если прочитать не удалось."""
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None
    _, bw = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # В тёмной теме код светлый на тёмном — тогда модули ищем в инвертированной картинке.
    for picture in (bw, 255 - bw):
        text = _grid(picture, cv2, np)
        if text:
            return text
    return None


def _grid(bw, cv2, np) -> str | None:
    ys, xs = np.where(bw < 128)
    if not len(xs):
        return None
    crop = bw[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    h, w = crop.shape
    finder = np.full((7, 7), 255, np.uint8)
    finder[0, :] = finder[6, :] = finder[:, 0] = finder[:, 6] = 0
    finder[2:5, 2:5] = 0
    detector = cv2.QRCodeDetector()
    for n in range(21, 178, 4):
        cw, ch = w / n, h / n
        if min(cw, ch) < 2:
            break
        k = max(1, int(min(cw, ch) / 4))
        grid = np.zeros((n, n), np.uint8)
        for r in range(n):
            cy = int((r + .5) * ch)
            for c in range(n):
                cx = int((c + .5) * cw)
                grid[r, c] = 0 if crop[cy - k:cy + k + 1, cx - k:cx + k + 1].mean() < 128 else 255
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
            grid[max(r0 - 1, 0):r0 + 8, max(c0 - 1, 0):c0 + 8] = 255
            grid[r0:r0 + 7, c0:c0 + 7] = finder
        big = cv2.resize(grid, (n * 8, n * 8), interpolation=cv2.INTER_NEAREST)
        big = cv2.copyMakeBorder(big, 32, 32, 32, 32, cv2.BORDER_CONSTANT, value=255)
        text, _, _ = detector.detectAndDecode(big)
        if text:
            return text
    return None
