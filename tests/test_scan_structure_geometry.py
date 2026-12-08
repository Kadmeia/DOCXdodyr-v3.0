# -*- coding: utf-8 -*-
"""Геометрический анализ страницы скана: линии, таблицы, абзацы, заголовки, списки.

Все данные синтетические: растр рисуется PIL, регионы создаются вручную.
Тесты с растром требуют numpy (на Ubuntu CI его нет); остальное идёт везде.
"""

import importlib.util
import math
import time

import pytest
from PIL import Image

import scan_geometry
import scan_structure
from ocr_backend import OCRTextRegion, upright_box
from scan_structure import LayoutCell

from tests.scan_synth import (
    GRID_ANCHORS, GRID_XS, GRID_YS, PAGE, draw_grid, draw_text, draw_words, erase, new_page,
    region, skew_image, stored_gray,
)

needs_numpy = pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="numpy is not installed")

TH = 27  # высота строки основного текста, px
CW = 12.0  # шаг символа, px


# ---------------------------------------------------------------- помощники

def _gray(img):
    import numpy as np

    return np.array(img.convert("L"))


class Scene:
    """Страница: растр + регионы; строки основного текста рисуются блоками."""

    def __init__(self, size=PAGE, bg=255):
        self.size = size
        self.img = new_page(size, bg)
        self.regs = []

    def line(self, text, y, x0=115, cw=CW, h=TH, bold=False, words="proportional", draw=True,
             skew=0.0, rotation=0):
        box = (x0, y, x0 + cw * len(text), y + h)
        if draw:
            draw_text(self.img, box, text, bold=bold)
        reg = region(text, box, self.size, words=words, skew=skew, rotation=rotation)
        self.regs.append(reg)
        return reg

    def centered(self, text, y, h=TH, cw=CW, bold=False):
        width = cw * len(text)
        return self.line(text, y, x0=(self.size[0] - width) / 2, cw=cw, h=h, bold=bold)

    def analyze(self, raster=True):
        gray = _gray(self.img) if raster else None
        return scan_geometry.analyze_page_layout_impl(self.regs, gray)


def _text(seed: str, n: int) -> str:
    """Текст ровно из n символов из слов seed (без хвостового пробела)."""
    words = seed.split()
    out = ""
    i = 0
    while len(out) < n:
        out += (" " if out else "") + words[i % len(words)]
        i += 1
    out = out[:n].rstrip()
    while len(out) < n:
        out += "я"
    return out


SEED = "Поставщик обязуется передать товар Покупателю в согласованные сроки и в полном объёме"


def _blocks(layout, kind=None):
    return [b for b in layout.blocks if kind is None or b.kind == kind]


def _substr_ok(block):
    return all(r.text in block.text for r in block.regions)


def _cells_map(block):
    return {(c.row, c.col): c for c in block.cells}


def _grid_scene(with_text=True, skew=0.0, size=PAGE):
    """Таблица 5×4 с объединениями (+ подписи в ячейках) и абзац над ней."""
    img = new_page(size)
    draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS, image=img)
    regs = []
    texts = {}
    if with_text:
        for (r, c, rs, cs) in GRID_ANCHORS:
            x0, x1 = GRID_XS[c] + 12, GRID_XS[c + cs] - 12
            y0 = GRID_YS[r] + 14
            text = f"Яч{r}{c} Аб{r}"
            width = min(CW * len(text), x1 - x0)
            box = (x0, y0, x0 + width, y0 + TH)
            draw_text(img, box, text)
            regs.append(region(text, box, size, skew=skew))
            texts[(r, c)] = text
    return img, regs, texts


# ---------------------------------------------------------------- 1. линии

@needs_numpy
def test_find_rules_grid_with_spans():
    img = draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS)
    rules = scan_geometry.find_rules(_gray(img), 16)
    assert len(rules.h) == 6
    assert len(rules.v) == 5
    ys = sorted(round(y) for y, _a, _b in rules.h)
    assert all(abs(a - b) <= 2 for a, b in zip(sorted(set(ys)), GRID_YS))


@needs_numpy
def test_find_rules_blank_page_has_no_lines():
    rules = scan_geometry.find_rules(_gray(new_page()), 16)
    assert rules.h == [] and rules.v == []


@needs_numpy
def test_find_rules_text_line_gives_no_rules():
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for i in range(30):
        page.insert_text((60, 80 + i * 24), "Supplier shall deliver the goods in time and in full volume 12345", fontsize=11)
    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False, colorspace=fitz.csGRAY)
    import numpy as np

    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    rules = scan_geometry.find_rules(gray, 20)
    assert rules.h == [] and rules.v == []


@needs_numpy
def test_find_rules_double_frame_collapses_in_grid():
    xs, ys = [100, 400, 700, 1000], [200, 300, 400, 500]
    cells = [(r, c, 1, 1) for r in range(3) for c in range(3)]
    img = draw_grid(cells, xs, ys)
    draw_grid(cells, [x + 6 for x in xs], [y + 6 for y in ys], image=img)
    rules = scan_geometry.find_rules(_gray(img), 16)
    grids = scan_geometry.find_table_grids(rules, 16, PAGE)
    assert len(grids) == 1
    assert (grids[0].rows, grids[0].cols) == (3, 3)
    assert len(grids[0].cells) == 9


@needs_numpy
def test_find_rules_gray_paper():
    img = new_page(bg=200)
    draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS, image=img, ink=60)
    draw_text(img, (120, 215, 400, 242), "Серая бумага и текст", ink=60)
    rules = scan_geometry.find_rules(_gray(img), 16)
    assert (len(rules.h), len(rules.v)) == (6, 5)


@needs_numpy
def test_find_rules_large_raster_scaled_back():
    big = (2400, 3400)
    xs, ys = [200, 800, 1400, 2000], [400, 700, 1000, 1300]
    cells = [(r, c, 1, 1) for r in range(3) for c in range(3)]
    img = draw_grid(cells, xs, ys, size=big, width=4)
    prep = scan_geometry.prepare_page(_gray(img), 0)
    assert prep.scale == 2 and (prep.width, prep.height) == big
    rules = scan_geometry.find_rules(prep.gray, 32, scale=prep.scale)
    levels = sorted({round(y / 10) for y, _a, _b in rules.h})
    assert levels == sorted({round(y / 10) for y in ys})


# ---------------------------------------------------------------- 2. сетка

@needs_numpy
def test_grid_cells_and_spans():
    img = draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS)
    rules = scan_geometry.find_rules(_gray(img), 16)
    grids = scan_geometry.find_table_grids(rules, 16, PAGE)
    assert len(grids) == 1
    got = {(c.row, c.col, c.row_span, c.col_span) for c in grids[0].cells}
    assert got == set(GRID_ANCHORS)
    assert len(grids[0].cells) == 14


@needs_numpy
def test_grid_from_rules_for_bbox():
    img = draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS)
    draw_grid([(0, 0, 1, 1), (0, 1, 1, 1)], [100, 300, 500], [900, 1000], image=img)
    rules = scan_geometry.find_rules(_gray(img), 16)
    grid = scan_geometry.grid_from_rules(rules, (90, 190, 1010, 550), 16)
    assert grid is not None and len(grid.cells) == 14
    other = scan_geometry.grid_from_rules(rules, (90, 890, 510, 1010), 16)
    assert other is not None and len(other.cells) == 2


@needs_numpy
def test_ragged_frame_decomposes_into_single_cells():
    xs, ys = [100, 400, 700, 1000], [200, 300, 400, 500]
    cells = [(r, c, 1, 1) for r in range(3) for c in range(3)]
    img = draw_grid(cells, xs, ys)
    # стёрты стены (0,0)|(0,1) и (0,1)|(1,1): группа L-образная, не прямоугольник
    erase(img, (xs[1] - 6, ys[0] + 10, xs[1] + 6, ys[1] - 10))
    erase(img, (xs[1] + 30, ys[1] - 6, xs[2] - 30, ys[1] + 6))
    rules = scan_geometry.find_rules(_gray(img), 16)
    grids = scan_geometry.find_table_grids(rules, 16, PAGE)
    assert len(grids) == 1
    assert len(grids[0].cells) == 9
    assert all(c.row_span == 1 and c.col_span == 1 for c in grids[0].cells)


@needs_numpy
def test_single_frame_is_not_table():
    img = draw_grid([(0, 0, 1, 1)], [100, 1000], [200, 900])
    rules = scan_geometry.find_rules(_gray(img), 16)
    assert scan_geometry.find_table_grids(rules, 16, PAGE) == []


# ------------------------------------------------ 3. слова по ячейкам и артефакты

def _two_col_scene(skew=0.0):
    """Таблица 3 строки × 4 столбца без объединений, wall x = 300, 520, 760."""
    cells = [(r, c, 1, 1) for r in range(3) for c in range(4)]
    sc = Scene()
    draw_grid(cells, GRID_XS, [200, 270, 340, 410], image=sc.img)
    return sc


def _cell_texts(layout):
    tables = _blocks(layout, "table")
    assert len(tables) == 1
    return tables[0], {(c.row, c.col): c.text for c in tables[0].cells}


@needs_numpy
def test_glued_region_is_split_by_wall_and_artifacts_removed():
    sc = _two_col_scene()
    sc.line("№", 220, x0=130, cw=14, h=TH)
    sc.line("ФИО", 220, x0=330)
    sc.line("Паспорт", 220, x0=550)
    sc.line("Телефон", 220, x0=790)
    # склеенная строка через стену x=520: «Иванов Пётр Сергеевич|| |4510 123453»
    text = "Иванов Пётр Сергеевич||"
    sc.line("1", 290, x0=130, cw=14)
    sc.line(text, 290, x0=330, cw=10.0)
    sc.line("|4510 123453", 290, x0=535)
    sc.line("|+7 (900) 123-45-61", 290, x0=775, cw=11.0)
    layout = sc.analyze()
    table, cells = _cell_texts(layout)
    assert cells[(1, 0)] == "1"
    assert cells[(1, 1)] == "Иванов Пётр Сергеевич"
    assert cells[(1, 2)] == "4510 123453"
    assert cells[(1, 3)] == "+7 (900) 123-45-61"
    assert all(_substr_ok_cell(c) for c in table.cells)


def _substr_ok_cell(cell):
    return all(r.text in cell.text for r in cell.regions)


@needs_numpy
def test_one_region_across_wall_is_divided_by_tokens_centres():
    sc = _two_col_scene()
    # «Иванов Пётр Сергеевич 4510 123453» одной строкой через стену x=520
    text = "Иванов Пётр Сергеевич 4510 123453"
    box_x0 = 330
    cw = (530 - box_x0) / len("Иванов Пётр Сергеевич ")
    sc.line(text, 290, x0=box_x0, cw=cw)
    layout = sc.analyze()
    table, cells = _cell_texts(layout)
    assert cells[(1, 1)] == "Иванов Пётр Сергеевич"
    assert cells[(1, 2)] == "4510 123453"
    frag = [r.text for c in table.cells for r in c.regions]
    assert "Иванов Пётр Сергеевич" in frag and "4510 123453" in frag


@needs_numpy
def test_line_artifact_letter_dropped_next_to_wall_but_digit_one_kept():
    sc = _two_col_scene()
    sc.line("1", 220, x0=120, cw=14)
    sc.line("Товар", 220, x0=330)
    sc.line("l", 220, x0=300 - 2, cw=4, h=TH, draw=False)  # артефакт стены x=300
    sc.line("!", 290, x0=520 - 2, cw=4, h=TH, draw=False)
    layout = sc.analyze()
    _, cells = _cell_texts(layout)
    assert cells[(0, 0)] == "1"
    assert "l" not in cells[(0, 1)].split() and "l" not in cells[(0, 0)].split()
    assert "!" not in " ".join(cells.values())


@needs_numpy
def test_unpaired_bracket_next_to_wall_removed():
    sc = _two_col_scene()
    sc.line("[4510 123453", 220, x0=525)
    sc.line("Заголовок", 220, x0=330)
    layout = sc.analyze()
    _, cells = _cell_texts(layout)
    assert cells[(0, 2)] == "4510 123453"


def _ink_line_scene():
    """Строка таблицы одной строкой OCR через 3 стены; все слова с боксом строки."""
    cells = [(r, c, 1, 1) for r in range(3) for c in range(4)]
    sc = Scene()
    draw_grid(cells, GRID_XS, [200, 270, 340, 410], image=sc.img)
    return sc


@needs_numpy
def test_region_with_line_boxed_words_is_divided_by_ink():
    sc = _ink_line_scene()
    # слова нарисованы в своих ячейках; просветы у стен шире межсловных пробелов
    parts = [("Иванов Пётр", 120, 290), ("4510 123451", 320, 510), ("+7 (900) 123", 540, 750), ("1000 руб.", 780, 990)]
    for txt, a, b in parts:
        draw_text(sc.img, (a, 290, a + (b - a) * 0.8, 317), txt)
    full = " ".join(p[0] for p in parts)
    sc.regs.append(region(full, (120, 290, 990, 317), PAGE, words="line"))
    layout = sc.analyze()
    table, cells = _cell_texts(layout)
    assert cells[(1, 0)] == "Иванов Пётр"
    assert cells[(1, 1)] == "4510 123451"
    assert cells[(1, 2)] == "+7 (900) 123"
    assert cells[(1, 3)] == "1000 руб."
    # координаты ревью — фрагменты, обрезанные по ячейкам
    for c in table.cells:
        if c.row == 1:
            assert len(c.regions) == 1 and c.regions[0].text == c.text
    assert table.cells[0].text == ""


@needs_numpy
def test_ink_split_rejected_when_gaps_indistinguishable():
    cells = [(0, 0, 1, 1), (0, 1, 1, 1)]
    sc = Scene()
    draw_grid(cells, [100, 500, 900], [200, 300], image=sc.img)
    # три токена и одна стена: нужен один пробел, но все просветы 10 px
    from PIL import ImageDraw

    d = ImageDraw.Draw(sc.img)
    for a, b in ((130, 190), (200, 260), (270, 330), (560, 620)):
        d.rectangle([a, 230, b - 1, 260], fill=0)
    # внутри просветы 10 px; у стены просвет большой, но он за срезаемой полосой
    sc.regs.append(region("aa bb cc", (130, 225, 620, 265), PAGE, words="line"))
    layout = sc.analyze()
    table, cells_text = _cell_texts(layout)
    assert cells_text[(0, 0)] == "" or cells_text[(0, 1)] == ""
    joined = " ".join(c.text for c in table.cells)
    assert joined.split() == ["aa", "bb", "cc"]


@needs_numpy
def test_neighbour_word_boxes_overlap_by_six_pixels():
    sc = _two_col_scene()
    # слова одной строки: боксы заходят на стену x=520 на 6 px; центры решают
    spans = [(330, 440), (434, 500), (514, 600), (594, 700)]
    box = (330, 290, 700, 317)
    sc.regs.append(region("Иванов Пётр 4510 123453", box, PAGE, words=spans))
    draw_words(sc.img, box, spans, "Иванов Пётр 4510 123453")
    layout = sc.analyze()
    _, cells = _cell_texts(layout)
    assert cells[(1, 1)] == "Иванов Пётр"
    assert cells[(1, 2)] == "4510 123453"


@needs_numpy
def test_cell_lines_wrap_and_header_marked():
    sc = _two_col_scene()
    sc.line("Наименование", 210, x0=330)
    sc.line("Количество", 210, x0=550)
    # перенос внутри абзаца ячейки: первая строка у правого края (500 - 1.5·27 = 459.5)
    sc.line("Поставка товаров по", 290, x0=315, cw=(500 - 315) / 19)
    sc.line("договору", 322, x0=315)
    sc.line("Цена 12000", 290, x0=550)
    layout = sc.analyze()
    table, cells = _cell_texts(layout)
    assert cells[(1, 1)] == "Поставка товаров по договору"
    assert cells[(1, 2)] == "Цена 12000"
    header = [c for c in table.cells if c.is_header]
    assert {c.row for c in header} == {0}
    assert not any(c.is_header for c in table.cells if c.row == 2)


@needs_numpy
def test_frame_around_page_and_stamp_do_not_make_table():
    sc = Scene()
    draw_grid([(0, 0, 1, 1)], [80, 1110], [80, 1600], image=sc.img)
    for i in range(6):
        sc.line(_text(SEED, 70), 150 + i * 40, x0=130)
    layout = sc.analyze()
    assert not _blocks(layout, "table")
    assert len(_blocks(layout)) >= 1
    # рамка листа с пристыкованным штампом 3×2
    sc2 = Scene()
    draw_grid([(0, 0, 1, 1)], [80, 1110], [80, 1600], image=sc2.img)
    stamp = [(r, c, 1, 1) for r in range(3) for c in range(2)]
    draw_grid(stamp, [600, 855, 1110], [1450, 1500, 1550, 1600], image=sc2.img)
    for i in range(4):
        sc2.line(_text(SEED, 70), 150 + i * 40, x0=130)
    sc2.line("Лист 1", 1465, x0=620)
    layout2 = sc2.analyze()
    assert not _blocks(layout2, "table")
    assert "Лист 1" in " ".join(b.text for b in layout2.blocks)


# ---------------------------------------------------------------- 5. заголовки

def _contract_scene(raster=True):
    sc = Scene()
    sc.centered("ДОГОВОР ПОСТАВКИ № 1/2026", 120, h=38, cw=17)
    y = 200
    for _ in range(2):
        sc.line(_text(SEED, 78), y)
        y += 30
    sc.line(_text(SEED, 40), y)
    y += 57
    sc.line("1. Перечень получателей", y, h=38, cw=17)
    y += 38 + 30
    for _ in range(2):
        sc.line(_text(SEED, 78), y)
        y += 30
    sc.line(_text(SEED, 33), y)
    y += 57
    sc.line("2. Оплата производится на счёт заказчика в течение пяти дней", y)
    y += 57
    sc.line("Подписи сторон", y, h=38, cw=17)
    return sc


def test_headings_by_size_and_numbered_paragraph_stays_paragraph():
    layout = _contract_scene().analyze(raster=False)
    kinds = [(b.kind, b.text[:20]) for b in layout.blocks]
    heads = _blocks(layout, "heading")
    assert [h.text for h in heads] == ["ДОГОВОР ПОСТАВКИ № 1/2026", "1. Перечень получателей", "Подписи сторон"]
    assert heads[0].centered and not heads[1].centered
    assert heads[0].size_ratio == pytest.approx(38 / 27, rel=0.1)
    pay = [b for b in layout.blocks if b.text.startswith("2. Оплата")]
    assert pay and pay[0].kind == "paragraph", kinds
    assert all(_substr_ok(b) for b in layout.blocks)
    assert layout.source == "geometry"


def test_heading_levels_center_first_and_consistent_between_pages():
    first = _contract_scene().analyze(raster=False)
    sc2 = Scene()
    sc2.line("1. Перечень получателей", 120, h=38, cw=17)
    for i in range(3):
        sc2.line(_text(SEED, 78), 200 + i * 30)
    second = sc2.analyze(raster=False)
    out = scan_structure.assign_heading_levels([first, second])
    levels1 = [b.level for b in out[0].blocks if b.kind == "heading"]
    levels2 = [b.level for b in out[1].blocks if b.kind == "heading"]
    assert levels1 == [1, 2, 2]
    assert levels2 == [2]


@needs_numpy
def test_bold_caps_and_bold_numbered_lines_are_headings():
    sc = Scene()
    y = 150
    for _ in range(3):
        sc.line(_text(SEED, 78), y)
        y += 30
    y += 30
    sc.line("ПРЕДМЕТ ДОГОВОРА", y, bold=True)
    y += 57
    for _ in range(2):
        sc.line(_text(SEED, 78), y)
        y += 30
    y += 30
    sc.line("1.1 Условия поставки товара", y, bold=True)
    y += 57
    sc.line("Жирная строка обычного текста без нумерации", y, bold=True)
    y += 57
    sc.line("Обычная строка текста", y)
    layout = sc.analyze()
    heads = [h.text for h in _blocks(layout, "heading")]
    assert heads == ["ПРЕДМЕТ ДОГОВОРА", "1.1 Условия поставки товара"]
    assert any(b.kind == "paragraph" and b.text.startswith("Жирная строка") for b in layout.blocks)


# ---------------------------------------------------------------- 6. списки

def test_bullet_list_and_ordered_list():
    sc = Scene()
    for i in range(3):
        sc.line(_text(SEED, 78), 100 + i * 30)
    y = 100 + 3 * 30 + 30
    for t in ("• Поставка товара в срок", "• Упаковка по стандарту", "• Доставка до склада"):
        sc.line(t, y)
        y += 30
    y += 30
    for t in ("1. Первый пункт перечня", "2. Второй пункт перечня"):
        sc.line(t, y)
        y += 30
    layout = sc.analyze(raster=False)
    items = _blocks(layout, "list_item")
    assert [i.text for i in items[:3]] == ["• Поставка товара в срок", "• Упаковка по стандарту", "• Доставка до склада"]
    assert all(not i.ordered and i.marker == "•" for i in items[:3])
    assert [i.text for i in items[3:]] == ["1. Первый пункт перечня", "2. Второй пункт перечня"]
    assert all(i.ordered for i in items[3:]) and items[3].marker == "1."
    assert all(_substr_ok(b) for b in layout.blocks)


def test_single_numbered_paragraph_and_lonely_dash_marker():
    sc = Scene()
    for i in range(3):
        sc.line(_text(SEED, 78), 100 + i * 30)
    sc.line("2. Оплата производится в течение пяти банковских дней", 100 + 3 * 30 + 57)
    y = 100 + 3 * 30 + 57 + 57
    sc.line("-", y, cw=12)
    sc.line("Поставка осуществляется силами Поставщика", y + 45)
    layout = sc.analyze(raster=False)
    pay = [b for b in layout.blocks if b.text.startswith("2. Оплата")]
    assert pay[0].kind == "paragraph"
    dash = [b for b in layout.blocks if b.kind == "list_item"]
    assert len(dash) == 1 and dash[0].text == "- Поставка осуществляется силами Поставщика"
    assert dash[0].marker == "-"


# ---------------------------------------------------------------- 7. абзацы и порядок

def test_paragraphs_gap_red_line_and_period_rules():
    sc = Scene()
    y = 100
    # абзац 1: три строки, перенос склеен пробелом
    for n in (78, 78, 40):
        sc.line(_text(SEED, n), y)
        y += 30
    y += 30  # зазор -> новый абзац
    # абзац 2: две строки, затем красная строка без зазора
    sc.line(_text(SEED, 78), y)
    y += 30
    sc.line(_text(SEED, 74), y, x0=115 + 48)
    y += 30
    sc.line(_text(SEED, 78), y, x0=115)
    y += 30
    # короткая строка с точкой и следующая с заглавной без зазора
    sc.line("Конец предложения номер один.", y)
    y += 30
    sc.line("Новое предложение начинается здесь", y)
    layout = sc.analyze(raster=False)
    paras = _blocks(layout, "paragraph")
    texts = [p.text for p in paras]
    assert texts[0] == " ".join([_text(SEED, 78), _text(SEED, 78), _text(SEED, 40)])
    assert texts[1] == _text(SEED, 78)
    assert texts[2] == " ".join([_text(SEED, 74), _text(SEED, 78), "Конец предложения номер один."])
    assert texts[3] == "Новое предложение начинается здесь"
    assert all(_substr_ok(p) for p in paras)


def test_reading_order_of_shuffled_regions():
    sc = Scene()
    for i in range(6):
        sc.line(f"Абзац номер {i + 1} текста страницы скана", 100 + i * 90)
    sc.regs = sc.regs[3:] + sc.regs[:3]  # recover_missed_lines дописывает строки в конец
    layout = sc.analyze(raster=False)
    texts = [b.text for b in layout.blocks]
    assert texts == [f"Абзац номер {i + 1} текста страницы скана" for i in range(6)]


def test_signatures_without_frames_are_separate_paragraphs():
    sc = Scene()
    rows = [("Поставщик", "Покупатель"), ("ООО Ромашка", "Сидоров Николай"), ("Директор", "паспорт 4510"),
            ("_____ / И.А. Петров /", "_____ / Н.В. Сидоров /")]
    y = 300
    for left, right in rows:
        sc.line(left, y, x0=115)
        sc.line(right, y, x0=700)
        y += 30
    sc.line("г. Москва", y + 60, x0=115)
    sc.line("01 декабря 2026 г.", y + 60, x0=850)
    sc.line("Следующая строка после даты", y + 90)
    layout = sc.analyze(raster=False)
    assert not _blocks(layout, "table")
    texts = [b.text for b in layout.blocks]
    assert texts[:4] == [f"{a} {b}" for a, b in rows]
    assert texts[4] == "г. Москва 01 декабря 2026 г."
    assert texts[5] == "Следующая строка после даты"


# ------------------------------------------------ 10. дубли, геометрия, поворот

def test_duplicates_and_regions_without_geometry():
    sc = Scene()
    sc.line("Единственная строка страницы", 100)
    sc.regs.append(sc.regs[0])  # досъём recover_missed_lines
    sc.regs.append(region("строка страницы", (115 + CW * 13, 100, 115 + CW * 28, 127), PAGE))
    layout = sc.analyze(raster=False)
    assert [b.text for b in layout.blocks] == ["Единственная строка страницы"]
    flat = [OCRTextRegion(text="Строка без геометрии"), OCRTextRegion(text="Ещё строка")]
    assert scan_geometry.analyze_page_layout_impl(flat, None) is None
    assert scan_geometry.analyze_page_layout_impl([], None) is None


@needs_numpy
def test_rotated_page_gives_same_layout_with_stored_regions():
    import numpy as np

    def build(rotation):
        sc = Scene()
        sc.regs = []
        draw_grid(GRID_ANCHORS, GRID_XS, GRID_YS, image=sc.img)
        img = sc.img
        regs = []
        for (r, c, rs, cs) in GRID_ANCHORS:
            text = f"Яч{r}{c}"
            box = (GRID_XS[c] + 12, GRID_YS[r] + 14, GRID_XS[c] + 12 + CW * len(text), GRID_YS[r] + 14 + TH)
            draw_text(img, box, text)
            regs.append(region(text, box, PAGE, rotation=rotation))
        for i, t in enumerate(("Первая строка абзаца под таблицей", "Вторая строка того же абзаца")):
            box = (115, 700 + i * 30, 115 + CW * len(t), 727 + i * 30)
            draw_text(img, box, t)
            regs.append(region(t, box, PAGE, rotation=rotation))
        gray = np.array(img)
        return regs, stored_gray(gray, rotation) if rotation else gray

    regs0, g0 = build(0)
    regs90, g90 = build(90)
    base = scan_geometry.analyze_page_layout_impl(regs0, g0)
    turned = scan_geometry.analyze_page_layout_impl(regs90, g90)
    assert base is not None and turned is not None
    assert turned.rotation == 90 and base.rotation == 0
    assert [b.kind for b in turned.blocks] == [b.kind for b in base.blocks]
    t0, t1 = _blocks(base, "table")[0], _blocks(turned, "table")[0]
    assert {(c.row, c.col, c.row_span, c.col_span, c.text) for c in t1.cells} == \
        {(c.row, c.col, c.row_span, c.col_span, c.text) for c in t0.cells}
    assert all(abs(a - b) < 1e-3 for a, b in zip(t0.bbox, t1.bbox))
    stored = set(regs90)
    assert all(r in stored for b in turned.blocks for r in b.regions)


# ------------------------------------------------------ 10а. выпрямление

def _table_cells_texts(layout):
    table = _blocks(layout, "table")[0]
    return {(c.row, c.col, c.row_span, c.col_span): c.text for c in table.cells}


@needs_numpy
@pytest.mark.parametrize("deg", [0.7, 1.5, -2.2])
def test_skewed_table_gives_same_grid(deg):
    import numpy as np

    img0, regs0, texts = _grid_scene()
    base = scan_geometry.analyze_page_layout_impl(regs0, np.array(img0))
    img, regs, _ = _grid_scene(skew=deg)
    img = skew_image(img, deg)
    layout = scan_geometry.analyze_page_layout_impl(regs, np.array(img))
    assert layout is not None
    expected = _table_cells_texts(base)
    assert len(expected) == 14
    assert _table_cells_texts(layout) == expected
    # bbox фрагментов — из исходных (невыпрямленных) боксов слов
    originals = {r.bbox for r in regs}
    frags = [r for c in _blocks(layout, "table")[0].cells for r in c.regions]
    assert frags and all(r.bbox in originals for r in frags)


@needs_numpy
@pytest.mark.parametrize("deg", [0.7, 1.5, -2.2])
def test_deskew_angle_and_point_formula_match_pil(deg):
    import numpy as np

    img, _regs, _ = _grid_scene(with_text=False)
    for y in (300, 900, 1400):
        draw_text(img, (120, y, 800, y + TH), _text(SEED, 56))
    gray = np.array(skew_image(img, deg))
    prep = scan_geometry.prepare_page(gray, 0)
    assert math.degrees(prep.angle) == pytest.approx(deg, abs=0.15)
    again = scan_geometry.estimate_skew(prep.gray)
    assert abs(again) <= 0.15
    # тёмная точка: перевод по формуле совпадает с PIL rotate(-a) (допуск 1 px)
    dot = Image.new("L", PAGE, 255)
    dot.putpixel((200, 300), 0)
    turned = np.array(dot.rotate(-math.degrees(prep.angle), resample=Image.NEAREST, fillcolor=255))
    yy, xx = np.nonzero(turned < 128)
    px, py = prep.to_analysis(200, 300)
    assert abs(xx.mean() - px) <= 1.0 and abs(yy.mean() - py) <= 1.0
    bx, by = prep.from_analysis(px, py)
    assert abs(bx - 200) < 1e-6 and abs(by - 300) < 1e-6


@needs_numpy
def test_corrected_height_of_long_skewed_line_and_text_h():
    import numpy as np

    deg = 1.5
    sc = Scene()
    y = 150
    for _ in range(30):
        sc.line(_text(SEED, 78), y)
        y += 40
    img = skew_image(sc.img, deg)
    prep = scan_geometry.prepare_page(np.array(img), 0)
    box = (115, 150, 115 + CW * 78, 150 + TH)
    reg = region(_text(SEED, 78), box, PAGE, skew=deg)
    ub = upright_box(reg.bbox, 0)
    box_px = (ub[0] * PAGE[0], ub[1] * PAGE[1], ub[2] * PAGE[0], ub[3] * PAGE[1])
    raw_h = box_px[3] - box_px[1]
    fixed = prep.box_to_analysis(box_px)
    assert raw_h > TH * 1.4
    assert abs((fixed[3] - fixed[1]) - TH) <= 0.15 * TH


@needs_numpy
def test_skewed_headings_and_text_height_like_unskewed():
    import numpy as np

    def build(deg):
        sc = Scene()
        sc.centered("ДОГОВОР ПОСТАВКИ № 1/2026", 120, h=38, cw=17)
        sc.regs[-1] = region("ДОГОВОР ПОСТАВКИ № 1/2026", ((PAGE[0] - 17 * 25) / 2, 120, (PAGE[0] - 17 * 25) / 2 + 17 * 25, 158), PAGE, skew=deg)
        y = 200
        for _ in range(8):
            sc.line(_text(SEED, 78), y, skew=deg)
            y += 30 if _ % 4 != 3 else 57
        img = skew_image(sc.img, deg) if deg else sc.img
        return scan_geometry.analyze_page_layout_impl(sc.regs, np.array(img))

    base, turned = build(0.0), build(1.5)
    assert [(b.kind, b.text) for b in turned.blocks] == [(b.kind, b.text) for b in base.blocks]
    assert _blocks(turned, "heading")[0].size_ratio == pytest.approx(_blocks(base, "heading")[0].size_ratio, rel=0.15)


@needs_numpy
def test_skew_at_range_edge_gives_no_tables_but_keeps_text():
    import numpy as np

    img, regs, texts = _grid_scene(skew=4.0)
    img = skew_image(img, 4.0)
    layout = scan_geometry.analyze_page_layout_impl(regs, np.array(img))
    assert layout is not None
    assert not _blocks(layout, "table")
    joined = " ".join(b.text for b in layout.blocks)
    for text in texts.values():
        for token in text.split():
            assert token in joined


# ------------------------------------------------------ 10б. нормализация

def test_homoglyph_email_normalised_in_paragraph():
    mail = "sidorov@ехаmple.invalid"
    sc = Scene()
    sc.line("Контакт для связи " + mail, 100)
    layout = sc.analyze(raster=False)
    block = layout.blocks[0]
    assert "sidorov@example.invalid" in block.text
    assert all(r.text in block.text for r in block.regions)


@needs_numpy
def test_homoglyph_email_normalised_in_cell():
    mail = "sidorov@ехаmple.invalid"
    sc = _two_col_scene()
    sc.line(mail, 290, x0=330, cw=9.0)
    sc.line("Почта", 220, x0=330)
    layout = sc.analyze()
    table, cells = _cell_texts(layout)
    assert cells[(1, 1)] == "sidorov@example.invalid"
    assert all(_substr_ok_cell(c) for c in table.cells)


# ---------------------------------------------------------------- 11. время

@needs_numpy
def test_analysis_time_ceiling():
    import numpy as np

    sc = Scene()
    cells = [(r, c, 1, 1) for r in range(5) for c in range(7)]
    xs = [100 + i * 140 for i in range(8)]
    ys = [700 + i * 60 for i in range(6)]
    draw_grid(cells, xs, ys, image=sc.img)
    y = 100
    for i in range(25):
        sc.line(_text(SEED, 78), y)
        y += 30 if i % 5 != 4 else 57
    for r in range(5):
        for c in range(7):
            sc.line(f"Яч{r}{c}", ys[r] + 14, x0=xs[c] + 12)
    assert len(sc.regs) == 60
    gray = np.array(sc.img)
    best = 1e9
    for _ in range(3):
        t = time.perf_counter()
        layout = scan_geometry.analyze_page_layout_impl(sc.regs, gray)
        best = min(best, time.perf_counter() - t)
    assert layout is not None and len(_blocks(layout, "table")) == 1
    assert best < 1.0  # потолок от зависаний; цель ≤ 80 мс проверяется вручную на Mac


# ---------------------------------------------------------------- 12. полнота

@needs_numpy
def test_layout_matches_regions_detects_lost_block_or_cell():
    import dataclasses
    import numpy as np

    img, regs, _ = _grid_scene()
    sc = Scene()
    sc.img = img
    sc.regs = list(regs)
    for i, t in enumerate(("Первая строка абзаца под таблицей", "Вторая строка того же абзаца")):
        sc.line(t, 700 + i * 30)
    sc.line("Отдельный абзац в конце страницы", 800)
    layout = scan_geometry.analyze_page_layout_impl(sc.regs, np.array(sc.img))
    assert scan_structure.layout_matches_regions(layout, sc.regs)
    no_block = dataclasses.replace(layout, blocks=layout.blocks[:-1])
    assert not scan_structure.layout_matches_regions(no_block, sc.regs)
    table = _blocks(layout, "table")[0]
    emptied = tuple(dataclasses.replace(c, text="", regions=()) if c.text else c for c in table.cells)
    broken = dataclasses.replace(layout, blocks=tuple(
        dataclasses.replace(b, cells=emptied) if b is table else b for b in layout.blocks))
    assert not scan_structure.layout_matches_regions(broken, sc.regs)


# ---------------------------------------------------------------- дополнительно

@needs_numpy
def test_underscore_rule_is_not_a_table():
    sc = Scene()
    sc.line("Подпись", 300, x0=115)
    from PIL import ImageDraw

    ImageDraw.Draw(sc.img).rectangle([300, 330, 700, 331], fill=0)  # «________»
    rules = scan_geometry.find_rules(_gray(sc.img), TH)
    assert len(rules.h) == 1 and rules.v == []
    layout = sc.analyze()
    assert not _blocks(layout, "table")


@needs_numpy
def test_large_page_is_pooled_and_table_found():
    big = (2400, 3400)
    cells = [(r, c, 1, 1) for r in range(3) for c in range(3)]
    xs, ys = [200, 800, 1400, 2000], [600, 760, 920, 1080]
    sc = Scene(size=big)
    draw_grid(cells, xs, ys, size=big, image=sc.img, width=4)
    for r in range(3):
        for c in range(3):
            sc.line(f"Ячейка{r}{c}", ys[r] + 40, x0=xs[c] + 30, cw=24.0, h=54)
    for i in range(3):
        sc.line(_text(SEED, 78), 200 + i * 60, x0=230, cw=24.0, h=54)
    layout = sc.analyze()
    table = _blocks(layout, "table")[0]
    assert (table.rows, table.cols) == (3, 3)
    assert {c.text for c in table.cells} == {f"Ячейка{r}{c}" for r in range(3) for c in range(3)}


@needs_numpy
def test_fill_grid_reports_nothing_lost_for_clean_table():
    import numpy as np

    img, regs, texts = _grid_scene()
    gray = np.array(img)
    prep = scan_geometry.prepare_page(gray, 0)
    rules = scan_geometry.find_rules(prep.gray, TH, prep.scale)
    grid = scan_geometry.find_table_grids(rules, TH)[0]
    fill = scan_geometry.fill_grid(grid, regs, prep, TH)
    assert fill.lost == 0 and fill.unsplit == 0
    assert len(fill.used) == len(regs)
    got = {(c.row, c.col): c.text for c in fill.cells}
    assert got == texts | {k: "" for k in got if k not in texts}


def test_header_marking_rules():
    mk = scan_geometry.mark_header_cells
    row = [LayoutCell(0, 0, text="Номер"), LayoutCell(0, 1, text="Сумма")]
    data = [LayoutCell(1, 0, text="1"), LayoutCell(1, 1, text="1000 руб.")]
    out = mk(row + data, 2)
    assert [c.is_header for c in out] == [True, True, False, False]
    assert not any(c.is_header for c in mk(row, 1))  # таблица из одной строки
    numeric = [LayoutCell(0, 0, text="4510 123456"), LayoutCell(0, 1, text="Иванов")]
    assert not any(c.is_header for c in mk(numeric + data, 2))


def test_sideways_text_without_rotation_gives_no_layout():
    # Движок прочёл строки повёрнутой на 90° страницы, но поворот не сообщил
    # (rotation=0): боксы строк вытянуты по вертикали.  Строить по ним таблицы
    # и абзацы нельзя (сетка выходит транспонированной), нужен прежний путь.
    from dataclasses import replace

    sc = Scene()
    for i in range(6):
        sc.line(_text(SEED, 40 + i), 100 + 40 * i, draw=False)
    upright = scan_geometry.analyze_page_layout_impl(sc.regs, None)
    assert upright is not None
    sideways = [replace(region(r.text, (115, 100 + 40 * i, 115 + CW * len(r.text), 127 + 40 * i), PAGE,
                               rotation=90), rotation=0)
                for i, r in enumerate(sc.regs)]
    assert scan_geometry.analyze_page_layout_impl(sideways, None) is None
