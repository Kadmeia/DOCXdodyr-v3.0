# -*- coding: utf-8 -*-
"""add_layout_to_docx: стили, таблицы с объединениями, списки."""

from docx import Document
from docx.oxml.ns import qn

import scan_structure as ss


def _merged_table():
    cells = (
        ss.LayoutCell(0, 0, 2, 1, "Участник", is_header=True),
        ss.LayoutCell(0, 1, 1, 2, "Реквизиты", is_header=True),
        ss.LayoutCell(0, 3, 2, 1, "Сумма", is_header=True),
        ss.LayoutCell(1, 1, text="Паспорт", is_header=True),
        ss.LayoutCell(1, 2, text="Телефон", is_header=True),
        ss.LayoutCell(2, 0, text="Иванов\nИван"),
        ss.LayoutCell(2, 1, text="4510"),
        ss.LayoutCell(2, 2, text="+7"),
        ss.LayoutCell(2, 3, text="100"),
        ss.LayoutCell(3, 0, 1, 3, "Итого"),
        ss.LayoutCell(3, 3, text="100"),
    )
    return ss.LayoutBlock(kind="table", rows=4, cols=4, cells=cells)


def _build(blocks):
    doc = Document()
    ss.add_layout_to_docx(doc, ss.PageLayout(tuple(blocks), "geometry"))
    return doc


def test_styles_of_text_blocks():
    doc = _build([
        ss.LayoutBlock(kind="heading", text="Один", level=1),
        ss.LayoutBlock(kind="heading", text="Два", level=2),
        ss.LayoutBlock(kind="heading", text="Три", level=7),
        ss.LayoutBlock(kind="heading", text="Ноль", level=0),
        ss.LayoutBlock(kind="paragraph", text="Обычный"),
        ss.LayoutBlock(kind="caption", text="Подпись"),
        ss.LayoutBlock(kind="footnote", text="Сноска"),
    ])
    styles = [(p.style.name, p.text) for p in doc.paragraphs]
    assert styles == [
        ("Heading 1", "Один"), ("Heading 2", "Два"), ("Heading 3", "Три"), ("Heading 1", "Ноль"),
        ("Normal", "Обычный"), ("Caption", "Подпись"), ("Normal", "Сноска"),
    ]


def test_bullet_marker_stripped_numbered_kept():
    doc = _build([
        ss.LayoutBlock(kind="list_item", text="• Первый", marker="•"),
        ss.LayoutBlock(kind="list_item", text="- Второй", marker="-"),
        ss.LayoutBlock(kind="list_item", text="2. Второй пункт", marker="2.", ordered=True),
        ss.LayoutBlock(kind="list_item", text="б) Буква", marker="б)", ordered=True),
    ])
    got = [(p.style.name, p.text) for p in doc.paragraphs]
    assert got == [
        ("List Bullet", "Первый"), ("List Bullet", "Второй"),
        ("List Paragraph", "2. Второй пункт"), ("List Paragraph", "б) Буква"),
    ]


def test_table_merged_header_and_total_row():
    doc = _build([_merged_table()])
    assert len(doc.tables) == 1
    table = doc.tables[0]
    assert table.style.name == "Table Grid"
    assert len(table.columns) == 4 and len(table.rows) == 4
    tcs = table._tbl.xpath(".//w:tc")
    spans = [tc.tcPr.find(qn("w:gridSpan")) for tc in tcs if tc.tcPr is not None]
    assert any(s is not None and s.get(qn("w:val")) == "2" for s in spans)
    assert any(s is not None and s.get(qn("w:val")) == "3" for s in spans)
    vmerge = table._tbl.xpath(".//w:vMerge")
    assert len(vmerge) >= 4  # две вертикальные группы: якорь и продолжение у каждой
    assert any(v.get(qn("w:val")) == "restart" for v in vmerge)
    # текст объединённой ячейки один раз
    all_text = [p.text for tc in tcs for p in tc.xpath("./w:p") for p in [type("P", (), {"text": "".join(t.text or "" for t in p.xpath(".//w:t"))})()]]
    assert all_text.count("Участник") == 1
    assert all_text.count("Реквизиты") == 1
    assert all_text.count("Итого") == 1


def test_cell_newline_makes_paragraphs_and_header_bold():
    doc = _build([_merged_table()])
    table = doc.tables[0]
    cell = table.cell(2, 0)
    assert [p.text for p in cell.paragraphs] == ["Иванов", "Иван"]
    head = table.cell(0, 1)
    assert head.paragraphs[0].runs[0].bold is True
    assert table.cell(2, 1).paragraphs[0].runs[0].bold in (None, False)


def test_two_tables_in_a_row_separated_by_empty_paragraph():
    t = ss.LayoutBlock(kind="table", rows=1, cols=1, cells=(ss.LayoutCell(0, 0, text="x"),))
    doc = _build([t, t])
    assert len(doc.tables) == 2
    body = [c.tag for c in doc.element.body if not c.tag.endswith("sectPr")]
    assert body == [qn("w:tbl"), qn("w:p"), qn("w:tbl")]


def test_borderless_table_has_no_grid_style():
    t = ss.LayoutBlock(kind="table", rows=1, cols=2, borderless=True,
                       cells=(ss.LayoutCell(0, 0, text="a"), ss.LayoutCell(0, 1, text="b")))
    doc = _build([t])
    assert doc.tables[0].style.name != "Table Grid"
    assert doc.tables[0].cell(0, 1).text == "b"


def test_table_after_paragraph_and_paragraph_after_table_order():
    t = ss.LayoutBlock(kind="table", rows=1, cols=1, cells=(ss.LayoutCell(0, 0, text="x"),))
    doc = _build([ss.LayoutBlock(kind="paragraph", text="до"), t,
                  ss.LayoutBlock(kind="paragraph", text="после")])
    tags = [c.tag for c in doc.element.body if not c.tag.endswith("sectPr")]
    assert tags == [qn("w:p"), qn("w:tbl"), qn("w:p")]
