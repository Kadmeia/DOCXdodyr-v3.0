# -*- coding: utf-8 -*-
"""Синтетические страницы для тестов геометрического анализа сканов.

Растр рисуется средствами PIL: линии таблиц и «текст» из чернильных блоков по
одному на символ (шрифты не нужны, результат одинаков на всех ОС).  Регионы
создаются вручную с боксами, согласованными с растром.  Данные вымышленные.
"""

from __future__ import annotations

import math

from PIL import Image, ImageDraw

from ocr_backend import OCRTextRegion, upright_box

PAGE = (1190, 1684)

# Таблица 5 строк × 4 столбца: 14 ячеек-якорей, (row, col, row_span, col_span).
GRID_ANCHORS = [
    (0, 0, 1, 4),
    (1, 0, 2, 1), (1, 1, 1, 2), (1, 3, 1, 1),
    (2, 1, 1, 1), (2, 2, 1, 1), (2, 3, 1, 1),
    (3, 0, 1, 1), (3, 1, 1, 1), (3, 2, 1, 1), (3, 3, 2, 1),
    (4, 0, 1, 1), (4, 1, 1, 1), (4, 2, 1, 1),
]
GRID_XS = [100, 300, 520, 760, 1000]
GRID_YS = [200, 260, 330, 400, 470, 540]


def new_page(size=PAGE, bg: int = 255) -> Image.Image:
    return Image.new("L", size, bg)


def _owner_map(cells, rows: int, cols: int):
    owner = [[None] * cols for _ in range(rows)]
    for index, (r, c, rs, cs) in enumerate(cells):
        for i in range(r, r + rs):
            for j in range(c, c + cs):
                owner[i][j] = index
    return owner


def draw_grid(cells, xs, ys, size=PAGE, image=None, width: int = 2, ink: int = 0, bg: int = 255):
    """Рисует таблицу с объединениями.

    ``cells`` — якоря ``(row, col, row_span, col_span)``; ``xs``/``ys`` — уровни
    линий (столбцов на один больше, чем столбцов).  Внутренняя линия не рисуется
    там, где по обе стороны одна ячейка.  Возвращает изображение.
    """
    img = image if image is not None else new_page(size, bg)
    draw = ImageDraw.Draw(img)
    rows, cols = len(ys) - 1, len(xs) - 1
    owner = _owner_map(cells, rows, cols)
    half = width // 2

    def vline(x, y0, y1):
        draw.rectangle([x - half, y0 - half, x - half + width - 1, y1 + half], fill=ink)

    def hline(y, x0, x1):
        draw.rectangle([x0 - half, y - half, x1 + half, y - half + width - 1], fill=ink)

    for j in range(cols + 1):
        for i in range(rows):
            if j in (0, cols) or owner[i][j - 1] != owner[i][j]:
                vline(xs[j], ys[i], ys[i + 1])
    for i in range(rows + 1):
        for j in range(cols):
            if i in (0, rows) or owner[i - 1][j] != owner[i][j]:
                hline(ys[i], xs[j], xs[j + 1])
    return img


def erase(img, box, bg: int = 255):
    """Стирает прямоугольник (рваная линия)."""
    ImageDraw.Draw(img).rectangle(list(box), fill=bg)
    return img


def draw_text(img, box_px, text: str, bold: bool = False, ink: int = 0):
    """Чернильные блоки по одному на символ внутри бокса строки (пробелы пустые).

    Ширина блока 60% шага символа (жирный — 90%), высота 70% бокса: длинных
    горизонтальных прогонов нет, поэтому линиями таблиц такой текст не считается.
    """
    x0, y0, x1, y1 = box_px
    n = max(len(text), 1)
    step = (x1 - x0) / n
    h = y1 - y0
    top, bottom = y0 + 0.15 * h, y1 - 0.15 * h
    frac = 0.9 if bold else 0.6
    draw = ImageDraw.Draw(img)
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        left = x0 + i * step + step * (1 - frac) / 2
        draw.rectangle([round(left), round(top), round(left + step * frac) - 1, round(bottom)], fill=ink)
    return img


def draw_words(img, box_px, words_x, text: str, bold: bool = False):
    """Рисует каждое слово в своих границах по x (для строк с широкими зазорами)."""
    y0, y1 = box_px[1], box_px[3]
    for token, (a, b) in zip(text.split(), words_x):
        draw_text(img, (a, y0, b, y1), token, bold=bold)
    return img


def _rot_forward(x, y, size, deg):
    """Точка после PIL ``rotate(deg)`` (против часовой стрелки, y вниз)."""
    cx, cy = size[0] / 2, size[1] / 2
    t = math.radians(deg)
    dx, dy = x - cx, y - cy
    return cx + dx * math.cos(t) + dy * math.sin(t), cy - dx * math.sin(t) + dy * math.cos(t)


def skew_image(img, deg: float):
    return img.rotate(deg, resample=Image.BILINEAR, fillcolor=255)


def _skew_box(box, size, deg):
    """Осевой бокс повёрнутого прямоугольника — так его отдают движки OCR."""
    if not deg:
        return box
    x0, y0, x1, y1 = box
    pts = [_rot_forward(x, y, size, deg) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _norm(box, size):
    w, h = size
    return (max(0.0, box[0] / w), max(0.0, box[1] / h), min(1.0, box[2] / w), min(1.0, box[3] / h))


def region(text: str, box_px, size=PAGE, words="proportional", skew: float = 0.0,
           rotation: int = 0, confidence: float = 0.9, page: int = 0,
           overlap: float = 0.0) -> OCRTextRegion:
    """Регион с нормализованным боксом.

    ``box_px`` — бокс строки в пикселях страницы, повёрнутой вертикально.
    ``words``: ``"proportional"`` — слова пропорционально числу символов;
    ``"line"`` — у всех слов бокс равен боксу строки (как у Indra); ``None`` —
    слов нет; список ``(x0, x1)`` — явные границы слов по x.  ``overlap`` —
    на сколько пикселей бокс слова заходит на соседей (боксы Vision).
    ``skew`` — угол PIL-поворота страницы (боксы становятся осевыми боксами
    повёрнутых строк); ``rotation`` — поворот страницы (боксы переводятся в
    координаты сохранённого изображения).
    """
    x0, y0, x1, y1 = box_px
    tokens = text.split()
    spans = []
    if isinstance(words, (list, tuple)):
        spans = [(float(a), float(b)) for a, b in words]
    elif words == "proportional" and tokens:
        total = max(len(text), 1)
        pos = 0
        for token in tokens:
            s = text.index(token, pos)
            e = s + len(token)
            pos = e
            spans.append((x0 + (x1 - x0) * s / total - overlap, x0 + (x1 - x0) * e / total + overlap))
    elif words == "line":
        spans = [(x0, x1)] * len(tokens)

    def stored(box):
        box = _skew_box(box, size, skew)
        nb = _norm(box, size)
        if rotation:
            nb = upright_box(nb, (360 - rotation) % 360)
        return nb

    word_items = ()
    if spans:
        word_items = tuple((tok, stored((a, y0, b, y1))) for tok, (a, b) in zip(tokens, spans))
    return OCRTextRegion(text=text, page=page, bbox=stored((x0, y0, x1, y1)), confidence=confidence,
                         words=word_items, rotation=rotation)


def stored_gray(upright_gray, rotation: int):
    """Растр в ориентации сохранённого изображения (как приходит из OCR)."""
    import numpy as np

    return np.ascontiguousarray(np.rot90(upright_gray, rotation // 90))
