# -*- coding: utf-8 -*-
"""Модель разметки скана: уровни заголовков, полнота, сетка, текст, подмена."""

from dataclasses import replace

import pytest

import scan_structure as ss
from ocr_backend import OCRTextRegion


def _heading(text, ratio, centered=False):
    return ss.LayoutBlock(kind="heading", text=text, size_ratio=ratio, centered=centered)


def _region(text, box=(0.1, 0.1, 0.5, 0.15)):
    return OCRTextRegion(text=text, page=1, bbox=box)


def _table():
    cells = (
        ss.LayoutCell(0, 0, 1, 2, "Шапка", is_header=True),
        ss.LayoutCell(1, 0, 1, 1, "а"),
        ss.LayoutCell(1, 1, 2, 1, "б"),
        ss.LayoutCell(2, 0, 1, 1, "в"),
    )
    return ss.LayoutBlock(kind="table", rows=3, cols=2, cells=cells)


# ---- assign_heading_levels ----

def test_levels_centered_larger_is_one_left_same_size_is_two():
    page = ss.PageLayout(
        (_heading("ДОГОВОР", 1.4, True), _heading("1. Перечень", 1.4, False)), "geometry"
    )
    out = ss.assign_heading_levels([page])
    assert [b.level for b in out[0].blocks] == [1, 2]


def test_levels_consistent_across_pages_and_none_kept():
    p1 = ss.PageLayout((_heading("ДОГОВОР", 1.4, True), _heading("1. Раздел", 1.4)), "geometry")
    p2 = ss.PageLayout((_heading("2. Раздел", 1.4),), "geometry")
    out = ss.assign_heading_levels([p1, None, p2])
    assert out[1] is None
    assert out[2].blocks[0].level == 2
    assert out[0].blocks[1].level == 2


def test_levels_size_clusters_and_cap_three():
    blocks = tuple(
        _heading(f"h{i}", r) for i, r in enumerate((2.0, 1.6, 1.3, 1.0))
    )
    out = ss.assign_heading_levels([ss.PageLayout(blocks, "geometry")])
    assert [b.level for b in out[0].blocks] == [1, 2, 3, 3]


def test_levels_single_heading_is_level_one_and_close_ratios_share_cluster():
    out = ss.assign_heading_levels([ss.PageLayout((_heading("A", 1.3),), "indra")])
    assert out[0].blocks[0].level == 1
    pair = ss.PageLayout((_heading("A", 1.40), _heading("B", 1.35)), "indra")
    assert [b.level for b in ss.assign_heading_levels([pair])[0].blocks] == [1, 1]


def test_levels_other_blocks_untouched():
    para = ss.LayoutBlock(kind="paragraph", text="текст")
    out = ss.assign_heading_levels([ss.PageLayout((para, _heading("A", 1.3)), "geometry")])
    assert out[0].blocks[0] == para


# ---- layout_matches_regions ----

def test_matches_true_for_whole_layout():
    layout = ss.PageLayout(
        (
            ss.LayoutBlock(kind="paragraph", text="Иванов Иван 123"),
            ss.LayoutBlock(kind="table", rows=1, cols=2, cells=(
                ss.LayoutCell(0, 0, text="Ячейка один"), ss.LayoutCell(0, 1, text="два 45"),
            )),
        ),
        "geometry",
    )
    regions = [_region("Иванов Иван 123"), _region("Ячейка один | два 45", (0.1, 0.5, 0.6, 0.55))]
    assert ss.layout_matches_regions(layout, regions)


def test_matches_false_when_block_dropped():
    regions = [
        _region("Первый абзац достаточно длинный текст"),
        _region("Второй абзац тоже длинный текст", (0.1, 0.3, 0.6, 0.35)),
    ]
    layout = ss.PageLayout((ss.LayoutBlock(kind="paragraph", text="Первый абзац достаточно длинный текст"),), "geometry")
    assert not ss.layout_matches_regions(layout, regions)


def test_matches_ignores_duplicate_regions_and_garbage_chars():
    a = _region("Договор поставки номер 5")
    dup = _region("Договор поставки", (0.1, 0.1, 0.4, 0.15))
    layout = ss.PageLayout((ss.LayoutBlock(kind="paragraph", text="Договор поставки номер 5."),), "geometry")
    assert ss.layout_matches_regions(layout, [a, dup])


# ---- layout_grid / layout_text ----

def test_grid_repeats_anchor_over_span():
    grid = ss.layout_grid(_table())
    assert grid == [["Шапка", "Шапка"], ["а", "б"], ["в", "б"]]


def test_text_paragraphs_and_table_without_duplicates():
    layout = ss.PageLayout(
        (
            ss.LayoutBlock(kind="heading", text="Заголовок", level=1),
            ss.LayoutBlock(kind="paragraph", text="Абзац"),
            _table(),
        ),
        "geometry",
    )
    assert ss.layout_text(layout) == "Заголовок\n\nАбзац\n\nШапка\nа | б\nв"


def test_text_cell_newline_flattened_and_empty_blocks_skipped():
    block = ss.LayoutBlock(kind="table", rows=1, cols=2, cells=(
        ss.LayoutCell(0, 0, text="a\nb"), ss.LayoutCell(0, 1, text="c")))
    layout = ss.PageLayout((ss.LayoutBlock(kind="paragraph", text=""), block), "geometry")
    assert ss.layout_text(layout) == "a b | c"


# ---- transform_layout ----

def test_transform_calls_in_order_and_clears_regions():
    reg = _region("x")
    table = replace(_table(), cells=tuple(replace(c, regions=(reg,)) for c in _table().cells))
    layout = ss.PageLayout(
        (
            ss.LayoutBlock(kind="paragraph", text="p1", regions=(reg,)),
            table,
            ss.LayoutBlock(kind="table", rows=1, cols=1, cells=(ss.LayoutCell(0, 0, text="z"),)),
            ss.LayoutBlock(kind="heading", text="h", level=2),
        ),
        "indra",
        rotation=90,
    )
    calls = []

    def text_fn(block):
        calls.append(("t", block.text))
        return block.text.upper()

    def cell_fn(block, table_index, cell):
        calls.append(("c", table_index, cell.row, cell.col))
        return cell.text + "!"

    out = ss.transform_layout(layout, text_fn, cell_fn)
    assert calls == [
        ("t", "p1"), ("c", 0, 0, 0), ("c", 0, 1, 0), ("c", 0, 1, 1), ("c", 0, 2, 0),
        ("c", 1, 0, 0), ("t", "h"),
    ]
    assert out.source == "indra" and out.rotation == 90
    assert out.blocks[0].text == "P1" and out.blocks[0].regions == ()
    assert out.blocks[1].cells[0].text == "Шапка!" and out.blocks[1].cells[0].regions == ()
    assert out.blocks[1].cells[0].col_span == 2
    assert out.blocks[3].level == 2
    # исходник не изменён
    assert layout.blocks[0].text == "p1" and layout.blocks[0].regions == (reg,)


def test_transform_propagates_exceptions():
    layout = ss.PageLayout((ss.LayoutBlock(kind="paragraph", text="p"),), "geometry")

    def boom(block):
        raise RuntimeError("fail")

    with pytest.raises(RuntimeError):
        ss.transform_layout(layout, boom, lambda b, i, c: c.text)
