"""PDF из DOCX (рендерер для результатов сканов): порядок блоков и таблицы."""
import fitz
from docx import Document

from pdf_convert import convert_docx_text_to_pdf


def _lines(pdf_path):
    with fitz.open(pdf_path) as pdf:
        text = "\n".join(page.get_text() for page in pdf).replace("\xa0", " ")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def test_table_is_rendered_between_paragraphs_and_merged_cell_once(tmp_path):
    doc = Document()
    doc.add_paragraph("Перед таблицей")
    t = doc.add_table(rows=2, cols=3)
    t.cell(0, 0).merge(t.cell(0, 1))
    t.cell(0, 0).text = "Объединённая"
    t.cell(0, 2).text = "Конец"
    t.cell(1, 0).text = "а1"
    t.cell(1, 1).text = "б1"
    t.cell(1, 2).text = "в1"
    doc.add_paragraph("После таблицы")
    src = tmp_path / "in.docx"
    out = tmp_path / "out.pdf"
    doc.save(src)

    convert_docx_text_to_pdf(src, out)
    lines = _lines(out)
    before = lines.index("Перед таблицей")
    after = lines.index("После таблицы")
    middle = lines[before + 1:after]
    assert any("Объединённая" in ln for ln in middle)
    assert any("а1" in ln and "в1" in ln for ln in middle)
    assert sum("Объединённая" in ln for ln in lines) == 1
