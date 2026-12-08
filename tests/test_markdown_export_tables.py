"""Markdown и текст из DOCX: объединённые ячейки и стили списков."""
from docx import Document

from markdown_export import docx_to_markdown, docx_to_text, table_rows_unique


def _merged_doc():
    doc = Document()
    t = doc.add_table(rows=3, cols=3)
    t.cell(0, 0).merge(t.cell(0, 1))
    t.cell(1, 2).merge(t.cell(2, 2))
    t.cell(0, 0).text = "Шапка"
    t.cell(0, 2).text = "Итог"
    t.cell(1, 0).text = "а"
    t.cell(1, 1).text = "б"
    t.cell(1, 2).text = "Склейка"
    t.cell(2, 0).text = "в"
    t.cell(2, 1).text = "г"
    return doc


def test_table_rows_unique_blanks_repeated_cells():
    rows = table_rows_unique(_merged_doc().tables[0])
    assert rows == [["Шапка", "", "Итог"], ["а", "б", "Склейка"], ["в", "г", ""]]


def test_markdown_does_not_duplicate_merged_cells():
    md = docx_to_markdown(_merged_doc())
    lines = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert lines[0] == "| Шапка |  | Итог |"
    assert lines[1] == "| --- | --- | --- |"
    assert md.count("Шапка") == 1 and md.count("Склейка") == 1
    assert all(ln.count("|") == 4 for ln in lines)


def test_text_export_does_not_duplicate_merged_cells():
    text = docx_to_text(_merged_doc())
    assert text.count("Шапка") == 1 and text.count("Склейка") == 1
    assert "Шапка |  | Итог" in text


def test_list_styles():
    doc = Document()
    doc.add_paragraph("пункт маркера", style="List Bullet")
    doc.add_paragraph("2. Второй пункт", style="List Paragraph")
    md = docx_to_markdown(doc)
    assert "- пункт маркера" in md
    assert "2. Второй пункт" in md and "- 2. Второй пункт" not in md


def test_normal_style_keeps_old_heuristics():
    doc = Document()
    doc.add_paragraph("ДОГОВОР ПОСТАВКИ")
    doc.add_paragraph("1. Предмет договора")
    doc.add_paragraph("Обычный текст")
    md = docx_to_markdown(doc)
    assert "## ДОГОВОР ПОСТАВКИ" in md
    assert "- 1. Предмет договора" in md
    assert "Обычный текст\n" in md and "- Обычный текст" not in md
