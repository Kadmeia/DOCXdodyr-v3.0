# -*- coding: utf-8 -*-
"""Геометрический анализ страницы скана: таблицы с линиями, абзацы, заголовки, списки.

Применяется к движкам без собственной разметки (Apple Vision и др.) и даёт
общие растровые строительные блоки для разбора Indra:

* ``prepare_page`` — поворот в upright, сжатие, оценка и устранение перекоса;
* ``find_rules`` — линии таблиц на растре;
* ``find_table_grids`` / ``grid_from_rules`` — сетка ячеек с объединениями;
* ``split_by_ink`` — деление строки OCR по чернилам растра;
* ``fill_grid`` — раскладка регионов по ячейкам сетки;
* ``analyze_page_layout_impl`` — полный анализ страницы.

``numpy`` импортируется лениво только внутри растровых функций: модуль
импортируется и работает (без таблиц и жирности) там, где его нет.
Тексты регионов в журнал не пишутся.  Глобального состояния нет.
"""

from __future__ import annotations

import bisect
import difflib
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any, NamedTuple, Sequence

from ocr_backend import OCRTextRegion, upright_box
from scan_structure import (
    LayoutBlock, LayoutCell, PageLayout, dedupe_regions, normalize_regions,
)

# ---------------------------------------------------------------------------
# Пороги (в пикселях страницы «upright», если не сказано иное; em = text_h)
# ---------------------------------------------------------------------------

VIRTUAL_PAGE = (1190, 1684)       # размер страницы без растра (A4, рендер 2×)
TEXT_H_MIN, TEXT_H_MAX = 8.0, 80.0  # зажим медианной высоты строки
POOL_LIMIT = 2000                 # больше — сжимать min-пулингом (§5.0.4)
SKEW_MAX_DEG = 3.0                # диапазон оценки перекоса
SKEW_STEP_DEG = 0.1               # шаг оценки
SKEW_APPLY_DEG = 0.2              # меньше — растр не поворачиваем
SKEW_EDGE_DEG = 2.95              # упёрлись в край диапазона: таблицы не строим
SKEW_POOL = 1000                  # оценка перекоса на растре не крупнее
SKEW_INK_LEVEL = 128              # «чернила» при оценке перекоса и делении по чернилам
OTSU_MIN, OTSU_MAX = 90, 170      # допустимые значения порога чернил для линий
RUN_MIN_EM = 1.2                  # минимальный прогон до склейки (буква не шире em)
RUN_BRIDGE_EM, RUN_BRIDGE_MIN = 0.4, 3  # склейка прогонов одной строки
LINE_MIN_EM = 2.5                 # минимальная длина склеенного прогона
LINE_MAX_THICK_EM, LINE_MAX_THICK_MIN = 0.5, 6  # толще — залитый блок
TABLE_TOL_EM, TABLE_TOL_MIN = 0.5, 4  # допуск пересечения/слияния уровней
TABLE_MIN_AREA_EM2 = 16           # минимальная площадь таблицы, em²
WALL_COVER = 0.5                  # доля общей стороны, покрытая линией = стена
MAX_CELL_SHARE = 0.5              # ячейка больше доли bbox — не таблица
SHARE_EPS = 0.01                  # запас на округление уровней (две ячейки пополам — таблица)
INK_STRIP_FRAC = 0.15             # срез полосы строки сверху/снизу при делении
INK_GAP_MIN = 2                   # минимальная ширина просвета, px
SEGMENT_GAP_EM = 3.5              # зазор между словами одного региона = новый сегмент
SEGMENT_REGION_GAP_EM = 2.0       # зазор между разными регионами одной строки (колонки Vision)
GAP_PARAGRAPH_EM = 0.5            # вертикальный зазор между абзацами
RED_LINE_EM = 1.0                 # красная строка
SHORT_LINE_EM = 8.0               # строка короче body_right на столько — «короткая»
CENTER_TOL_W = 0.04               # допуск центровки, доля ширины страницы
CENTER_INDENT_W = 0.08            # минимальные отступы центрованной строки
HEADING_SIZE_RATIO = 1.2          # высота строки / высота основного текста
HEADING_FULL_EM = 4.0             # строка длиннее body_right - 4·em: заголовком по размеру не считается
HEADING_BOLD_RATIO = 1.25         # плотность чернил / медиана основного текста
HEADING_MAX_LINES, HEADING_MAX_CHARS = 2, 120
LINE_TOL_FRAC_H = 0.45            # допуск группировки строк по y-центру: доля высоты строки
                                  # (шаг строк Vision ≈ 22 px при высоте бокса 27–32 px: допуск
                                  # «0.015·H» из layout_page_text склеивал бы соседние строки)
SIDEWAYS_MIN_CHARS = 5            # строки не короче этого считаются при проверке поворота
LIST_MAX_LINES = 4                # пункт нумерованного списка не длиннее
LIST_SYMBOLS = "•·●▪◦‣-–—*"
ARTIFACT_BARS = "|¦│┃"
ARTIFACT_LETTERS = ("l", "I", "!")

_MARKER_RE = re.compile(r"^\s*([•·●▪◦‣\-–—*]|\(?\d{1,3}[.)]|\(?[а-яёa-z]\))(\s+|$)")
_NUMBERED_HEADING_RE = re.compile(r"^\d+(\.\d+)*\.?\s+\S")
_RU_LETTERS = "абвгдежзиклмнопрстуфхцчшщэюя"


# ---------------------------------------------------------------------------
# Подготовка страницы (§5.0.4–5)
# ---------------------------------------------------------------------------

@dataclass
class PreparedPage:
    """Растр страницы, приведённый к виду для анализа.

    ``gray`` — upright-растр после выпрямления (возможно сжатый в ``scale``
    раз min-пулингом) или ``None``.  ``width``/``height`` — размеры upright-
    растра в исходных пикселях.  ``angle`` — оценённый угол перекоса в
    радианах (0, если выпрямление не делалось).  Все «аналитические»
    координаты — в исходных пикселях выпрямленной страницы.
    """

    gray: Any
    scale: int
    width: int
    height: int
    rotation: int = 0
    angle: float = 0.0
    skew_edge: bool = False

    @property
    def has_raster(self) -> bool:
        return self.gray is not None

    def to_analysis(self, x: float, y: float) -> tuple[float, float]:
        """Точка исходного upright-растра -> выпрямленные координаты."""
        if not self.angle:
            return x, y
        cx, cy = self.width / 2.0, self.height / 2.0
        dx, dy = x - cx, y - cy
        c, s = math.cos(self.angle), math.sin(self.angle)
        return cx + dx * c - dy * s, cy + dx * s + dy * c

    def from_analysis(self, x: float, y: float) -> tuple[float, float]:
        """Обратный перевод: выпрямленные координаты -> исходный upright-растр."""
        if not self.angle:
            return x, y
        cx, cy = self.width / 2.0, self.height / 2.0
        dx, dy = x - cx, y - cy
        c, s = math.cos(self.angle), math.sin(self.angle)
        return cx + dx * c + dy * s, cy - dx * s + dy * c

    def box_to_analysis(self, box: Sequence[float]) -> tuple[float, float, float, float]:
        """Бокс (пиксели upright) -> бокс в выпрямленных координатах.

        Центр переводится поворотом, высота исправляется:
        ``h' = max(h - w*tan|a|, 0.3*h)`` (осевой бокс наклонной строки завышен).
        """
        x0, y0, x1, y1 = box
        if not self.angle:
            return (x0, y0, x1, y1)
        w, h = x1 - x0, y1 - y0
        cx, cy = self.to_analysis((x0 + x1) / 2.0, (y0 + y1) / 2.0)
        h2 = max(h - w * math.tan(abs(self.angle)), 0.3 * h)
        return (cx - w / 2.0, cy - h2 / 2.0, cx + w / 2.0, cy + h2 / 2.0)

    def box_from_analysis(self, box: Sequence[float]) -> tuple[float, float, float, float]:
        """Бокс из выпрямленных координат -> приближённый бокс upright-растра
        (центр переводится обратно, размеры сохраняются)."""
        x0, y0, x1, y1 = box
        if not self.angle:
            return (x0, y0, x1, y1)
        cx, cy = self.from_analysis((x0 + x1) / 2.0, (y0 + y1) / 2.0)
        w, h = x1 - x0, y1 - y0
        return (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def _as_uint8(gray):
    import numpy as np

    g = np.asarray(gray)
    if g.ndim == 3:
        g = g[..., 0]
    if g.dtype != np.uint8:
        g = np.clip(g, 0, 255).astype(np.uint8)
    return g


def _min_pool(g, k: int):
    """Сжатие целочисленным коэффициентом с сохранением тёмных линий."""
    if k <= 1:
        return g
    h, w = g.shape
    return g[: h // k * k, : w // k * k].reshape(h // k, k, w // k, k).min(axis=(1, 3))


def estimate_skew(gray, max_deg: float = SKEW_MAX_DEG, step: float = SKEW_STEP_DEG) -> float:
    """Угол перекоса страницы в градусах (в том же знаке, что у ``PIL.rotate``).

    Тёмные пиксели сжатого растра; для каждого угла строки ``y + x·tan(a)``
    гистограммируются, берётся угол с максимумом суммы квадратов.  Пустая
    страница или нет явного максимума -> 0.
    """
    import numpy as np

    g = _as_uint8(gray)
    k = max(1, math.ceil(max(g.shape) / SKEW_POOL))
    g = _min_pool(g, k)
    ys, xs = np.nonzero(g < SKEW_INK_LEVEL)
    if ys.size < 50:
        return 0.0
    ys = ys.astype(np.float32)
    xs = xs.astype(np.float32)
    best, best_a, zero_score = -1.0, 0.0, -1.0
    n = int(round(max_deg / step))
    for i in range(-n, n + 1):
        a = i * step
        rows = np.rint(ys + xs * np.float32(math.tan(math.radians(a)))).astype(np.int64)
        rows -= rows.min()
        counts = np.bincount(rows).astype(np.float64)
        score = float((counts * counts).sum())
        if i == 0:
            zero_score = score
        if score > best:
            best, best_a = score, a
    if best <= zero_score * 1.01:
        return 0.0
    return float(best_a)


def prepare_page(gray, rotation: int = 0, *, deskew: bool = True) -> PreparedPage:
    """Растр страницы -> ``PreparedPage``.

    ``gray`` — двумерный ``uint8`` в ориентации сохранённого изображения;
    ``rotation`` — градусы против часовой стрелки, на которые повёрнуто
    содержимое (0/90/180/270).  Растр поворачивается в upright
    (``np.rot90(gray, -(rotation // 90))``), сжимается min-пулингом, если
    большая сторона больше 2000 px, оценивается и устраняется перекос.
    Если оценка упёрлась в край диапазона, растр остаётся как есть и
    ``skew_edge`` истинно (таблицы строить нельзя).
    """
    import numpy as np
    from PIL import Image

    g = _as_uint8(gray)
    turns = (rotation // 90) % 4
    if turns:
        g = np.rot90(g, -turns)
    g = np.ascontiguousarray(g)
    height, width = g.shape
    k = math.ceil(max(height, width) / POOL_LIMIT) if max(height, width) > POOL_LIMIT else 1
    pooled = _min_pool(g, k)
    prep = PreparedPage(gray=pooled, scale=k, width=width, height=height, rotation=rotation)
    if not deskew:
        return prep
    deg = estimate_skew(pooled)
    if abs(deg) >= SKEW_EDGE_DEG:
        prep.skew_edge = True
        return prep
    if abs(deg) >= SKEW_APPLY_DEG:
        img = Image.fromarray(pooled).rotate(-deg, resample=Image.BILINEAR, fillcolor=255)
        prep.gray = np.asarray(img)
        prep.angle = math.radians(deg)
    return prep


# ---------------------------------------------------------------------------
# Линии (§5.1)
# ---------------------------------------------------------------------------

class Rules(NamedTuple):
    """Линии страницы: ``h`` — ``(y, x0, x1)``, ``v`` — ``(x, y0, y1)``, пиксели."""

    h: list
    v: list


def _otsu(g) -> int:
    import numpy as np

    hist = np.bincount(g.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    levels = np.arange(256, dtype=np.float64)
    w0 = np.cumsum(hist)
    s0 = np.cumsum(hist * levels)
    wf = total - w0
    with np.errstate(divide="ignore", invalid="ignore"):
        mb = s0 / w0
        mf = (s0[-1] - s0) / wf
        var = w0 * wf * (mb - mf) ** 2
    var[(w0 == 0) | (wf == 0)] = -1.0
    return int(np.argmax(var))


def _ink_runs(mask, min_run: int, bridge: int, min_len: int):
    """Прогоны подряд идущих тёмных пикселей по строкам (двухступенчатый
    фильтр §5.1.3): ≥ ``min_run``, склейка с зазором ≤ ``bridge``, ≥ ``min_len``."""
    import numpy as np

    h, w = mask.shape
    pad = np.zeros((h, w + 2), np.int8)
    pad[:, 1:-1] = mask
    d = np.diff(pad, axis=1)
    ys, xs = np.nonzero(d == 1)
    ye, xe = np.nonzero(d == -1)
    keep = (xe - xs) >= min_run
    ys, xs, xe = ys[keep], xs[keep], xe[keep]
    if len(xs) == 0:
        return ys, xs, xe
    start = np.ones(len(xs), bool)
    start[1:] = ~((ys[1:] == ys[:-1]) & (xs[1:] - xe[:-1] <= bridge))
    first = np.flatnonzero(start)
    last = np.r_[first[1:] - 1, len(xs) - 1]
    ys, xs, xe = ys[first], xs[first], xe[last]
    keep = (xe - xs) >= min_len
    return ys[keep], xs[keep], xe[keep]


def _merge_runs(ys, xs, xe, max_thick: float):
    """Прогоны соседних строк с перекрытием по x ≥50% -> линии."""
    import numpy as np

    if len(ys) == 0:
        return []
    order = np.lexsort((xs, ys))
    ys, xs, xe = ys[order].tolist(), xs[order].tolist(), xe[order].tolist()
    parent = list(range(len(ys)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    by_row: dict[int, list[int]] = {}
    for i, y in enumerate(ys):
        by_row.setdefault(y, []).append(i)
    for y, ids in by_row.items():
        for j in by_row.get(y + 1, ()):
            for i in ids:
                overlap = min(xe[i], xe[j]) - max(xs[i], xs[j])
                if overlap > 0.5 * min(xe[i] - xs[i], xe[j] - xs[j]):
                    parent[find(j)] = find(i)
    groups: dict[int, list[int]] = {}
    for i in range(len(ys)):
        groups.setdefault(find(i), []).append(i)
    out = []
    for g in groups.values():
        y0, y1 = min(ys[i] for i in g), max(ys[i] for i in g) + 1
        if y1 - y0 > max_thick:
            continue
        out.append(((y0 + y1) / 2.0, min(xs[i] for i in g), max(xe[i] for i in g)))
    return sorted(out)


def find_rules(gray, text_h: float, scale: int = 1) -> Rules:
    """Линии таблиц на растре.

    ``gray`` — растр (возможно сжатый min-пулингом в ``scale`` раз),
    ``text_h`` — высота строки основного текста в исходных пикселях.
    Возвращает ``Rules`` в исходных пикселях (умноженных на ``scale``).
    Порог чернил — Оцу, зажатый в [90, 170]; прогоны короче ``1.2·text_h``
    отсекаются до склейки, склеенные короче ``2.5·text_h`` — после.
    """
    import numpy as np

    g = _as_uint8(gray)
    th = max(float(text_h), 1.0) / scale
    thr = min(max(_otsu(g), OTSU_MIN), OTSU_MAX)
    ink = g < thr
    min_run = max(int(RUN_MIN_EM * th), 2)
    bridge = max(RUN_BRIDGE_MIN, int(round(RUN_BRIDGE_EM * th)))
    min_len = max(int(LINE_MIN_EM * th), 3)
    max_thick = max(LINE_MAX_THICK_MIN / scale, LINE_MAX_THICK_EM * th)
    ys, xs, xe = _ink_runs(ink, min_run, bridge, min_len)
    hl = _merge_runs(ys, xs, xe, max_thick)
    xs2, ys2, ye2 = _ink_runs(np.ascontiguousarray(ink.T), min_run, bridge, min_len)
    vl = _merge_runs(xs2, ys2, ye2, max_thick)
    s = float(scale)
    return Rules(
        h=[(y * s, a * s, b * s) for y, a, b in hl],
        v=[(x * s, a * s, b * s) for x, a, b in vl],
    )


# ---------------------------------------------------------------------------
# Сетка по линиям (§5.2)
# ---------------------------------------------------------------------------

def table_tol(text_h: float) -> float:
    """Допуск пересечения и слияния уровней линий."""
    return max(float(TABLE_TOL_MIN), TABLE_TOL_EM * text_h)


@dataclass(frozen=True)
class GridCell:
    row: int
    col: int
    row_span: int
    col_span: int
    box: tuple[float, float, float, float]  # x0, y0, x1, y1 в аналитических пикселях


@dataclass(frozen=True)
class Grid:
    """Сетка таблицы: уровни ``xs``/``ys`` и ячейки-якоря построчно."""

    xs: tuple[float, ...]
    ys: tuple[float, ...]
    cells: tuple[GridCell, ...]
    owner: tuple[tuple[int, ...], ...]  # [row][col] -> индекс в cells
    bbox: tuple[float, float, float, float]

    @property
    def rows(self) -> int:
        return len(self.ys) - 1

    @property
    def cols(self) -> int:
        return len(self.xs) - 1

    def index_at(self, x: float, y: float) -> int:
        """Индекс ячейки по точке (вне сетки — ближайшая)."""
        c = min(max(bisect.bisect_right(self.xs, x) - 1, 0), self.cols - 1)
        r = min(max(bisect.bisect_right(self.ys, y) - 1, 0), self.rows - 1)
        return self.owner[r][c]

    def row_at(self, y: float) -> int:
        return min(max(bisect.bisect_right(self.ys, y) - 1, 0), self.rows - 1)

    def walls_in(self, row: int) -> list[float]:
        """Уровни x внутренних вертикальных стен, существующих в строке ``row``."""
        return [self.xs[j] for j in range(1, self.cols) if self.owner[row][j - 1] != self.owner[row][j]]


def _cluster(values, tol: float) -> list[float]:
    groups: list[list[float]] = []
    for v in sorted(values):
        if groups and v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _cover_intervals(lines, level: float, tol: float) -> list[list[float]]:
    iv = sorted((a, b) for p, a, b in lines if abs(p - level) <= tol)
    merged: list[list[float]] = []
    for a, b in iv:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _covered(merged, start: float, end: float) -> float:
    if end <= start:
        return 0.0
    total = 0.0
    for a, b in merged:
        total += max(0.0, min(b, end) - max(a, start))
    return total / (end - start)


def _build_grid(hl, vl, text_h: float, *, reject_degenerate: bool = True) -> Grid | None:
    """Сетка из набора линий одной компоненты (None, если это не таблица)."""
    if not hl or not vl:
        return None
    tol = table_tol(text_h)
    ys0 = [l[0] for l in hl]
    xs0 = [l[0] for l in vl]
    if len(_cluster(ys0, tol)) < 2 or len(_cluster(xs0, tol)) < 2:
        return None
    bx0 = min(min(l[1] for l in hl), min(xs0))
    bx1 = max(max(l[2] for l in hl), max(xs0))
    by0 = min(min(ys0), min(l[1] for l in vl))
    by1 = max(max(ys0), max(l[2] for l in vl))
    if (bx1 - bx0) * (by1 - by0) < TABLE_MIN_AREA_EM2 * text_h * text_h:
        return None
    xs = _cluster(xs0 + [bx0, bx1], tol)
    ys = _cluster(ys0 + [by0, by1], tol)
    rows, cols = len(ys) - 1, len(xs) - 1
    if rows < 1 or cols < 1:
        return None
    vcov = {j: _cover_intervals(vl, xs[j], tol) for j in range(1, cols)}
    hcov = {i: _cover_intervals(hl, ys[i], tol) for i in range(1, rows)}
    parent = list(range(rows * cols))

    def find(q):
        while parent[q] != q:
            parent[q] = parent[parent[q]]
            q = parent[q]
        return q

    for i in range(rows):
        for j in range(cols):
            if j + 1 < cols and _covered(vcov[j + 1], ys[i], ys[i + 1]) < WALL_COVER:
                parent[find(i * cols + j + 1)] = find(i * cols + j)
            if i + 1 < rows and _covered(hcov[i + 1], xs[j], xs[j + 1]) < WALL_COVER:
                parent[find((i + 1) * cols + j)] = find(i * cols + j)
    groups: dict[int, list[tuple[int, int]]] = {}
    for i in range(rows):
        for j in range(cols):
            groups.setdefault(find(i * cols + j), []).append((i, j))
    blocks: list[tuple[int, int, int, int]] = []  # r0, c0, r1, c1 включительно
    total_area = (xs[-1] - xs[0]) * (ys[-1] - ys[0])
    for members in groups.values():
        if reject_degenerate:
            share = sum((xs[j + 1] - xs[j]) * (ys[i + 1] - ys[i]) for i, j in members)
            if share > (MAX_CELL_SHARE + SHARE_EPS) * total_area and len(groups) > 1:
                return None  # рамка листа, штамп: одна группа занимает полстраницы
        r0, r1 = min(m[0] for m in members), max(m[0] for m in members)
        c0, c1 = min(m[1] for m in members), max(m[1] for m in members)
        if (r1 - r0 + 1) * (c1 - c0 + 1) == len(members):
            blocks.append((r0, c0, r1, c1))
        else:  # рваная рамка: группа распадается на одиночные клетки
            blocks.extend((i, j, i, j) for i, j in members)
    blocks.sort()
    owner = [[0] * cols for _ in range(rows)]
    cells = []
    for index, (r0, c0, r1, c1) in enumerate(blocks):
        for i in range(r0, r1 + 1):
            for j in range(c0, c1 + 1):
                owner[i][j] = index
        cells.append(GridCell(r0, c0, r1 - r0 + 1, c1 - c0 + 1, (xs[c0], ys[r0], xs[c1 + 1], ys[r1 + 1])))
    grid = Grid(tuple(xs), tuple(ys), tuple(cells), tuple(tuple(r) for r in owner),
                (xs[0], ys[0], xs[-1], ys[-1]))
    if reject_degenerate:
        area = (xs[-1] - xs[0]) * (ys[-1] - ys[0])
        if len(cells) < 2:
            return None
        if any((c.box[2] - c.box[0]) * (c.box[3] - c.box[1]) > (MAX_CELL_SHARE + SHARE_EPS) * area for c in cells):
            return None
    return grid


def _components(hl, vl, tol: float):
    """Компоненты связности линий (горизонтальная и вертикальная пересекаются
    с допуском ``tol``): список ``(h_lines, v_lines)``."""
    n = len(hl)
    parent = list(range(n + len(vl)))

    def find(q):
        while parent[q] != q:
            parent[q] = parent[parent[q]]
            q = parent[q]
        return q

    for i, (y, x0, x1) in enumerate(hl):
        for j, (x, y0, y1) in enumerate(vl):
            if x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol:
                parent[find(n + j)] = find(i)
    comps: dict[int, tuple[list, list]] = {}
    for q in range(n + len(vl)):
        entry = comps.setdefault(find(q), ([], []))
        if q < n:
            entry[0].append(hl[q])
        else:
            entry[1].append(vl[q - n])
    return list(comps.values())


def find_table_grids(rules: Rules, text_h: float, page_size=None) -> list[Grid]:
    """Все таблицы с линиями на странице (отсортированы сверху вниз).

    Кандидат — компонента связности ≥2 уровней по y и ≥2 по x площадью
    ≥ ``16·text_h²``; отвергается, если якорей меньше 2 или одна ячейка
    занимает больше половины bbox (рамка листа, штамп).  ``page_size``
    зарезервирован (не используется).
    """
    tol = table_tol(text_h)
    grids = []
    for hl, vl in _components(rules.h, rules.v, tol):
        grid = _build_grid(hl, vl, text_h)
        if grid is not None:
            grids.append(grid)
    grids.sort(key=lambda g: (g.bbox[1], g.bbox[0]))
    return grids


def grid_from_rules(rules: Rules, bbox: Sequence[float], text_h: float, *,
                    reject_degenerate: bool = True) -> Grid | None:
    """Сетка по линиям внутри ``bbox`` (аналитические пиксели).

    Берутся линии, лежащие в bbox, расширенном на ``tol``; выбирается
    компонента с наибольшей площадью.  Для разбора Indra: bbox блока
    ``Table``, расширенный на ``0.5·text_h``.
    """
    tol = table_tol(text_h)
    x0, y0, x1, y1 = bbox
    hl = [(y, max(a, x0 - tol), min(b, x1 + tol)) for y, a, b in rules.h
          if y0 - tol <= y <= y1 + tol and min(b, x1 + tol) > max(a, x0 - tol)]
    vl = [(x, max(a, y0 - tol), min(b, y1 + tol)) for x, a, b in rules.v
          if x0 - tol <= x <= x1 + tol and min(b, y1 + tol) > max(a, y0 - tol)]
    best, best_area = None, -1.0
    for h2, v2 in _components(hl, vl, tol):
        grid = _build_grid(h2, v2, text_h, reject_degenerate=reject_degenerate)
        if grid is None:
            continue
        area = (grid.bbox[2] - grid.bbox[0]) * (grid.bbox[3] - grid.bbox[1])
        if area > best_area:
            best, best_area = grid, area
    return best


# ---------------------------------------------------------------------------
# Деление строки по чернилам (§5.3.1)
# ---------------------------------------------------------------------------

def split_by_ink(gray, box: Sequence[float], walls: Sequence[float], n_tokens: int,
                 tol: float, scale: int = 1):
    """Делит строку OCR из ``n_tokens`` токенов по вертикальным стенам.

    ``box`` — ``(x0, y0, x1, y1)`` строки в аналитических пикселях,
    ``walls`` — уровни стен внутри бокса.  Возвращает ``(edges, counts)``:
    границы сегментов (``[x0, *walls, x1]``) и число токенов в каждом, либо
    ``None``, если деление не удалось (мало токенов, нет чернил в сегменте,
    не хватает просветов или все просветы одной ширины).
    """
    import numpy as np

    x0, y0, x1, y1 = box
    walls = sorted(walls)
    segs = len(walls) + 1
    need = n_tokens - segs
    if need < 0:
        return None
    edges = [x0] + list(walls) + [x1]
    hgt = y1 - y0
    ya = int(math.floor((y0 + INK_STRIP_FRAC * hgt) / scale))
    yb = int(math.ceil((y1 - INK_STRIP_FRAC * hgt) / scale)) + 1
    g = _as_uint8(gray)
    ya, yb = max(ya, 0), min(yb, g.shape[0])
    if yb <= ya:
        return None
    gaps = []  # (ширина в px, сегмент)
    for k in range(segs):
        a = edges[k] + (tol if k > 0 else 0.0)
        b = edges[k + 1] - (tol if k < segs - 1 else 0.0)
        ia, ib = max(int(round(a / scale)), 0), min(int(round(b / scale)), g.shape[1])
        if ib <= ia:
            return None
        cols = (g[ya:yb, ia:ib] < SKEW_INK_LEVEL).any(axis=0)
        idx = np.flatnonzero(cols)
        if idx.size == 0:
            return None
        widths = (np.diff(idx) - 1) * scale
        for wdt in widths[widths >= INK_GAP_MIN]:
            gaps.append((int(wdt), k))
    if need > len(gaps):
        return None
    counts = [1] * segs
    if need:
        order = sorted(range(len(gaps)), key=lambda i: -gaps[i][0])
        if len({g_[0] for g_ in gaps}) == 1 and need < len(gaps):
            return None  # все просветы одной ширины: пробелы неразличимы
        for i in order[:need]:
            counts[gaps[i][1]] += 1
    return edges, counts


# ---------------------------------------------------------------------------
# Регионы в аналитических координатах
# ---------------------------------------------------------------------------

class _Reg:
    """Нормализованный регион и его боксы в аналитических пикселях."""

    __slots__ = ("index", "region", "toks", "box", "words_stored", "words_box", "ubox")

    def __init__(self, index, region, toks, ubox, box, words_stored, words_box):
        self.index = index
        self.region = region
        self.toks = toks
        self.ubox = ubox          # upright-пиксели, как отдал движок
        self.box = box            # выпрямленные пиксели, высота исправлена
        self.words_stored = words_stored  # боксы слов в сохранённых нормализованных координатах
        self.words_box = words_box        # боксы слов в выпрямленных пикселях

    @property
    def cx(self):
        return (self.box[0] + self.box[2]) / 2.0

    @property
    def cy(self):
        return (self.box[1] + self.box[3]) / 2.0

    @property
    def h(self):
        return self.box[3] - self.box[1]


def _usable_word_boxes(region: OCRTextRegion, toks: list[str]):
    words = region.words or ()
    if len(words) != len(toks) or not toks:
        return None
    boxes = [tuple(w[1]) for w in words]
    if len(toks) > 1 and len({tuple(round(v, 4) for v in b) for b in boxes}) < 2:
        return None
    return boxes


def _make_reg(index: int, region: OCRTextRegion, prep: PreparedPage, rotation: int) -> _Reg:
    w, h = prep.width, prep.height

    def px(norm_box):
        u = upright_box(norm_box, rotation)
        return (u[0] * w, u[1] * h, u[2] * w, u[3] * h)

    toks = region.text.split()
    ubox = px(region.bbox)
    box = prep.box_to_analysis(ubox)
    stored = _usable_word_boxes(region, toks)
    wbox = [prep.box_to_analysis(px(b)) for b in stored] if stored else None
    return _Reg(index, region, toks, ubox, box, stored, wbox)


# ---------------------------------------------------------------------------
# Слова по ячейкам (§5.3)
# ---------------------------------------------------------------------------

class _Tok:
    __slots__ = ("text", "x0", "x1", "cy", "sbox", "cell", "wi", "orig")

    def __init__(self, text, x0, x1, cy, sbox, cell, wi):
        self.text, self.orig = text, text
        self.x0, self.x1, self.cy = x0, x1, cy
        self.sbox = sbox
        self.cell = cell
        self.wi = wi


@dataclass
class GridFill:
    """Результат раскладки регионов по ячейкам сетки."""

    cells: list                  # LayoutCell (якоря построчно)
    used: list                   # индексы переданных регионов, попавших в таблицу
    unsplit: int = 0             # регионов через стену, которые не удалось разделить
    lost: int = 0                # фрагментов, не оказавшихся подстрокой текста ячейки


def _clean_token(text: str, x0: float, x1: float, xs: Sequence[float], th: float) -> str:
    s = text.strip(ARTIFACT_BARS)
    if s.startswith("[") and "]" not in s and any(abs(x0 - w) <= 0.5 * th for w in xs):
        s = s[1:]
    if s.endswith("]") and "[" not in s and any(abs(x1 - w) <= 0.5 * th for w in xs):
        s = s[:-1]
    s = s.strip(ARTIFACT_BARS)
    if s in ARTIFACT_LETTERS:
        cx = (x0 + x1) / 2.0
        if (x1 - x0) < 0.45 * th and any(abs(cx - w) <= 0.35 * th for w in xs):
            return ""
    return s


def _stored_clip(prep: PreparedPage, reg: _Reg, rotation: int, x_from: float, x_to: float):
    """Бокс региона (сохранённые нормализованные координаты), обрезанный по x
    сегмента; границы сегмента — в аналитических пикселях."""
    ay = reg.cy
    xa, _ = prep.from_analysis(x_from, ay)
    xb, _ = prep.from_analysis(x_to, ay)
    ux0, uy0, ux1, uy1 = reg.ubox
    lo, hi = max(ux0, min(xa, xb)), min(ux1, max(xa, xb))
    if hi <= lo:
        lo, hi = ux0, ux1
    nb = (lo / prep.width, uy0 / prep.height, hi / prep.width, uy1 / prep.height)
    return upright_box(nb, (360 - rotation) % 360)


def fill_grid(grid: Grid, regions: Sequence[OCRTextRegion], prep: PreparedPage, text_h: float,
              *, rotation: int | None = None, header: bool = True) -> GridFill:
    """Раскладывает регионы (нормализованные, как в ``normalize_regions``) по
    ячейкам сетки (§5.3).  Регионы с центром вне bbox таблицы (расширенного на
    ``tol``) пропускаются; индексы использованных возвращаются в ``used``.
    """
    if rotation is None:
        rotation = prep.rotation
    tol = table_tol(text_h)
    gx0, gy0, gx1, gy1 = grid.bbox
    ncell = len(grid.cells)
    per_cell: list[list[_Tok]] = [[] for _ in range(ncell)]
    reg_tokens: dict[int, list[_Tok]] = {}
    used: list[int] = []
    regs_by_pos: dict[int, _Reg] = {}
    unsplit = 0
    for pos, region in enumerate(regions):
        reg = _make_reg(pos, region, prep, rotation)
        if not reg.toks:
            continue
        if not (gx0 - tol <= reg.cx <= gx1 + tol and gy0 - tol <= reg.cy <= gy1 + tol):
            continue
        used.append(pos)
        regs_by_pos[pos] = reg
        toks: list[_Tok] = []
        if reg.words_box is not None:
            for wi, (tok, wb) in enumerate(zip(reg.toks, reg.words_box)):
                cell = grid.index_at((wb[0] + wb[2]) / 2.0, (wb[1] + wb[3]) / 2.0)
                toks.append(_Tok(tok, wb[0], wb[2], (wb[1] + wb[3]) / 2.0, reg.words_stored[wi], cell, wi))
        else:
            row = grid.row_at(reg.cy)
            walls = [x for x in grid.walls_in(row) if reg.box[0] + tol < x < reg.box[2] - tol]
            split = None
            if walls and prep.gray is not None:
                split = split_by_ink(prep.gray, reg.box, walls, len(reg.toks), tol, prep.scale)
            if walls and split is None:
                unsplit += 1
            if split is not None:
                edges, counts = split
                i = 0
                for k, cnt in enumerate(counts):
                    sbox = _stored_clip(prep, reg, rotation, edges[k], edges[k + 1])
                    cell = grid.index_at((edges[k] + edges[k + 1]) / 2.0, reg.cy)
                    for tok in reg.toks[i:i + cnt]:
                        toks.append(_Tok(tok, edges[k], edges[k + 1], reg.cy, sbox, cell, i))
                        i += 1
            else:
                cell = grid.index_at(reg.cx, reg.cy)
                n = max(len(reg.region.text), 1)
                pos_c = 0
                for wi, tok in enumerate(reg.toks):
                    s = reg.region.text.index(tok, pos_c)
                    pos_c = s + len(tok)
                    a = reg.box[0] + (reg.box[2] - reg.box[0]) * s / n
                    b = reg.box[0] + (reg.box[2] - reg.box[0]) * pos_c / n
                    toks.append(_Tok(tok, a, b, reg.cy, tuple(reg.region.bbox), cell, wi))
        for t in toks:
            t.text = _clean_token(t.text, t.x0, t.x1, grid.xs, text_h)
        reg_tokens[pos] = toks
        for t in toks:
            if t.text:
                per_cell[t.cell].append(t)

    cells: list[LayoutCell] = []
    lost = 0
    for ci, gc in enumerate(grid.cells):
        toks = per_cell[ci]
        text = _cell_text(toks, gc.box[2], text_h)
        frags = []
        for pos, rt in reg_tokens.items():
            mine = [t for t in rt if t.cell == ci and t.text]
            if not mine:
                continue
            reg = regs_by_pos[pos]
            intact = len(mine) == len(reg.toks) and all(t.text == t.orig for t in mine)
            if intact:
                frag = reg.region
            else:
                sb = [t.sbox for t in mine]
                bbox = (min(b[0] for b in sb), min(b[1] for b in sb), max(b[2] for b in sb), max(b[3] for b in sb))
                words = ()
                if reg.words_stored is not None:
                    words = tuple(reg.region.words[t.wi] for t in mine)
                frag = replace(reg.region, text=" ".join(t.text for t in mine), bbox=bbox, words=words)
            if frag.text in text:
                frags.append((reg.cy, reg.cx, frag))
            else:
                lost += 1
        frags.sort(key=lambda f: (round(f[0] / max(text_h, 1.0)), f[1]))
        nb = prep.box_from_analysis(gc.box)
        bbox = (max(0.0, nb[0] / prep.width), max(0.0, nb[1] / prep.height),
                min(1.0, nb[2] / prep.width), min(1.0, nb[3] / prep.height))
        cells.append(LayoutCell(row=gc.row, col=gc.col, row_span=gc.row_span, col_span=gc.col_span,
                                text=text, bbox=bbox, regions=tuple(f[2] for f in frags)))
    if header:
        cells = mark_header_cells(cells, grid.rows)
    return GridFill(cells=cells, used=used, unsplit=unsplit, lost=lost)


def _cell_text(toks: list[_Tok], right_edge: float, th: float) -> str:
    """Токены -> строки по y-центру (допуск 0.5·text_h) -> текст ячейки."""
    if not toks:
        return ""
    lines: list[list[_Tok]] = []
    for t in sorted(toks, key=lambda t: t.cy):
        if lines and abs(t.cy - sum(x.cy for x in lines[-1]) / len(lines[-1])) <= 0.5 * th:
            lines[-1].append(t)
        else:
            lines.append([t])
    out = ""
    prev_right = None
    for line in lines:
        line.sort(key=lambda t: t.x0)
        part = " ".join(t.text for t in line)
        if prev_right is not None:
            out += " " if prev_right >= right_edge - 1.5 * th else "\n"
        out += part
        prev_right = max(t.x1 for t in line)
    return out


def mark_header_cells(cells: Sequence[LayoutCell], rows: int) -> list[LayoutCell]:
    """§5.3.6: шапка — верхние строки (до 2), пока все якоря пусты или нет числа
    из ≥3 цифр и ≥50% непустых якорей начинаются с заглавной; плюс до конца
    ``row_span`` якорей первой строки.  Таблица из одной строки шапки не имеет."""
    cells = list(cells)
    if rows < 2:
        return cells
    by_row: dict[int, list[LayoutCell]] = {}
    for c in cells:
        by_row.setdefault(c.row, []).append(c)
    header_rows = 0
    for r in range(min(2, rows - 1)):
        anchors = by_row.get(r, [])
        filled = [c for c in anchors if c.text.strip()]
        if filled:
            if any(re.search(r"\d{3}", c.text) for c in filled):
                break
            caps = sum(1 for c in filled if c.text.strip()[0].isupper())
            if caps * 2 < len(filled):
                break
        header_rows += 1
    if header_rows == 0:
        return cells
    first = by_row.get(0, [])
    if first:
        header_rows = max(header_rows, max(c.row + c.row_span for c in first))
    header_rows = min(header_rows, rows - 1) if header_rows >= rows else header_rows
    return [replace(c, is_header=True) if c.row < header_rows else c for c in cells]


# ---------------------------------------------------------------------------
# Текст вне таблиц (§5.4)
# ---------------------------------------------------------------------------

class _Line:
    __slots__ = ("regs", "text", "x0", "y0", "x1", "y1", "h", "segs", "chars", "density",
                 "marker", "head", "centered", "bold")

    def __init__(self, regs: list[_Reg], th: float):
        regs = sorted(regs, key=lambda r: r.box[0])
        self.regs = regs
        self.text = " ".join(r.region.text for r in regs)
        self.x0 = min(r.box[0] for r in regs)
        self.x1 = max(r.box[2] for r in regs)
        self.y0 = min(r.box[1] for r in regs)
        self.y1 = max(r.box[3] for r in regs)
        self.h = max(regs, key=lambda r: len(r.region.text)).h
        self.chars = len(self.text)
        pieces = []
        for k, r in enumerate(regs):
            if r.words_box:
                pieces.extend((b[0], b[2], k) for b in r.words_box)
            else:
                pieces.append((r.box[0], r.box[2], k))
        pieces.sort()
        segs, reach, reach_k = 1, pieces[0][1], pieces[0][2]
        for a, b, k in pieces[1:]:
            limit = SEGMENT_GAP_EM if k == reach_k else SEGMENT_REGION_GAP_EM
            if a - reach >= limit * th:
                segs += 1
            if b > reach:
                reach, reach_k = b, k
        self.segs = segs
        self.density = 0.0
        self.marker = _parse_marker(self.text)
        self.head = False
        self.centered = False
        self.bold = False


def _parse_marker(text: str):
    m = _MARKER_RE.match(text)
    if not m:
        return None
    tok = m.group(1)
    if tok in LIST_SYMBOLS:
        return ("sym", tok, None)
    d = re.match(r"\(?(\d{1,3})[.)]", tok)
    if d:
        return ("num", tok, int(d.group(1)))
    letter = tok.strip("()")
    return ("let", tok, letter)


def _sequential(prev, cur) -> bool:
    if prev is None or cur is None or prev[0] != cur[0]:
        return False
    if prev[0] == "num":
        return cur[2] == prev[2] + 1
    if prev[0] == "let":
        a, b = prev[2], cur[2]
        if a in _RU_LETTERS and b in _RU_LETTERS:
            return _RU_LETTERS.index(b) == _RU_LETTERS.index(a) + 1
        return len(a) == len(b) == 1 and ord(b) == ord(a) + 1
    return False


def _ink_share(prep: PreparedPage, box) -> tuple[float, float]:
    """(число тёмных пикселей, площадь) бокса на аналитическом растре."""
    g, k = prep.gray, prep.scale
    x0, y0 = max(int(box[0] / k), 0), max(int(box[1] / k), 0)
    x1, y1 = min(int(math.ceil(box[2] / k)), g.shape[1]), min(int(math.ceil(box[3] / k)), g.shape[0])
    if x1 <= x0 or y1 <= y0:
        return 0.0, 0.0
    return float((g[y0:y1, x0:x1] < SKEW_INK_LEVEL).sum()), float((x1 - x0) * (y1 - y0))


def _group_lines(regs: list[_Reg], page_h: float, th: float) -> list[_Line]:
    order = sorted(regs, key=lambda r: (r.cy, r.box[0]))
    groups: list[list[_Reg]] = []
    for r in order:
        if groups:
            cur = groups[-1]
            mean = sum(x.cy for x in cur) / len(cur)
            hmax = max(x.h for x in cur)
            tol = LINE_TOL_FRAC_H * hmax
            if abs(r.cy - mean) <= tol:
                cur.append(r)
                continue
        groups.append([r])
    lines = [_Line(g, th) for g in groups]
    return _merge_lonely_markers(lines, th)


def _merge_lonely_markers(lines: list[_Line], th: float) -> list[_Line]:
    out: list[_Line] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = _MARKER_RE.match(ln.text)
        if m and m.end() >= len(ln.text) and i + 1 < len(lines) and ln.segs == 1:
            nxt = lines[i + 1]
            if not _MARKER_RE.match(nxt.text):
                out.append(_Line(ln.regs + nxt.regs, th))
                i += 2
                continue
        out.append(ln)
        i += 1
    return out


def _percentile(values: list[float], q: float) -> float:
    vals = sorted(values)
    return vals[min(int(q * (len(vals) - 1) + 0.5), len(vals) - 1)]


def _text_blocks(regs: list[_Reg], prep: PreparedPage, th: float, rotation: int):
    """Регионы вне таблиц -> блоки ``(ключ_сортировки, LayoutBlock)``."""
    if not regs:
        return []
    page_w, page_h = float(prep.width), float(prep.height)
    lines = _group_lines(regs, page_h, th)
    # -- статистика основного текста
    long_lines = [l for l in lines if l.chars >= 30]
    body_h = statistics.median([l.h for l in (long_lines or lines)])
    step = max(th / 2.0, 1.0)
    body_left = Counter(round(l.x0 / step) for l in lines).most_common(1)[0][0] * step
    wide = [l.x1 for l in lines if l.chars >= 40] or [l.x1 for l in lines]
    body_right = _percentile(wide, 0.9)
    mid = (body_left + body_right) / 2.0
    # -- жирность
    if prep.gray is not None:
        for l in lines:
            ink = area = 0.0
            for r in l.regs:
                a, b = _ink_share(prep, r.box)
                ink += a
                area += b
            l.density = ink / area if area else 0.0
        body_density = statistics.median([l.density for l in (long_lines or lines)])
    else:
        body_density = 0.0
    for l in lines:
        l.centered = (abs((l.x0 + l.x1) / 2.0 - mid) <= CENTER_TOL_W * page_w
                      and l.x0 - body_left > CENTER_INDENT_W * page_w
                      and body_right - l.x1 > CENTER_INDENT_W * page_w)
        l.bold = bool(body_density) and l.density >= HEADING_BOLD_RATIO * body_density
        text = l.text
        letters = [ch for ch in text if ch.isalpha()]
        caps = len(letters) >= 3 and all(ch.isupper() for ch in letters)
        numbered = bool(_NUMBERED_HEADING_RE.match(text))
        cand = (sum(ch.isalnum() for ch in text) >= 2 and l.chars <= HEADING_MAX_CHARS and not text.rstrip().endswith((",", ";")) and l.segs == 1
                and not (l.marker and l.marker[0] == "sym"))
        # крупный шрифт: строка не во всю ширину (высота бокса Vision у строк со скобками и
        # выносными элементами завышена, и полная первая строка абзаца иначе стала бы заголовком)
        big = l.h / body_h >= HEADING_SIZE_RATIO and l.x1 < body_right - HEADING_FULL_EM * th
        l.head = cand and (big or (l.bold and (numbered or caps)))

    def breaks(prev: _Line, cur: _Line, first: _Line) -> bool:
        if prev.segs >= 2 or cur.segs >= 2:
            return True
        if prev.head != cur.head:
            return True
        gap = cur.y0 - prev.y1
        if prev.head and cur.head:
            return gap > GAP_PARAGRAPH_EM * th or prev.centered != cur.centered or abs(cur.h / prev.h - 1.0) > 0.15
        if cur.marker:
            return True
        if gap > GAP_PARAGRAPH_EM * th:
            return True
        if prev.centered != cur.centered:
            return True
        prev_full = prev.x1 >= body_right - SHORT_LINE_EM * th
        if cur.x0 - body_left >= RED_LINE_EM * th and prev_full and not first.marker:
            return True
        tail = prev.text.rstrip()[-1:]
        if tail in (".", ";", ":", "!", "?") and not prev_full:
            head_char = cur.text.lstrip()[:1]
            if head_char.isupper():
                return True
        return False

    paras: list[list[_Line]] = []
    cur_para = [lines[0]]
    for prev, line in zip(lines, lines[1:]):
        if breaks(prev, line, cur_para[0]):
            paras.append(cur_para)
            cur_para = [line]
        else:
            cur_para.append(line)
    paras.append(cur_para)

    def is_heading(p: list[_Line]) -> bool:
        return (all(l.head for l in p) and len(p) <= HEADING_MAX_LINES
                and sum(l.chars for l in p) <= HEADING_MAX_CHARS)

    def make_block(kind: str, p: list[_Line], **extra) -> tuple:
        text = " ".join(l.text for l in p)
        regions = tuple(r.region for l in p for r in l.regs)
        x0, y0 = min(l.x0 for l in p), min(l.y0 for l in p)
        x1, y1 = max(l.x1 for l in p), max(l.y1 for l in p)
        ub = prep.box_from_analysis((x0, y0, x1, y1))
        bbox = (max(0.0, ub[0] / page_w), max(0.0, ub[1] / page_h), min(1.0, ub[2] / page_w), min(1.0, ub[3] / page_h))
        block = LayoutBlock(kind=kind, text=text, bbox=bbox, regions=regions, **extra)
        return ((y0, x0), block)

    out = []
    i, n = 0, len(paras)
    while i < n:
        p = paras[i]
        if is_heading(p):
            ratio = statistics.median([l.h for l in p]) / body_h
            out.append(make_block("heading", p, size_ratio=round(ratio, 3), centered=all(l.centered for l in p)))
            i += 1
            continue
        marker = p[0].marker
        if marker is None:
            out.append(make_block("paragraph", p))
            i += 1
            continue
        if marker[0] == "sym":
            out.append(make_block("list_item", p, ordered=False, marker=marker[1]))
            i += 1
            continue
        j = i + 1
        while (j < n and not is_heading(paras[j]) and paras[j][0].marker
               and _sequential(paras[j - 1][0].marker, paras[j][0].marker)):
            j += 1
        run = paras[i:j]
        if len(run) >= 2 and all(len(q) <= LIST_MAX_LINES for q in run):
            for q in run:
                out.append(make_block("list_item", q, ordered=True, marker=q[0].marker[1]))
        else:
            for q in run:
                out.append(make_block("paragraph", q))
        i = j
    return out


# ---------------------------------------------------------------------------
# Полный анализ страницы
# ---------------------------------------------------------------------------

def _has_geometry(region: OCRTextRegion) -> bool:
    x0, y0, x1, y1 = region.bbox
    if x1 <= x0 or y1 <= y0:
        return False
    return not (x0 <= 0.0 and y0 <= 0.0 and x1 >= 1.0 and y1 >= 1.0)


def _sideways(infos) -> bool:
    """Строки повёрнутой страницы, поворот которой движок не сообщил: боксы
    большинства строк от 5 символов вытянуты по вертикали."""
    lines = [r for r in infos if len(r.region.text) >= SIDEWAYS_MIN_CHARS]
    tall = sum(1 for r in lines if (r.ubox[3] - r.ubox[1]) > (r.ubox[2] - r.ubox[0]))
    return bool(lines) and tall * 2 > len(lines)


def analyze_page_layout_impl(regions: Sequence[OCRTextRegion], gray=None) -> PageLayout | None:
    """Разметка страницы по регионам и растру (§5).  Без растра таблицы с
    линиями и жирность не определяются.  Исключения наружу не перехватываются
    (это делает фасад ``scan_structure.analyze_page_layout``)."""
    regs = dedupe_regions(normalize_regions(regions))
    if not regs or not all(_has_geometry(r) for r in regs):
        return None
    rotation = Counter(r.rotation for r in regs).most_common(1)[0][0]
    prep = None
    if gray is not None:
        try:
            prep = prepare_page(gray, rotation)
        except ImportError:  # numpy не установлен: анализ без растра
            prep = None
    if prep is None:
        w, h = VIRTUAL_PAGE
        prep = PreparedPage(gray=None, scale=1, width=w, height=h, rotation=rotation)
    infos = [_make_reg(i, r, prep, rotation) for i, r in enumerate(regs)]
    if _sideways(infos):
        return None
    heights = [r.h for r in infos if len(r.region.text) >= 3] or [r.h for r in infos]
    th = min(max(statistics.median(heights), TEXT_H_MIN), TEXT_H_MAX)

    tables: list[tuple] = []
    consumed: set[int] = set()
    if prep.gray is not None and not prep.skew_edge:
        rules = find_rules(prep.gray, th, prep.scale)
        grids = find_table_grids(rules, th, (prep.width, prep.height))
        tol = table_tol(th)
        owners: dict[int, list[int]] = {}
        for r in infos:
            best = None
            for gi, g in enumerate(grids):
                x0, y0, x1, y1 = g.bbox
                if x0 <= r.cx <= x1 and y0 <= r.cy <= y1:
                    best = gi
                    break
                if best is None and x0 - tol <= r.cx <= x1 + tol and y0 - tol <= r.cy <= y1 + tol:
                    best = gi
            if best is not None:
                owners.setdefault(best, []).append(r.index)
        for gi, members in owners.items():
            grid = grids[gi]
            fill = fill_grid(grid, [regs[i] for i in members], prep, th, rotation=rotation)
            consumed.update(members[p] for p in fill.used)
            frags = tuple(rg for c in fill.cells for rg in c.regions)
            ub = prep.box_from_analysis(grid.bbox)
            bbox = (max(0.0, ub[0] / prep.width), max(0.0, ub[1] / prep.height),
                    min(1.0, ub[2] / prep.width), min(1.0, ub[3] / prep.height))
            block = LayoutBlock(kind="table", bbox=bbox, regions=frags, rows=grid.rows, cols=grid.cols,
                                cells=tuple(fill.cells))
            tables.append(((grid.bbox[1], grid.bbox[0]), block))
    rest = [r for r in infos if r.index not in consumed]
    blocks = tables + _text_blocks(rest, prep, th, rotation)
    if not blocks:
        return None
    blocks.sort(key=lambda kb: kb[0])
    return PageLayout(blocks=tuple(b for _k, b in blocks), source="geometry", rotation=rotation)


# ---------------------------------------------------------------------------
# Таблицы Indra с линиями (§6.5)
# ---------------------------------------------------------------------------

SIMILAR_MIN = 0.8                 # ячейки HTML и геометрии «те же» при сходстве не ниже
TABLE_COVER_MIN = 0.7             # сетка покрывает не меньше доли площади блока Table


def _raster_state(gray_getter):
    """``(prep, rules по text_h)`` — подготовка страницы один раз на страницу."""
    cache = getattr(gray_getter, "_scan_cache", None)
    if cache is None:
        cache = {}
        try:
            gray_getter._scan_cache = cache
        except AttributeError:
            pass
    if "prep" not in cache:
        gray = gray_getter()
        cache["prep"] = prepare_page(gray, 0) if gray is not None else None
        cache["rules"] = {}
    return cache["prep"], cache["rules"]


def _similar(a: str, b: str) -> bool:
    """Тексты ячеек совпадают с точностью до опечаток OCR (по ключу из букв и цифр)."""
    ka = re.sub(r"[\W_]+", "", a.casefold())
    kb = re.sub(r"[\W_]+", "", b.casefold())
    if ka == kb:
        return True
    return difflib.SequenceMatcher(None, ka, kb).ratio() >= SIMILAR_MIN


def _norm_box(prep: PreparedPage, box):
    ub = prep.box_from_analysis(box)
    return (max(0.0, ub[0] / prep.width), max(0.0, ub[1] / prep.height),
            min(1.0, ub[2] / prep.width), min(1.0, ub[3] / prep.height))


def _para(regions, prep: PreparedPage, rotation: int):
    if not regions:
        return None
    boxes = [upright_box(r.bbox, rotation) for r in regions]
    bbox = (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))
    return LayoutBlock(kind="paragraph", text=" ".join(r.text for r in regions if r.text),
                       bbox=bbox, regions=tuple(regions))


def indra_table_from_raster(gray_getter, rotation: int, block, size, html, grid=None):
    """§6.5: таблица Indra с линиями по растру.

    ``gray_getter`` отдаёт upright-растр страницы; ``block`` — блок ``Table``
    (``scan_indra._Block``); ``html`` — ``HtmlMatch`` или ``None``; ``grid`` —
    разобранный HTML ``(rows, cols, cells)`` или ``None``.  Возвращает список
    блоков (абзацы вне сетки и таблица) либо ``None``, если линий нет или ни
    растровый путь, ни HTML для таблицы с линиями не годятся (тогда блок
    строит вызывающий).
    """
    import numpy as np  # noqa: F401  (проверка наличия numpy)
    import scan_indra

    if gray_getter is None or not block.regions or block.bbox is None:
        return None
    prep, rules_cache = _raster_state(gray_getter)
    if prep is None or prep.gray is None or prep.skew_edge:
        return None
    regs = [_make_reg(i, r, prep, rotation) for i, r in enumerate(block.regions)]
    heights = [r.h for r in regs if len(r.region.text) >= 3] or [r.h for r in regs]
    th = min(max(statistics.median(heights), TEXT_H_MIN), TEXT_H_MAX)
    key = round(th)
    if key not in rules_cache:
        rules_cache[key] = find_rules(prep.gray, th, prep.scale)
    rules = rules_cache[key]

    nb = block.bbox
    bb = prep.box_to_analysis((nb[0] * prep.width, nb[1] * prep.height,
                               nb[2] * prep.width, nb[3] * prep.height))
    pad = 0.5 * th
    ext = (bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad)
    sgrid = grid_from_rules(rules, ext, th)
    if sgrid is None or sgrid.rows < 2 or sgrid.cols < 2:
        return None
    gx0, gy0, gx1, gy1 = sgrid.bbox
    inter_w = max(0.0, min(gx1, bb[2]) - max(gx0, bb[0]))
    inter_h = max(0.0, min(gy1, bb[3]) - max(gy0, bb[1]))
    area = max((bb[2] - bb[0]) * (bb[3] - bb[1]), 1.0)
    if inter_w * inter_h < TABLE_COVER_MIN * area:
        return None

    fill = fill_grid(sgrid, list(block.regions), prep, th, rotation=rotation)
    used = set(fill.used)
    outside = [r for i, r in enumerate(block.regions) if i not in used]
    region_texts = [r.text for r in block.regions]
    table_bbox = _norm_box(prep, sgrid.bbox)
    before = [r for r in outside if upright_box(r.bbox, rotation)[1] * prep.height < gy0]
    after = [r for r in outside if r not in before]

    def build(rows, cols, cells, regions):
        out = [_para(before, prep, rotation)]
        out.append(LayoutBlock(kind="table", bbox=table_bbox, regions=tuple(regions),
                               rows=rows, cols=cols, cells=tuple(cells), borderless=False))
        out.append(_para(after, prep, rotation))
        return [b for b in out if b is not None]

    geometry_ok = (fill.unsplit == 0 and fill.lost == 0 and
                   scan_indra._balance_ok([c.text for c in fill.cells] + [r.text for r in outside], region_texts))

    # п. 1: форма HTML совпала с растровой сеткой -> тексты из HTML.  Если деление
    # по чернилам удалось для всех строк, но слова в HTML лежат в других ячейках
    # (модель таблиц ошиблась в сетке строки), верна измеренная геометрия.
    if grid is not None:
        hrows, hcols, hcells = grid
        want = {(c.row, c.col, c.row_span, c.col_span) for c in hcells}
        have = {(c.row, c.col, c.row_span, c.col_span) for c in fill.cells}
        if (hrows, hcols) == (sgrid.rows, sgrid.cols) and want == have and \
                scan_indra._balance_ok([c.text for c in hcells] + [r.text for r in outside], region_texts):
            raster = {(c.row, c.col): c for c in fill.cells}
            agrees = all(_similar(hc.text, raster[(hc.row, hc.col)].text) for hc in hcells)
            if agrees or not geometry_ok:
                frag_ok = fill.unsplit == 0 and fill.lost == 0
                matched = {(c.row, c.col): c for c in html.cells} if html is not None else {}
                cells = []
                for hc in hcells:
                    rc = raster[(hc.row, hc.col)]
                    regs_c = rc.regions if frag_ok else matched.get((hc.row, hc.col), hc).regions
                    cells.append(replace(hc, bbox=rc.bbox, regions=tuple(regs_c)))
                frags = tuple(rg for c in cells for rg in c.regions)
                return build(sgrid.rows, sgrid.cols, cells, frags)

    # п. 2: геометрия (деление по чернилам)
    if geometry_ok:
        frags = tuple(rg for c in fill.cells for rg in c.regions)
        return build(sgrid.rows, sgrid.cols, fill.cells, frags)

    # п. 3: HTML, прошедший §6.4 (линии в блоке есть, значит не borderless)
    if html is not None:
        blocks = scan_indra._table_blocks_from_html(html, block)
        return [replace(b, borderless=False) if b.kind == "table" else b for b in blocks]
    return None
