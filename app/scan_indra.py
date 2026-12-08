# -*- coding: utf-8 -*-
"""Разметка страницы по результату Indra: блоки, метки и HTML-таблицы.

Входные данные: страница движка (``lines``, ``blocks``, ``markdown``,
``rotation``), регионы приложения и соответствие «строка -> регион».
Модуль не импортирует ``numpy`` на уровне модуля; растровая часть
(``_table_from_raster``) подключается лениво.  Тексты в журнал не пишутся.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from statistics import median
from typing import Any, Sequence

from ocr_backend import OCRTextRegion, normalize_ocr_line, upright_box
from scan_structure import LayoutBlock, LayoutCell, PageLayout

logger = logging.getLogger(__name__)

MAX_TABLE_CELLS = 4000
MAX_SPAN = 32

_MARKER_RE = re.compile(r"^\s*([•·●▪◦‣\-–—*]|\(?\d{1,3}[.)]|\(?[а-яёa-z]\))(\s+|$)")
_TABLE_RE = re.compile(r"<table>.*?</table>", re.S)
_KEY_RE = re.compile(r"[\W_]+")

_BULLETS = "•·●▪◦‣-–—*"
_FOOTNOTE_LABELS = {"Footnote", "Page-Header", "Page-Footer"}
_PER_LINE_LABELS = {"Form", "Table-Of-Contents"}


# ---------------------------------------------------------------------------
# HTML -> сетка
# ---------------------------------------------------------------------------

def _span(value: str | None) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return number if 1 <= number <= MAX_SPAN else 1


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.rows: list[list[dict]] = []
        self._row: list[dict] | None = None
        self._cell: dict | None = None
        self._parts: list[str] = []

    def _close_cell(self) -> None:
        if self._cell is not None and self._row is not None:
            self._cell["text"] = normalize_ocr_line(" ".join("".join(self._parts).split()))
            self._row.append(self._cell)
        self._cell = None
        self._parts = []

    def _close_row(self) -> None:
        self._close_cell()
        if self._row is not None:
            self.rows.append(self._row)
        self._row = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            if self.depth > 1 and self._cell is not None:
                self._parts.append(" ")
            return
        if self.depth != 1:
            return
        if tag == "tr":
            self._close_row()
            self._row = []
        elif tag in ("td", "th"):
            self._close_cell()
            if self._row is None:
                self._row = []
            values = dict(attrs)
            self._cell = {
                "th": tag == "th",
                "rs": _span(values.get("rowspan")),
                "cs": _span(values.get("colspan")),
            }
        elif tag == "br" and self._cell is not None:
            self._parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and self._cell is not None:
            self._parts.append(" ")

    def handle_endtag(self, tag):
        if tag == "table":
            if self.depth == 1:
                self._close_row()
            self.depth = max(0, self.depth - 1)
            return
        if self.depth != 1:
            return
        if tag == "tr":
            self._close_row()
        elif tag in ("td", "th"):
            self._close_cell()

    def handle_data(self, data):
        if self._cell is not None:
            self._parts.append(data)


def parse_html_table_impl(html: str) -> tuple[int, int, list[LayoutCell]] | None:
    """Одна ``<table>`` -> (строки, колонки, якоря ячеек) либо ``None``."""
    parser = _TableParser()
    parser.feed(html or "")
    parser.close()
    parser._close_row()
    rows = parser.rows
    if not rows:
        return None
    n_rows = len(rows)
    occupied: set[tuple[int, int]] = set()
    cells: list[LayoutCell] = []
    n_cols = 0
    for r, row in enumerate(rows):
        c = 0
        for item in row:
            while (r, c) in occupied:
                c += 1
            row_span = min(item["rs"], n_rows - r)
            col_span = item["cs"]
            for rr in range(r, r + row_span):
                for cc in range(c, c + col_span):
                    if (rr, cc) in occupied:
                        return None
                    occupied.add((rr, cc))
            cells.append(LayoutCell(row=r, col=c, row_span=row_span, col_span=col_span,
                                    text=item["text"], is_header=item["th"]))
            n_cols = max(n_cols, c + col_span)
            c += col_span
    if not cells or n_rows * n_cols > MAX_TABLE_CELLS:
        return None
    return n_rows, n_cols, cells


# ---------------------------------------------------------------------------
# Вспомогательное
# ---------------------------------------------------------------------------

def _key(text: str) -> str:
    return _KEY_RE.sub("", (text or "").casefold())


def _clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _field(obj: Any, name: str, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _region_box(region: OCRTextRegion) -> tuple[float, float, float, float]:
    return upright_box(region.bbox, region.rotation)


def _union(boxes: Sequence[tuple[float, float, float, float]]):
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _norm_bbox(raw, size) -> tuple[float, float, float, float] | None:
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    wu, hu = max(float(size[0]), 1.0), max(float(size[1]), 1.0)
    return (_clamp01(x0 / wu), _clamp01(y0 / hu), _clamp01(x1 / wu), _clamp01(y1 / hu))


@dataclass(eq=False)
class _Block:
    label: str
    text: str
    bbox: tuple[float, float, float, float] | None
    lines: list[Any]
    regions: list[OCRTextRegion]  # регионы строк по порядку (без пустых)
    line_regions: list[OCRTextRegion | None]


def _split_blocks(page, regions, line_to_region, size) -> list[_Block] | None:
    """§6.1: блоки -> строки с проверкой сырых line.text."""
    raw_blocks = getattr(page, "blocks", None) or []
    if not raw_blocks:
        return None
    lines = list(getattr(page, "lines", None) or [])
    if len(line_to_region) != len(lines):
        return None
    out: list[_Block] = []
    pos = 0
    for raw in raw_blocks:
        text = _field(raw, "text", "") or ""
        n = 0 if text == "" else len(text.split("\n"))
        chunk = lines[pos:pos + n]
        if len(chunk) != n:
            return None
        if "\n".join(str(getattr(line, "text", "")) for line in chunk) != text:
            return None
        line_regions: list[OCRTextRegion | None] = []
        for idx in range(pos, pos + n):
            ref = line_to_region[idx]
            line_regions.append(regions[ref] if ref is not None and 0 <= ref < len(regions) else None)
        pos += n
        out.append(_Block(
            label=str(_field(raw, "label", "Text") or "Text"),
            text=text,
            bbox=_norm_bbox(_field(raw, "bbox"), size),
            lines=chunk,
            regions=[r for r in line_regions if r is not None],
            line_regions=line_regions,
        ))
    if pos != len(lines):
        return None
    return out


def _join(regions: Sequence[OCRTextRegion]) -> str:
    return " ".join(r.text for r in regions if r.text)


def _bbox_of(regions: Sequence[OCRTextRegion], fallback=None):
    return _union([_region_box(r) for r in regions]) or fallback


# ---------------------------------------------------------------------------
# Блоки без таблиц
# ---------------------------------------------------------------------------

def _body_metrics(blocks: Sequence[_Block]) -> tuple[float, float, float]:
    """(медиана высоты строки Text, левый край, правый край основного текста)."""
    texts = [b for b in blocks if b.label == "Text" and b.bbox and b.regions]
    pool = texts or [b for b in blocks if b.bbox and b.regions]
    heights = [(b.bbox[3] - b.bbox[1]) / max(len(b.lines), 1) for b in texts]
    med = median(heights) if heights else 0.0
    if not pool:
        return med, 0.0, 1.0
    left = median(b.bbox[0] for b in pool)
    rights = sorted(b.bbox[2] for b in pool)
    right = rights[min(len(rights) - 1, int(0.9 * len(rights)))]
    return med, left, right


def _is_centered(bbox, left: float, right: float) -> bool:
    if bbox is None:
        return False
    mid = (left + right) / 2
    return (abs((bbox[0] + bbox[2]) / 2 - mid) <= 0.04
            and bbox[0] - left > 0.08 and right - bbox[2] > 0.08)


def _list_items(block: _Block) -> list[LayoutBlock]:
    items: list[tuple[str, list[OCRTextRegion]]] = []
    pending = ""
    pending_regions: list[OCRTextRegion] = []
    for region in block.regions:
        text = region.text
        match = _MARKER_RE.match(text)
        if pending:
            text = f"{pending} {text}"
            items.append((text, pending_regions + [region]))
            pending, pending_regions = "", []
            continue
        if match and not text[match.end():].strip():
            pending, pending_regions = text.strip(), [region]
            continue
        if match or not items:
            items.append((text, [region]))
        else:
            prev_text, prev_regions = items[-1]
            items[-1] = (f"{prev_text} {text}", prev_regions + [region])
    if pending:
        items.append((pending, pending_regions))
    out: list[LayoutBlock] = []
    for text, regs in items:
        match = _MARKER_RE.match(text)
        marker = match.group(1) if match else ""
        ordered = bool(marker) and marker not in _BULLETS
        out.append(LayoutBlock(kind="list_item", text=text, bbox=_bbox_of(regs, block.bbox),
                               regions=tuple(regs), ordered=ordered, marker=marker))
    return out


def _simple_blocks(block: _Block, med_h: float, left: float, right: float) -> list[LayoutBlock]:
    label = block.label
    if not block.regions:
        return []
    if label == "Section-Header":
        height = ((block.bbox[3] - block.bbox[1]) / max(len(block.lines), 1)) if block.bbox else 0.0
        ratio = height / med_h if med_h > 0 and height > 0 else 1.0
        return [LayoutBlock(kind="heading", text=_join(block.regions), bbox=block.bbox,
                            regions=tuple(block.regions), size_ratio=ratio,
                            centered=_is_centered(block.bbox, left, right))]
    if label == "List-Group":
        return _list_items(block)
    if label == "Caption":
        return [LayoutBlock(kind="caption", text=_join(block.regions), bbox=block.bbox,
                            regions=tuple(block.regions))]
    if label in _FOOTNOTE_LABELS:
        return [LayoutBlock(kind="footnote", text=_join(block.regions), bbox=block.bbox,
                            regions=tuple(block.regions))]
    if label in _PER_LINE_LABELS:
        return _per_line_paragraphs(block.regions)
    return [LayoutBlock(kind="paragraph", text=_join(block.regions), bbox=block.bbox,
                        regions=tuple(block.regions))]


def _per_line_paragraphs(regions: Sequence[OCRTextRegion]) -> list[LayoutBlock]:
    return [LayoutBlock(kind="paragraph", text=r.text, bbox=_region_box(r), regions=(r,))
            for r in regions if r.text]


# ---------------------------------------------------------------------------
# Таблицы: сопоставление HTML и блока
# ---------------------------------------------------------------------------

@dataclass
class HtmlMatch:
    """Результат сопоставления HTML-таблицы с Table-блоком (§6.4)."""

    rows: int
    cols: int
    cells: list[LayoutCell]  # якоря с текстом из HTML, bbox и регионами
    tail: list[OCRTextRegion]  # строки заголовка таблицы вне ячеек


def _match_regions(cells: Sequence[LayoutCell], regions: Sequence[OCRTextRegion]):
    """§6.4.3: регионы по ячейкам; возвращает (списки регионов, хвост)."""
    remains = [_key(c.text) for c in cells]
    assigned: list[list[OCRTextRegion]] = [[] for _ in cells]
    tail: list[OCRTextRegion] = []
    cursor = 0
    n = len(cells)
    for region in regions:
        rkey = _key(region.text)
        if not rkey:
            tail.append(region)
            continue
        found = -1
        for idx in list(range(cursor, n)) + list(range(0, cursor)):
            if rkey in remains[idx]:
                found = idx
                break
        if found < 0:
            tail.append(region)
            continue
        remains[found] = remains[found].replace(rkey, "", 1)
        assigned[found].append(region)
        cursor = found
    return assigned, tail


def _balance_ok(texts: Sequence[str], region_texts: Sequence[str]) -> bool:
    """§6.4.4: мультимножества символов ключей совпадают до допуска."""
    have: Counter = Counter()
    for t in texts:
        have.update(_key(t))
    want: Counter = Counter()
    for t in region_texts:
        want.update(_key(t))
    total = sum(want.values())
    diff = sum(((have - want) + (want - have)).values())
    return diff <= max(2, 0.03 * total)


def _match_html(grid, block: _Block) -> HtmlMatch | None:
    rows, cols, cells = grid
    assigned, tail = _match_regions(cells, block.regions)
    texts = [c.text for c in cells] + [r.text for r in tail]
    if not _balance_ok(texts, [r.text for r in block.regions]):
        return None
    out: list[LayoutCell] = []
    for cell, regs in zip(cells, assigned):
        out.append(replace(cell, regions=tuple(regs), bbox=_bbox_of(regs)))
    return HtmlMatch(rows=rows, cols=cols, cells=out, tail=tail)


def _table_from_raster(gray_getter, rotation: int, block: _Block, size, html: HtmlMatch | None,
                       grid=None) -> list[LayoutBlock] | None:
    """§6.5: таблица с линиями по растру; ``None`` — растровый путь не годится.

    Точка расширения.  Реализация живёт в ``scan_geometry`` (находит сетку в
    bbox блока, делит строки по чернилам) и должна вернуть готовый список
    блоков (хвост-абзац и таблицу) либо ``None``; при отсутствии модуля или
    функции возвращается ``None``, и блок строится по HTML либо построчно.
    ``html`` — HTML, прошедший §6.4 (или ``None``); ``grid`` — разобранная
    HTML-таблица ``(строки, колонки, якоря)`` до сопоставления с регионами
    (строка OCR через несколько ячеек не проходит §6.4.3, но тексты HTML
    остаются годными, §6.5 п. 1).
    """
    try:
        import scan_geometry

        impl = scan_geometry.indra_table_from_raster
    except (ImportError, AttributeError):
        return None
    try:
        return impl(gray_getter, rotation, block, size, html, grid=grid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("indra table raster: %s", type(exc).__name__)
        return None


def _table_blocks_from_html(match: HtmlMatch, block: _Block) -> list[LayoutBlock]:
    out: list[LayoutBlock] = []
    if match.tail:
        out.append(LayoutBlock(kind="paragraph", text=_join(match.tail),
                               bbox=_bbox_of(match.tail), regions=tuple(match.tail)))
    out.append(LayoutBlock(kind="table", bbox=block.bbox, regions=tuple(block.regions),
                           rows=match.rows, cols=match.cols, cells=tuple(match.cells),
                           borderless=True))
    return out


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def layout_from_indra_impl(page, regions: Sequence[OCRTextRegion], line_to_region: Sequence[int | None],
                           size: tuple[int, int], gray=None) -> PageLayout | None:
    blocks = _split_blocks(page, regions, line_to_region, size)
    if blocks is None:
        return None
    rotation = int(getattr(page, "rotation", 0) or 0) % 360

    med_h, left, right = _body_metrics(blocks)

    eligible = [b for b in blocks if b.label == "Table" and len(b.lines) >= 2]
    tables_html = _TABLE_RE.findall(getattr(page, "markdown", None) or "")
    grids: dict[int, Any] = {}
    if eligible and len(eligible) == len(tables_html):
        for blk, html in zip(eligible, tables_html):
            grids[id(blk)] = parse_html_table_impl(html)

    gray_cache: dict[str, Any] = {}

    def gray_getter():
        """Сохранённый растр, повёрнутый в upright (один раз)."""
        if gray is None:
            return None
        if "up" not in gray_cache:
            if rotation:
                import numpy as np

                gray_cache["up"] = np.rot90(gray, -(rotation // 90))
            else:
                gray_cache["up"] = gray
        return gray_cache["up"]

    result: list[LayoutBlock] = []
    for blk in blocks:
        if blk.label == "Table":
            result.extend(_table_block(blk, grids.get(id(blk)), eligible, rotation, size,
                                       gray_getter if gray is not None else None))
        else:
            result.extend(_simple_blocks(blk, med_h, left, right))
    if not result:
        return None
    return PageLayout(blocks=tuple(result), source="indra", rotation=rotation)


def _table_block(blk: _Block, grid, eligible, rotation: int, size, gray_getter) -> list[LayoutBlock]:
    if not blk.regions:
        return []
    if not any(blk is e for e in eligible):  # одна строка: обычный абзац
        return _per_line_paragraphs(blk.regions)
    match = _match_html(grid, blk) if grid is not None else None
    if gray_getter is not None:
        raster = _table_from_raster(gray_getter, rotation, blk, size, match, grid=grid)
        if raster:
            return raster
    if match is not None:
        return _table_blocks_from_html(match, blk)
    return _per_line_paragraphs(blk.regions)
