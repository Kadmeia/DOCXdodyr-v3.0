# -*- coding: utf-8 -*-
"""Разбор разметки Indra (scan_indra) на поддельных объектах страницы."""
import importlib.util
from types import SimpleNamespace

import pytest

import scan_structure
from ocr_backend import OCRTextRegion, normalize_ocr_line, upright_box

needs_numpy = pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="numpy is not installed")

WU, HU = 1000, 1400


def _build(blocks_spec, rotation=0, markdown="", size=(WU, HU)):
    """blocks_spec: [(label, [тексты строк], (x0, y0, x1, y1) в upright-пикселях)].

    Возвращает (page, regions, line_to_region, size).  Каждая строка получает
    свой бокс внутри бокса блока; регионы лежат в сохранённых координатах.
    """
    wu, hu = size
    lines, regions, l2r, blocks = [], [], [], []
    for label, texts, (x0, y0, x1, y1) in blocks_spec:
        n = max(len(texts), 1)
        step = (y1 - y0) / n
        for k, text in enumerate(texts):
            box = (x0, y0 + k * step, x1, y0 + (k + 1) * step - 1)
            lines.append(SimpleNamespace(text=text, box=box, conf=0.9))
            norm = (box[0] / wu, box[1] / hu, box[2] / wu, box[3] / hu)
            stored = upright_box(norm, (360 - rotation) % 360)
            clean = normalize_ocr_line(text)
            if clean:
                l2r.append(len(regions))
                regions.append(OCRTextRegion(clean, bbox=stored, rotation=rotation))
            else:
                l2r.append(None)
        blocks.append({"label": label, "bbox": [x0, y0, x1, y1], "text": "\n".join(texts)})
    page = SimpleNamespace(lines=lines, blocks=blocks, markdown=markdown, rotation=rotation)
    return page, regions, l2r, (wu, hu)


def _layout(spec, **kw):
    gray = kw.pop("gray", None)
    page, regions, l2r, size = _build(spec, **kw)
    return scan_structure.layout_from_indra(page, regions, l2r, size, gray=gray), regions


def _kinds(layout):
    return [b.kind for b in layout.blocks]


TABLE_HTML = (
    "<table><tr><th>ФИО</th><th>Паспорт</th></tr>"
    "<tr><td>Иванов Пётр Сергеевич</td><td>4510 123451</td></tr></table>"
)
TABLE_LINES = ["Список получателей", "ФИО", "Паспорт", "Иванов Пётр Сергеевич", "4510 123451"]


# ---------------------------------------------------------------- 1. блоки

def test_blocks_to_layout_all_labels():
    spec = [
        ("Page-Header", ["Колонтитул вверху"], (100, 20, 600, 50)),
        ("Section-Header", ["ДОГОВОР ПОСТАВКИ"], (300, 100, 700, 140)),
        ("Text", ["Первая строка абзаца", "вторая строка абзаца"], (100, 200, 900, 260)),
        ("List-Group", ["• первый пункт", "1. второй пункт", "продолжение второго"], (100, 300, 900, 390)),
        ("Caption", ["Рисунок 1. Схема"], (100, 400, 500, 430)),
        ("Picture", [], (100, 440, 500, 600)),
        ("Form", ["Поле один: ____", "Поле два: ____"], (100, 620, 900, 680)),
        ("Footnote", ["1 Примечание"], (100, 700, 500, 730)),
        ("Page-Footer", ["Страница 1"], (400, 1350, 600, 1380)),
    ]
    layout, regions = _layout(spec)
    assert layout.source == "indra"
    assert _kinds(layout) == [
        "footnote", "heading", "paragraph", "list_item", "list_item", "caption",
        "paragraph", "paragraph", "footnote", "footnote",
    ]
    texts = [b.text for b in layout.blocks]
    assert texts[2] == "Первая строка абзаца вторая строка абзаца"
    assert texts[3] == "• первый пункт"
    assert texts[4] == "1. второй пункт продолжение второго"
    assert layout.blocks[3].marker == "•" and not layout.blocks[3].ordered
    assert layout.blocks[4].marker == "1." and layout.blocks[4].ordered
    assert texts[6:8] == ["Поле один: ____", "Поле два: ____"]
    # bbox блока: нормализованный upright
    h = layout.blocks[1]
    assert h.bbox == pytest.approx((300 / WU, 100 / HU, 700 / WU, 140 / HU))
    # регионы блока — исходные объекты
    assert layout.blocks[2].regions == tuple(regions[2:4])
    # все тексты блоков — подстроки... регионы блока входят в текст блока
    for block in layout.blocks:
        for region in block.regions:
            assert region.text in block.text


def test_heading_size_ratio_and_centered():
    spec = [
        ("Section-Header", ["ЗАГОЛОВОК"], (350, 100, 650, 160)),
        ("Text", ["обычный текст абзаца"], (100, 200, 900, 230)),
        ("Text", ["ещё текст абзаца"], (100, 240, 900, 270)),
    ]
    layout, _ = _layout(spec)
    head = layout.blocks[0]
    assert head.size_ratio == pytest.approx(2.0, rel=0.05)
    assert head.centered is True


def test_unknown_label_is_text():
    layout, _ = _layout([("Strange-Label", ["что-то"], (100, 100, 400, 130))])
    assert _kinds(layout) == ["paragraph"]


def test_single_marker_line_joins_next():
    layout, _ = _layout([("List-Group", ["1.", "текст пункта", "2.", "второй"], (100, 100, 900, 220))])
    assert [b.text for b in layout.blocks] == ["1. текст пункта", "2. второй"]


# ---------------------------------------------------------------- 2. HTML

def test_parse_colspan_rowspan():
    html = (
        "<table><tr><th rowspan=\"2\">Участник</th><th colspan=\"2\">Реквизиты</th></tr>"
        "<tr><th>Паспорт</th><th>Телефон</th></tr>"
        "<tr><td colspan=\"3\">Итого</td></tr></table>"
    )
    rows, cols, cells = scan_structure.parse_html_table(html)
    assert (rows, cols) == (3, 3)
    by_text = {c.text: c for c in cells}
    assert (by_text["Участник"].row, by_text["Участник"].col, by_text["Участник"].row_span) == (0, 0, 2)
    assert (by_text["Реквизиты"].col, by_text["Реквизиты"].col_span) == (1, 2)
    assert (by_text["Паспорт"].row, by_text["Паспорт"].col) == (1, 1)
    assert (by_text["Телефон"].row, by_text["Телефон"].col) == (1, 2)
    assert by_text["Итого"].col_span == 3 and by_text["Итого"].row == 2
    assert by_text["Участник"].is_header and not by_text["Итого"].is_header


def test_parse_empty_cells_entities_and_tags():
    html = "<table><tr><td>A &amp; B</td><td></td></tr><tr><td><b>x</b>  <i>y</i></td><td>z</td></tr></table>"
    rows, cols, cells = scan_structure.parse_html_table(html)
    assert (rows, cols) == (2, 2)
    assert [c.text for c in cells] == ["A & B", "", "x y", "z"]


def test_parse_wide_row_defines_cols():
    html = "<table><tr><td>a</td></tr><tr><td>b</td><td>c</td><td>d</td></tr></table>"
    rows, cols, cells = scan_structure.parse_html_table(html)
    assert (rows, cols) == (2, 3)
    assert len(cells) == 4


def test_parse_invalid_values_default_to_one():
    html = "<table><tr><td colspan=\"zz\">a</td><td rowspan=\"99\">b</td></tr></table>"
    rows, cols, cells = scan_structure.parse_html_table(html)
    assert (rows, cols) == (1, 2)
    assert all(c.row_span == 1 and c.col_span == 1 for c in cells)


def test_parse_errors():
    assert scan_structure.parse_html_table("<table></table>") is None
    assert scan_structure.parse_html_table("просто текст") is None
    big = "<table>" + "<tr>" + "<td>x</td>" * 100 + "</tr>" * 1 + ("<tr>" + "<td>x</td>" * 100 + "</tr>") * 50 + "</table>"
    assert scan_structure.parse_html_table(big) is None


def test_parse_overlap_gives_none():
    # rowspan из первой строки занимает (1, 1); colspan=2 во второй строке
    # начинается в (1, 0) и накрывает ту же позицию: такую сетку не строим.
    html = (
        "<table><tr><td>a</td><td rowspan='2'>b</td></tr>"
        "<tr><td colspan='2'>c</td></tr></table>"
    )
    assert scan_structure.parse_html_table(html) is None


# ---------------------------------------------------------------- 3. сопоставление

def _table_spec(lines=None, label="Table"):
    return [
        ("Text", ["Текст до таблицы"], (100, 100, 900, 130)),
        (label, lines or TABLE_LINES, (100, 200, 900, 400)),
        ("Text", ["Текст после таблицы"], (100, 500, 900, 530)),
    ]


def test_table_from_html_with_tail_and_regions():
    layout, regions = _layout(_table_spec(), markdown="текст\n" + TABLE_HTML)
    assert _kinds(layout) == ["paragraph", "paragraph", "table", "paragraph"]
    assert layout.blocks[1].text == "Список получателей"  # хвост — абзац перед таблицей
    table = layout.blocks[2]
    assert (table.rows, table.cols) == (2, 2)
    assert table.borderless is True
    assert [c.text for c in table.cells] == ["ФИО", "Паспорт", "Иванов Пётр Сергеевич", "4510 123451"]
    assert [c.is_header for c in table.cells] == [True, True, False, False]
    # регионы ячеек: точные подстроки, исходные объекты
    for cell in table.cells:
        assert len(cell.regions) == 1
        assert cell.regions[0].text == cell.text
        assert cell.bbox is not None
    assert table.cells[2].regions[0] is regions[4]
    assert table.bbox == pytest.approx((100 / WU, 200 / HU, 900 / WU, 400 / HU))


def test_single_line_table_block_does_not_consume_html():
    spec = [
        ("Table", ["Одинокая строка"], (100, 100, 900, 130)),
        ("Table", TABLE_LINES, (100, 200, 900, 400)),
    ]
    layout, _ = _layout(spec, markdown=TABLE_HTML)
    assert _kinds(layout) == ["paragraph", "paragraph", "table"]
    assert layout.blocks[0].text == "Одинокая строка"
    assert layout.blocks[2].cells[0].text == "ФИО"


def test_table_count_mismatch_goes_line_by_line():
    spec = [("Table", TABLE_LINES, (100, 200, 900, 400)), ("Table", ["a1", "b2"], (100, 500, 900, 560))]
    layout, _ = _layout(spec, markdown=TABLE_HTML)
    assert _kinds(layout) == ["paragraph"] * 7
    assert [b.text for b in layout.blocks][:2] == ["Список получателей", "ФИО"]


def test_table_without_markdown_goes_line_by_line():
    layout, _ = _layout([("Table", TABLE_LINES, (100, 200, 900, 400))], markdown="")
    assert _kinds(layout) == ["paragraph"] * 5


def test_balance_violation_goes_line_by_line():
    # строка «ФИО Паспорт» не входит в одну ячейку: попадает в хвост, а её
    # символы уже учтены в ячейках — баланс нарушен
    lines = ["Список получателей", "ФИО Паспорт", "Иванов Пётр Сергеевич", "4510 123451"]
    layout, _ = _layout([("Table", lines, (100, 200, 900, 400))], markdown=TABLE_HTML)
    assert _kinds(layout) == ["paragraph"] * 4
    assert [b.text for b in layout.blocks] == lines


def test_table_cell_key_matching_short_region():
    html = "<table><tr><td>1</td><td>12</td></tr><tr><td>Итого</td><td>5</td></tr></table>"
    lines = ["1", "12", "Итого", "5"]
    layout, _ = _layout([("Table", lines, (100, 200, 900, 400))], markdown=html)
    table = layout.blocks[0]
    assert table.kind == "table"
    assert [len(c.regions) for c in table.cells] == [1, 1, 1, 1]
    assert [c.regions[0].text for c in table.cells] == lines


# ---------------------------------------------------------------- 4. повёрнутые страницы

@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_page_coordinates(rotation):
    wu, hu = WU, HU
    layout, regions = _layout(
        _table_spec(), markdown=TABLE_HTML, rotation=rotation, size=(wu, hu)
    )
    table = layout.blocks[2]
    assert table.kind == "table"
    assert table.bbox == pytest.approx((100 / wu, 200 / hu, 900 / wu, 400 / hu))
    cell = table.cells[2]  # «Иванов Пётр Сергеевич»
    region = cell.regions[0]
    assert region.rotation == rotation
    # сохранённые координаты региона — обратный перевод upright-бокса
    upright = upright_box(region.bbox, rotation)
    inverse = upright_box(upright, (360 - rotation) % 360)
    assert inverse == pytest.approx(region.bbox)
    assert cell.bbox == pytest.approx(upright)
    # бокс ячейки лежит внутри бокса таблицы (upright)
    eps = 1e-9
    assert table.bbox[0] - eps <= cell.bbox[0] and cell.bbox[2] <= table.bbox[2] + eps
    assert table.bbox[1] - eps <= cell.bbox[1] and cell.bbox[3] <= table.bbox[3] + eps


# ---------------------------------------------------------------- 5. нормализация

def test_cell_text_is_normalized():
    raw = "е-тail sidorov@ехаmple.invalid"  # кириллические е, х, а
    assert raw != normalize_ocr_line(raw)
    html = f"<table><tr><td>{raw}</td><td>x</td></tr></table>"
    rows, cols, cells = scan_structure.parse_html_table(html)
    assert cells[0].text == normalize_ocr_line(raw)
    assert "sidorov@example.invalid" in cells[0].text


# ---------------------------------------------------------------- 6д. растр без линий

@needs_numpy
def test_raster_without_rules_uses_html():
    import numpy as np

    gray = np.full((HU, WU), 255, dtype=np.uint8)
    layout, _ = _layout(_table_spec(), markdown=TABLE_HTML, gray=gray)
    table = layout.blocks[2]
    assert table.kind == "table" and table.borderless is True
    assert [c.text for c in table.cells][2] == "Иванов Пётр Сергеевич"


@needs_numpy
def test_raster_extension_failure_falls_back(monkeypatch):
    import numpy as np
    import scan_indra

    monkeypatch.setattr(scan_indra, "_table_from_raster", lambda *a, **k: None)
    gray = np.full((HU, WU), 255, dtype=np.uint8)
    layout, _ = _layout(_table_spec(), markdown=TABLE_HTML, gray=gray)
    assert layout.blocks[2].kind == "table"


# ---------------------------------------------------------------- 7. несогласованность

def test_lines_not_covered_returns_none():
    page, regions, l2r, size = _build(_table_spec(), markdown=TABLE_HTML)
    page.lines = page.lines[:-1]
    assert scan_structure.layout_from_indra(page, regions, l2r[:-1], size) is None


def test_raw_text_mismatch_returns_none():
    page, regions, l2r, size = _build([("Text", ["строка один", "строка два"], (100, 100, 900, 160))])
    page.blocks[0]["text"] = "строка два\nстрока один"
    assert scan_structure.layout_from_indra(page, regions, l2r, size) is None


def test_empty_blocks_returns_none():
    page, regions, l2r, size = _build([("Text", ["строка"], (100, 100, 900, 160))])
    page.blocks = []
    assert scan_structure.layout_from_indra(page, regions, l2r, size) is None
    page.blocks = None
    assert scan_structure.layout_from_indra(page, regions, l2r, size) is None


def test_blocks_compare_raw_not_normalized_text():
    # сырой текст с двойным пробелом: блок строится из нормализованных регионов,
    # проверка идёт по сырым line.text
    layout, _ = _layout([("Text", ["слово   два"], (100, 100, 900, 130))])
    assert layout.blocks[0].text == "слово два"


def test_empty_line_without_region_is_skipped():
    layout, _ = _layout([("Text", ["строка", "   ", "ещё"], (100, 100, 900, 190))])
    assert layout.blocks[0].text == "строка ещё"


# ---------------------------------------------------------------- 6. растр и HTML (§6.5)

R_XS = [100, 300, 500, 700]
R_YS = [200, 260, 320, 380]
R_ROWS = [
    ["Имя", "Паспорт", "Город"],
    ["Иванов Пётр", "4510 123451", "Москва"],
    ["Орлова Анна", "4611 654321", "Казань"],
]
CHAR = 12
WORD_GAP = 16


def _cell_words(r, c, texts):
    """Границы слов ячейки (r, c) по x: слова идут от левого края ячейки + 10."""
    x = R_XS[c] + 10
    spans = []
    for token in texts[r][c].split():
        spans.append((x, x + CHAR * len(token)))
        x += CHAR * len(token) + WORD_GAP
    return spans


def _raster_case(texts=None, mode="cell", solid=False):
    """Растр 3×3 с линиями и таблица Indra по нему.

    mode: ``cell`` — регион на ячейку; ``words`` — регион на строку с боксами
    слов; ``line`` — регион на строку, боксы слов равны боксу строки.
    ``solid`` — слова строки данных нарисованы сплошными прямоугольниками.
    """
    import numpy as np
    from PIL import ImageDraw

    from tests import scan_synth as ss

    texts = texts or R_ROWS
    img = ss.new_page((WU, HU))
    cells = [(r, c, 1, 1) for r in range(3) for c in range(3)]
    ss.draw_grid(cells, R_XS, R_YS, size=(WU, HU), image=img)
    draw = ImageDraw.Draw(img)
    lines, regions, l2r = [], [], []
    for r in range(3):
        y0, y1 = R_YS[r] + 18, R_YS[r] + 42
        parts = []
        for c in range(3):
            for token, (a, b) in zip(texts[r][c].split(), _cell_words(r, c, texts)):
                parts.append((token, a, b))
                if solid and r > 0:
                    draw.rectangle([round(a), y0 + 3, round(b), y1 - 3], fill=0)
                else:
                    ss.draw_text(img, (a, y0, b, y1), token)
        if mode == "cell":
            groups = []
            for c in range(3):
                spans = _cell_words(r, c, texts)
                groups.append((texts[r][c], spans[0][0], spans[-1][1]))
        else:
            groups = [(" ".join(p[0] for p in parts), parts[0][1], parts[-1][2])]
        for text, a, b in groups:
            box = (a, y0, b, y1)
            if mode == "words":
                spans = [(pa, pb) for _t, pa, pb in parts]
                reg = ss.region(text, box, size=(WU, HU), words=spans)
            else:
                reg = ss.region(text, box, size=(WU, HU), words="line")
            lines.append(SimpleNamespace(text=text, box=box, conf=0.9))
            l2r.append(len(regions))
            regions.append(reg)
    bbox = [R_XS[0] - 10, R_YS[0] - 10, R_XS[-1] + 10, R_YS[-1] + 10]
    page = SimpleNamespace(
        lines=lines, rotation=0, markdown="",
        blocks=[{"label": "Table", "bbox": bbox, "text": "\n".join(ln.text for ln in lines)}],
    )
    return page, regions, l2r, np.array(img)


def _html_same(texts):
    rows = []
    for r, row in enumerate(texts):
        tag = "th" if r == 0 else "td"
        rows.append("<tr>" + "".join(f"<{tag}>{t}</{tag}>" for t in row) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"


def _html_other(texts):
    head = " ".join(texts[0])
    rows = [f'<tr><th colspan="3">{head}</th></tr>']
    for row in texts[1:]:
        rows.append("<tr>" + "".join(f"<td>{t}</td>" for t in row) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"


def _run(page, regions, l2r, gray, html):
    page.markdown = html
    return scan_structure.layout_from_indra(page, regions, l2r, (WU, HU), gray=gray)


def _table(layout):
    tables = [b for b in layout.blocks if b.kind == "table"]
    assert len(tables) == 1
    return tables[0]


@needs_numpy
def test_raster_same_shape_takes_texts_from_html():
    # в регионе опечатка («Казаиь»): текст ячейки берётся из HTML, рамка — из растра
    typo = [list(r) for r in R_ROWS]
    typo[2][2] = "Казаиь"
    page, regions, l2r, gray = _raster_case(typo, mode="cell")
    table = _table(_run(page, regions, l2r, gray, _html_same(R_ROWS)))
    assert (table.rows, table.cols) == (3, 3)
    assert table.borderless is False
    assert [c.text for c in table.cells] == [t for row in R_ROWS for t in row]
    assert [c.is_header for c in table.cells] == [True] * 3 + [False] * 6
    cell = table.cells[4]
    assert cell.bbox == pytest.approx((300 / WU, 260 / HU, 500 / WU, 320 / HU), abs=0.01)
    assert table.bbox == pytest.approx((100 / WU, 200 / HU, 700 / WU, 380 / HU), abs=0.01)
    assert all(len(c.regions) == 1 for c in table.cells)


@needs_numpy
def test_raster_same_shape_row_lines_without_ink_gaps():
    # строки OCR идут через все ячейки, деление по чернилам невозможно:
    # тексты ячеек всё равно из HTML, регионы ячеек не заполняются
    page, regions, l2r, gray = _raster_case(mode="line", solid=True)
    table = _table(_run(page, regions, l2r, gray, _html_same(R_ROWS)))
    assert [c.text for c in table.cells][3:6] == ["Иванов Пётр", "4510 123451", "Москва"]
    assert table.borderless is False
    assert table.cells[4].bbox == pytest.approx((300 / WU, 260 / HU, 500 / WU, 320 / HU), abs=0.01)


@needs_numpy
def test_raster_other_shape_uses_geometry_with_word_boxes():
    page, regions, l2r, gray = _raster_case(mode="words")
    table = _table(_run(page, regions, l2r, gray, _html_other(R_ROWS)))
    assert (table.rows, table.cols) == (3, 3)  # форма растра, а не HTML
    assert [c.text for c in table.cells] == [t for row in R_ROWS for t in row]
    assert table.borderless is False
    assert table.cells[4].regions and table.cells[4].regions[0].text == "4510 123451"


@needs_numpy
def test_raster_other_shape_splits_row_lines_by_ink():
    page, regions, l2r, gray = _raster_case(mode="line")
    table = _table(_run(page, regions, l2r, gray, _html_other(R_ROWS)))
    assert (table.rows, table.cols) == (3, 3)
    assert [c.text for c in table.cells] == [t for row in R_ROWS for t in row]
    assert table.cells[3].regions[0].text == "Иванов Пётр"
    # координаты ревью обрезаны по ячейке
    assert table.cells[3].regions[0].bbox[2] <= 300 / WU + 0.01


@needs_numpy
def test_raster_ink_split_failure_falls_back_to_html():
    # первая строка одним регионом через три ячейки, чернила сплошные: деление
    # невозможно; HTML другой формы прошёл сопоставление -> берётся он
    import numpy as np
    from PIL import Image, ImageDraw

    page, regions, l2r, gray = _raster_case(mode="cell")
    head = "Имя Паспорт Город"
    img = Image.fromarray(gray)
    y0, y1 = R_YS[0] + 18, R_YS[0] + 42
    ImageDraw.Draw(img).rectangle([R_XS[0] + 2, y0 - 4, R_XS[1] + 40, y1 + 4], fill=255)
    ImageDraw.Draw(img).rectangle([R_XS[0] + 10, y0 + 3, R_XS[2] + 120, y1 - 3], fill=0)
    gray = np.array(img)
    from tests import scan_synth as ss

    row_box = (R_XS[0] + 10, y0, R_XS[2] + 120, y1)
    row_reg = ss.region(head, row_box, size=(WU, HU), words="line")
    regions = [row_reg] + regions[3:]
    page.lines = [SimpleNamespace(text=head, box=row_box, conf=0.9)] + page.lines[3:]
    page.blocks[0]["text"] = "\n".join(ln.text for ln in page.lines)
    l2r = list(range(len(regions)))
    table = _table(_run(page, regions, l2r, gray, _html_other(R_ROWS)))
    assert (table.rows, table.cols) == (3, 3)  # форма HTML: 3 строки, первая colspan=3
    assert table.cells[0].col_span == 3 and table.cells[0].text == "Имя Паспорт Город"
    assert table.borderless is False


@needs_numpy
def test_raster_same_shape_html_misplaced_words_prefers_measured_geometry():
    # HTML той же формы, но слова строки данных попали в соседние ячейки;
    # деление по чернилам удалось для всех строк -> верна геометрия
    page, regions, l2r, gray = _raster_case(mode="line")
    wrong = [list(r) for r in R_ROWS]
    wrong[1] = ["Иванов", "Пётр 4510 123451", "Москва"]
    table = _table(_run(page, regions, l2r, gray, _html_same(wrong)))
    assert [c.text for c in table.cells][3:6] == ["Иванов Пётр", "4510 123451", "Москва"]


def test_picture_block_with_text_is_kept_as_paragraph():
    # Текст внутри Picture (печать, подпись на бланке) не должен пропадать
    # молча: он уходит в абзац и проходит обезличивание вместе с остальным.
    spec = [
        ("Text", ["Текст страницы"], (100, 100, 900, 130)),
        ("Picture", ["Иванов Пётр Сергеевич"], (100, 200, 500, 300)),
        ("Picture", [], (100, 320, 500, 400)),
    ]
    layout, regions = _layout(spec)
    assert _kinds(layout) == ["paragraph", "paragraph"]
    assert layout.blocks[1].text == "Иванов Пётр Сергеевич"
    assert scan_structure.layout_matches_regions(layout, regions)
