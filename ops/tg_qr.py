"""Чтение QR-кода входа Telegram Web (tg://login?token=…) со снимка — на чистом Python.

Без OpenCV и NumPy: их колёса собраны под новые наборы инструкций процессора, и на
VPS со старым виртуальным процессором NumPy не загружается вовсе («NumPy was built
with baseline optimizations…»). Здесь всё своё и короткое:

* PNG → яркость пикселей (zlib из стандартной библиотеки);
* Telegram рисует код скруглёнными точками с логотипом в центре — поэтому перебираем
  размер сетки (21, 25, … модулей), берём цвет в центре каждого модуля и получаем
  чистую матрицу. Ошибочный размер не прочитается: у QR своя проверка целостности;
* матрица → текст: формат (уровень коррекции и маска), снятие маски, чтение байтов,
  разбор блоков и исправление ошибок Рида — Соломона (логотип закрывает часть модулей,
  их восстанавливает сам код);
* тёмная тема (светлый код на тёмном) — второй проход с обратной яркостью.

Таблицы и порядок обхода — по стандарту QR (ISO/IEC 18004), как в эталонной
реализации Nayuki (qrcodegen). Все версии 1–40 (код входа Telegram — версия 4).
"""

from __future__ import annotations

import struct
import zlib

# --- PNG -------------------------------------------------------------------------------

def png_gray(png: bytes) -> tuple[int, int, list[int]] | None:
    """PNG (8 бит, без чересстрочности) → (ширина, высота, яркость 0..255 построчно)."""
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, head = 8, [], None
    while pos + 8 <= len(png):
        size, kind = struct.unpack(">I4s", png[pos:pos + 8])
        body = png[pos + 8:pos + 8 + size]
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        pos += 12 + size
    if not head:
        return None
    w, h, depth, color, _, _, interlace = head
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
    if depth != 8 or interlace or not channels:
        return None
    raw = zlib.decompress(b"".join(idat))
    bpp, stride = channels, w * channels
    out, prev, i = [], bytearray(stride), 0
    for _ in range(h):
        ftype, line = raw[i], bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        if ftype == 1:
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif ftype == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif ftype == 3:
            for x in range(stride):
                left = line[x - bpp] if x >= bpp else 0
                line[x] = (line[x] + ((left + prev[x]) >> 1)) & 255
        elif ftype == 4:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b, c = prev[x], (prev[x - bpp] if x >= bpp else 0)
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pred) & 255
        for x in range(0, stride, channels):
            if channels >= 3:
                v = (line[x] * 299 + line[x + 1] * 587 + line[x + 2] * 114) // 1000
            else:
                v = line[x]
            if channels in (2, 4):                      # прозрачность — на белом
                a = line[x + channels - 1]
                v = (v * a + 255 * (255 - a)) // 255
            out.append(v)
        prev = line
    return w, h, out


# --- Рид — Соломон над GF(256), многочлен 0x11D, корни α^0…α^(k-1) -------------------------

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _div(a: int, b: int) -> int:
    return 0 if a == 0 else _EXP[(_LOG[a] - _LOG[b]) % 255]


def _pow(a: int, p: int) -> int:
    return _EXP[(_LOG[a] * p) % 255]


def _poly_eval(poly: list[int], x: int) -> int:
    y = poly[0]
    for c in poly[1:]:
        y = _mul(y, x) ^ c
    return y


def _poly_add(p: list[int], q: list[int]) -> list[int]:
    n = max(len(p), len(q))
    r = [0] * n
    for i, c in enumerate(p):
        r[i + n - len(p)] = c
    for i, c in enumerate(q):
        r[i + n - len(q)] ^= c
    return r


def _poly_mul(p: list[int], q: list[int]) -> list[int]:
    r = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            r[i + j] ^= _mul(a, b)
    return r


def rs_encode(data: list[int], nsym: int) -> list[int]:
    """data + nsym байтов коррекции (для тестов и проверки)."""
    gen = [1]
    for i in range(nsym):
        gen = _poly_mul(gen, [1, _pow(2, i)])
    rem = list(data) + [0] * nsym
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j in range(1, len(gen)):
                rem[i + j] ^= _mul(gen[j], coef)
    return list(data) + rem[len(data):]


def rs_correct(block: list[int], nsym: int) -> list[int] | None:
    """Исправляет до nsym//2 ошибочных байтов. None — не исправить."""
    # синдромы с нулём впереди — так индексы совпадают с формулами (как у Wikiversity,
    # «Reed–Solomon codes for coders»)
    synd = [0] + [_poly_eval(block, _pow(2, i)) for i in range(nsym)]
    if not any(synd):
        return list(block)
    # Берлекэмп — Мэсси: многочлен локаторов ошибок (старшие степени — в начале)
    loc, old = [1], [1]
    for i in range(nsym):
        k = i + 1
        old = old + [0]
        delta = synd[k]
        for j in range(1, len(loc)):
            delta ^= _mul(loc[-(j + 1)], synd[k - j])
        if delta:
            if len(old) > len(loc):
                new = [_mul(c, delta) for c in old]
                old = [_div(c, delta) for c in loc]
                loc = new
            loc = _poly_add(loc, [_mul(c, delta) for c in old])
    while loc and loc[0] == 0:
        loc.pop(0)
    errs = len(loc) - 1
    if errs * 2 > nsym:
        return None
    n = len(block)
    rloc = loc[::-1]
    pos = [n - 1 - i for i in range(n) if _poly_eval(rloc, _pow(2, i)) == 0]
    if len(pos) != errs:
        return None
    # Форни
    coef = [n - 1 - p for p in pos]
    eloc = [1]
    for c in coef:
        eloc = _poly_mul(eloc, _poly_add([1], [_pow(2, c), 0]))
    prod = _poly_mul(synd[::-1], eloc)
    evaluator = prod[len(prod) - len(eloc):]
    xs = [_pow(2, c) for c in coef]
    fixed = list(block)
    for i, xi in enumerate(xs):
        xi_inv = _div(1, xi)
        denom = 1
        for j, xj in enumerate(xs):
            if j != i:
                denom = _mul(denom, 1 ^ _mul(xi_inv, xj))
        if denom == 0:
            return None
        y = _mul(xi, _poly_eval(evaluator, xi_inv))
        fixed[pos[i]] ^= _div(y, denom)
    if any(_poly_eval(fixed, _pow(2, i)) for i in range(nsym)):
        return None
    return fixed


# --- матрица QR → текст ------------------------------------------------------------------

# Байтов коррекции на блок и число блоков: [уровень][версия], уровни L, M, Q, H.
_ECC_PER_BLOCK = (
    (-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28,
     28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26,
     26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),
    (-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30,
     28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28,
     30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
)
_BLOCKS = (
    (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8,
     8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),
    (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16,
     17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),
    (-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20,
     23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68),
    (-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25,
     25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81),
)
_FORMAT_BITS = (1, 0, 3, 2)            # L, M, Q, H — как в поле формата
MAX_VERSION = 40

_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _format_code(level: int, mask: int) -> int:
    data = _FORMAT_BITS[level] << 3 | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return (data << 10 | rem) ^ 0x5412


def _alignment(version: int) -> list[int]:
    if version == 1:
        return []
    num = version // 7 + 2
    size = version * 4 + 17
    step = (version * 8 + num * 3 + 5) // (num * 4 - 4) * 2
    return sorted([size - 7 - i * step for i in range(num - 1)] + [6])


def _function_map(version: int) -> list[list[bool]]:
    size = version * 4 + 17
    f = [[False] * size for _ in range(size)]

    def mark(x0, y0, w, h):
        for y in range(max(y0, 0), min(y0 + h, size)):
            for x in range(max(x0, 0), min(x0 + w, size)):
                f[y][x] = True
    for i in range(size):
        f[6][i] = f[i][6] = True                        # линии синхронизации
    mark(0, 0, 9, 9)                                    # искатели с разделителями и форматом
    mark(size - 8, 0, 8, 9)
    mark(0, size - 8, 9, 8)
    pos = _alignment(version)
    last = len(pos) - 1
    for i, ay in enumerate(pos):
        for j, ax in enumerate(pos):
            if (i, j) not in ((0, 0), (0, last), (last, 0)):
                mark(ax - 2, ay - 2, 5, 5)
    if version >= 7:
        mark(size - 11, 0, 3, 6)
        mark(0, size - 11, 6, 3)
    return f


def _raw_modules(version: int) -> int:
    r = (16 * version + 128) * version + 64
    if version >= 2:
        num = version // 7 + 2
        r -= (25 * num - 10) * num - 55
        if version >= 7:
            r -= 36
    return r


def _read_format(m: list[list[bool]]) -> tuple[int, int] | None:
    size = len(m)
    one = [m[i][8] for i in range(6)] + [m[7][8], m[8][8], m[8][7]] + \
          [m[8][14 - i] for i in range(9, 15)]
    two = [m[8][size - 1 - i] for i in range(8)] + [m[size - 15 + i][8] for i in range(8, 15)]
    best, found = 99, None
    for level in range(4):
        for mask in range(8):
            code = _format_code(level, mask)
            bits = [(code >> i) & 1 == 1 for i in range(15)]
            dist = min(sum(a != b for a, b in zip(bits, one)), sum(a != b for a, b in zip(bits, two)))
            if dist < best:
                best, found = dist, (level, mask)
    return found if best <= 3 else None


def _codewords(m: list[list[bool]], version: int, mask: int) -> list[int]:
    size = len(m)
    func = _function_map(version)
    masked = _MASKS[mask]
    bits = []
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not func[y][x]:
                    bits.append(m[y][x] ^ masked(x, y))
        right -= 2
    total = _raw_modules(version) // 8
    return [int("".join("1" if b else "0" for b in bits[i * 8:i * 8 + 8]), 2) for i in range(total)]


def _data(words: list[int], version: int, level: int) -> list[int] | None:
    nblocks, ecc = _BLOCKS[level][version], _ECC_PER_BLOCK[level][version]
    raw = _raw_modules(version) // 8
    nshort = nblocks - raw % nblocks
    short = raw // nblocks
    blocks = [[0] * (short + 1) for _ in range(nblocks)]
    k = 0
    for i in range(short + 1):
        for j in range(nblocks):
            if i == short - ecc and j < nshort:
                continue                              # в коротких блоках этого байта нет
            blocks[j][i] = words[k]
            k += 1
    out = []
    for j, blk in enumerate(blocks):
        if j < nshort:
            blk = blk[:short - ecc] + blk[short - ecc + 1:]
        fixed = rs_correct(blk, ecc)
        if fixed is None:
            return None
        out.extend(fixed[:len(fixed) - ecc])
    return out


def _text(data: list[int], version: int) -> str | None:
    bits = "".join(f"{b:08b}" for b in data)
    i, out = 0, bytearray()
    alnum = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
    band = 0 if version <= 9 else (1 if version <= 26 else 2)     # длина счётчика символов

    def take(n):
        nonlocal i
        if i + n > len(bits):
            raise ValueError
        v = int(bits[i:i + n], 2)
        i += n
        return v
    try:
        while i + 4 <= len(bits):
            mode = take(4)
            if mode == 0:
                break
            if mode == 4:                               # байты
                for _ in range(take((8, 16, 16)[band])):
                    out.append(take(8))
            elif mode == 2:                             # буквы-цифры
                n = take((9, 11, 13)[band])
                for _ in range(n // 2):
                    v = take(11)
                    out += (alnum[v // 45] + alnum[v % 45]).encode()
                if n % 2:
                    out += alnum[take(6)].encode()
            elif mode == 1:                             # цифры
                n = take((10, 12, 14)[band])
                while n >= 3:
                    out += f"{take(10):03d}".encode()
                    n -= 3
                if n:
                    out += f"{take(4 if n == 1 else 7):0{n}d}".encode()
            elif mode == 7:                             # ECI: назначение 8, 16 или 24 бита
                first = take(8)
                if first >> 6 == 0b10:
                    take(8)
                elif first >> 5 == 0b110:
                    take(16)
            elif mode == 8:                             # кандзи — в токенах не бывает
                n = take((8, 10, 12)[band])
                for _ in range(n):
                    take(13)
                return None
            else:
                return None
    except (ValueError, IndexError):
        return None
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1")


def decode_matrix(m: list[list[bool]]) -> str | None:
    """Матрица модулей (True — тёмный) → текст QR или None."""
    size = len(m)
    version = (size - 17) // 4
    if size < 21 or (size - 17) % 4 or version > MAX_VERSION:
        return None
    fmt = _read_format(m)
    if not fmt:
        return None
    level, mask = fmt
    data = _data(_codewords(m, version, mask), version, level)
    return _text(data, version) if data is not None else None


# --- снимок → матрица --------------------------------------------------------------------

_FINDER = [[r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4) for c in range(7)]
           for r in range(7)]


def _grid(w: int, h: int, dark: list[bool]) -> str | None:
    xs = [i % w for i, d in enumerate(dark) if d]
    if not xs:
        return None
    ys = [i // w for i, d in enumerate(dark) if d]
    x0, x1, y0, y1 = min(xs), max(xs) + 1, min(ys), max(ys) + 1
    cw_all, ch_all = x1 - x0, y1 - y0
    for n in range(21, 17 + 4 * MAX_VERSION + 1, 4):
        cw, ch = cw_all / n, ch_all / n
        if min(cw, ch) < 2:
            break
        k = max(1, int(min(cw, ch) / 4))

        def cell(r, c):
            cy, cx = y0 + int((r + .5) * ch), x0 + int((c + .5) * cw)
            cnt = tot = 0
            for yy in range(max(cy - k, 0), min(cy + k + 1, h)):
                base = yy * w
                for xx in range(max(cx - k, 0), min(cx + k + 1, w)):
                    tot += 1
                    cnt += dark[base + xx]
            return cnt * 2 > tot
        # сначала — только поле формата: неверный размер сетки отсеивается дёшево
        probe = [[False] * n for _ in range(n)]
        for r, c in [(i, 8) for i in range(9)] + [(8, i) for i in range(9)] + \
                    [(8, n - 1 - i) for i in range(8)] + [(n - 1 - i, 8) for i in range(7)]:
            probe[r][c] = cell(r, c)
        if not _read_format(probe):
            continue
        m = [[cell(r, c) for c in range(n)] for r in range(n)]
        # угловые квадраты рисуют скруглёнными — ставим стандартные
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
            for r in range(max(r0 - 1, 0), min(r0 + 8, n)):
                for c in range(max(c0 - 1, 0), min(c0 + 8, n)):
                    m[r][c] = False
            for r in range(7):
                for c in range(7):
                    m[r0 + r][c0 + c] = _FINDER[r][c]
        text = decode_matrix(m)
        if text:
            return text
    return None


def decode(png: bytes) -> str | None:
    """Текст QR-кода со снимка PNG или None, если прочитать не удалось (любой сбой
    разбора — тоже None: вызывающий скажет «QR не прочитан», а не покажет трассу)."""
    try:
        return _decode(png)
    except Exception:  # noqa: BLE001 — разбор чужой картинки
        return None


def _decode(png: bytes) -> str | None:
    img = png_gray(png)
    if not img:
        return None
    w, h, gray = img
    lo, hi = min(gray), max(gray)
    if hi - lo < 40:
        return None
    thr = (lo + hi) / 2
    dark = [v < thr for v in gray]
    # тёмная тема: код светлый на тёмном — модули ищем среди светлых пикселей
    for picture in (dark, [not d for d in dark]):
        text = _grid(w, h, picture)
        if text:
            return text
    return None
