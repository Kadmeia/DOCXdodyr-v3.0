# -*- coding: utf-8 -*-
"""Структура страницы скана: модель разметки, разбор HTML-таблиц, сборка DOCX.

Модуль не зависит от GUI и от OCR-движков.  ``numpy`` импортируется лениво
только в растровых функциях (``scan_geometry``); остальное работает на чистом
Python.  Тексты ячеек и блоков в журнал не пишутся: только числа и имена типов
исключений.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Sequence

from ocr_backend import OCRTextRegion, normalize_ocr_line

logger = logging.getLogger(__name__)

BLOCK_KINDS = ("heading", "paragraph", "list_item", "table", "caption", "footnote")


@dataclass(frozen=True)
class LayoutCell:
    row: int
    col: int  # якорь, с нуля
    row_span: int = 1
    col_span: int = 1
    text: str = ""  # нормализованный текст; "\n" между абзацами ячейки
    bbox: tuple[float, float, float, float] | None = None
    regions: tuple[OCRTextRegion, ...] = ()  # region.text — точная подстрока text
    is_header: bool = False


@dataclass(frozen=True)
class LayoutBlock:
    kind: str
    text: str = ""  # для table пусто
    bbox: tuple[float, float, float, float] | None = None
    regions: tuple[OCRTextRegion, ...] = ()
    level: int = 0  # heading: 1..3 (assign_heading_levels)
    ordered: bool = False  # list_item
    marker: str = ""  # list_item: копия маркера; сам маркер остаётся и в text
    size_ratio: float = 1.0
    centered: bool = False
    rows: int = 0
    cols: int = 0
    cells: tuple[LayoutCell, ...] = ()  # table: только якоря, строка за строкой
    borderless: bool = False


@dataclass(frozen=True)
class PageLayout:
    blocks: tuple[LayoutBlock, ...]
    source: str  # "indra" | "geometry"
    rotation: int = 0


def normalize_regions(regions: Sequence[OCRTextRegion]) -> list[OCRTextRegion]:
    """§5.0.1: нормализовать тексты регионов, пустые выбросить."""
    out: list[OCRTextRegion] = []
    for region in regions:
        text = normalize_ocr_line(region.text or "").strip()
        if text:
            out.append(replace(region, text=text))
    return out


def _inside_share(inner, outer) -> float:
    ix0, iy0 = max(inner[0], outer[0]), max(inner[1], outer[1])
    ix1, iy1 = min(inner[2], outer[2]), min(inner[3], outer[3])
    area = max(0.0, inner[2] - inner[0]) * max(0.0, inner[3] - inner[1])
    if area <= 0:
        return 0.0
    return max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0) / area


def dedupe_regions(regions: Sequence[OCRTextRegion]) -> list[OCRTextRegion]:
    """§5.0.2: регион B удаляется, если ≥70% его площади внутри A и текст B
    содержит текст A или является его подстрокой (остаётся A)."""
    items = list(regions)
    dropped: set[int] = set()
    for i, a in enumerate(items):
        if i in dropped:
            continue
        for j, b in enumerate(items):
            if j == i or j in dropped:
                continue
            if _inside_share(b.bbox, a.bbox) < 0.7:
                continue
            if b.text in a.text or a.text in b.text:
                dropped.add(j)
    return [r for k, r in enumerate(items) if k not in dropped]


# ---------------------------------------------------------------------------
# Фасад: реализация разнесена по модулям, публичные имена остаются здесь.
#   scan_geometry.analyze_page_layout_impl(regions, gray) -> PageLayout | None
#   scan_indra.layout_from_indra_impl(page, regions, line_to_region, size, gray) -> PageLayout | None
#   scan_indra.parse_html_table_impl(html) -> (rows, cols, cells) | None
# Функции анализа при внутреннем исключении возвращают None и пишут в журнал
# только имя типа исключения.
# ---------------------------------------------------------------------------

def analyze_page_layout(regions: Sequence[OCRTextRegion], gray=None) -> PageLayout | None:
    try:
        import scan_geometry

        return scan_geometry.analyze_page_layout_impl(regions, gray)
    except Exception as exc:  # noqa: BLE001
        logger.warning("analyze_page_layout: %s", type(exc).__name__)
        return None


def layout_from_indra(page, regions: Sequence[OCRTextRegion], line_to_region: Sequence[int | None],
                      size: tuple[int, int], gray=None) -> PageLayout | None:
    try:
        import scan_indra

        return scan_indra.layout_from_indra_impl(page, regions, line_to_region, size, gray)
    except Exception as exc:  # noqa: BLE001
        logger.warning("layout_from_indra: %s", type(exc).__name__)
        return None


def parse_html_table(html: str) -> tuple[int, int, list[LayoutCell]] | None:
    try:
        import scan_indra

        return scan_indra.parse_html_table_impl(html)
    except Exception as exc:  # noqa: BLE001
        logger.warning("parse_html_table: %s", type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# Вывод и проверки.  Функции вывода исключения не перехватывают: сбой
# обезличивания должен дойти до вызывающего кода, а сбой сборки DOCX узнаётся
# по исключению.
# ---------------------------------------------------------------------------

# Разрыв между кластерами размеров заголовков (§5.5).
_HEADING_CLUSTER_GAP = 0.12


def assign_heading_levels(layouts: Sequence[PageLayout | None]) -> list[PageLayout | None]:
    """§5.5: уровни заголовков по всему документу.  Ключ = (кластер размера, centered)."""
    try:
        ratios = sorted(
            {b.size_ratio for lay in layouts if lay is not None for b in lay.blocks if b.kind == "heading"},
            reverse=True,
        )
        if not ratios:
            return list(layouts)
        cluster_of: dict[float, int] = {}
        cluster = 0
        prev = None
        for ratio in ratios:
            if prev is not None and prev - ratio > _HEADING_CLUSTER_GAP:
                cluster += 1
            cluster_of[ratio] = cluster
            prev = ratio
        keys = sorted(
            {
                (cluster_of[b.size_ratio], 0 if b.centered else 1)
                for lay in layouts
                if lay is not None
                for b in lay.blocks
                if b.kind == "heading"
            }
        )
        level_of = {key: min(3, i + 1) for i, key in enumerate(keys)}
        out: list[PageLayout | None] = []
        for lay in layouts:
            if lay is None:
                out.append(None)
                continue
            blocks = tuple(
                replace(b, level=level_of[(cluster_of[b.size_ratio], 0 if b.centered else 1)])
                if b.kind == "heading"
                else b
                for b in lay.blocks
            )
            out.append(replace(lay, blocks=blocks))
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("assign_heading_levels: %s", type(exc).__name__)
        return list(layouts)


def _alnum_counter(text: str):
    from collections import Counter

    return Counter(ch for ch in (text or "").casefold() if ch.isalnum())


def layout_matches_regions(layout: PageLayout, regions: Sequence[OCRTextRegion], tolerance: float = 0.03) -> bool:
    """§7.2: мультимножество букв и цифр разметки против регионов страницы
    (после нормализации и дедупликации) отличается не более чем на max(3, tolerance·N)."""
    try:
        expected = _alnum_counter("".join(r.text for r in dedupe_regions(normalize_regions(regions))))
        actual = _alnum_counter("")
        for block in layout.blocks:
            if block.kind == "table":
                for cell in block.cells:
                    actual.update(_alnum_counter(cell.text))
            else:
                actual.update(_alnum_counter(block.text))
        total = sum(expected.values())
        diff = sum(((expected - actual) + (actual - expected)).values())
        return diff <= max(3, tolerance * total)
    except Exception as exc:  # noqa: BLE001
        logger.warning("layout_matches_regions: %s", type(exc).__name__)
        return False


def layout_grid(block: LayoutBlock) -> list[list[str]]:
    """Прямоугольная сетка table-блока; текст якоря повторён по всему объединению."""
    grid = [["" for _ in range(block.cols)] for _ in range(block.rows)]
    for cell in block.cells:
        for r in range(cell.row, min(block.rows, cell.row + max(1, cell.row_span))):
            for c in range(cell.col, min(block.cols, cell.col + max(1, cell.col_span))):
                grid[r][c] = cell.text
    return grid


def layout_text(layout: PageLayout) -> str:
    """Плоский текст страницы: блоки через пустую строку, строки таблиц «a | b | c»."""
    parts: list[str] = []
    for block in layout.blocks:
        if block.kind == "table":
            lines = []
            for row in range(block.rows):
                anchors = sorted((c for c in block.cells if c.row == row), key=lambda c: c.col)
                if anchors:
                    lines.append(" | ".join(" ".join(c.text.split("\n")) for c in anchors))
            text = "\n".join(lines)
        else:
            text = block.text
        if text.strip():
            parts.append(text)
    return "\n\n".join(parts)


def transform_layout(layout: PageLayout, text_fn, cell_fn) -> PageLayout:
    """Новый PageLayout с подменённым текстом и очищенными regions.

    ``text_fn(block) -> str`` вызывается для каждого блока кроме таблиц,
    ``cell_fn(block, table_index, cell) -> str`` для каждого якоря таблицы
    (``table_index`` — номер таблицы на странице с нуля); порядок обхода —
    порядок блоков и ячеек.  Исключения не перехватываются.
    """
    out: list[LayoutBlock] = []
    table_index = 0
    for block in layout.blocks:
        if block.kind == "table":
            cells = tuple(
                replace(cell, text=cell_fn(block, table_index, cell), regions=())
                for cell in block.cells
            )
            out.append(replace(block, cells=cells, regions=()))
            table_index += 1
        else:
            out.append(replace(block, text=text_fn(block), regions=()))
    return replace(layout, blocks=tuple(out))


_BULLET_CHARS = "•·●▪◦‣-–—*"


def _strip_bullet(text: str, marker: str) -> str:
    stripped = text.lstrip()
    if marker and stripped.startswith(marker):
        return stripped[len(marker):].lstrip()
    if stripped and stripped[0] in _BULLET_CHARS:
        return stripped[1:].lstrip()
    return stripped


def _write_cell(cell, text: str, bold: bool) -> None:
    lines = text.split("\n")
    for i, line in enumerate(lines):
        paragraph = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
        if line:
            run = paragraph.add_run(line)
            if bold:
                run.bold = True


def _add_table(doc, block: LayoutBlock) -> None:
    if block.rows <= 0 or block.cols <= 0:
        return
    body = doc.element.body
    children = [c for c in body if not c.tag.endswith("}sectPr")]
    if children and children[-1].tag.endswith("}tbl"):
        doc.add_paragraph()  # иначе Word сольёт две таблицы подряд
    table = doc.add_table(rows=block.rows, cols=block.cols)
    if not block.borderless:
        table.style = "Table Grid"
    for cell in block.cells:
        rs, cs = max(1, cell.row_span), max(1, cell.col_span)
        if rs > 1 or cs > 1:
            table.cell(cell.row, cell.col).merge(table.cell(cell.row + rs - 1, cell.col + cs - 1))
    for cell in block.cells:
        _write_cell(table.cell(cell.row, cell.col), cell.text, cell.is_header)


def add_layout_to_docx(doc, layout: PageLayout) -> None:
    """§9.1: записать страницу в python-docx ``doc``.  Исключения не перехватываются."""
    for block in layout.blocks:
        kind = block.kind
        if kind == "heading":
            doc.add_heading(block.text, level=max(1, min(3, block.level or 1)))
        elif kind == "caption":
            doc.add_paragraph(block.text, style="Caption")
        elif kind == "list_item":
            if block.ordered:
                doc.add_paragraph(block.text, style="List Paragraph")
            else:
                doc.add_paragraph(_strip_bullet(block.text, block.marker), style="List Bullet")
        elif kind == "table":
            _add_table(doc, block)
        else:
            doc.add_paragraph(block.text)
