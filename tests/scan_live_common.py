# -*- coding: utf-8 -*-
"""Общая часть живых тестов структуры скана (запуск только на машине владельца)."""

from __future__ import annotations

import os
from pathlib import Path

import backend_api
from docx import Document

from tests.pdf_layout_fixtures import STRUCTURED_GRID, make_scan_pdf
from tests.test_folder_pipeline import _backend


def live_ocr_disabled() -> bool:
    return (
        os.environ.get("GITHUB_ACTIONS") == "true"
        or os.environ.get("DOCXDODYR_SMOKE_SKIP_OCR") == "1"
    )


def scan_of(tmp_path: Path, maker, name: str, skew_deg: float = 0.0) -> Path:
    src = maker(tmp_path / f"{name}-src.pdf")
    return make_scan_pdf(src, tmp_path / f"{name}-scan.pdf", dpi=150, skew_deg=skew_deg)


def ocr_layouts(scan: Path, backend: str):
    import pdf_convert

    details = pdf_convert.ocr_pdf_to_result(str(scan), preferred_backend=backend, with_layout=True)
    return details


def first_layout(details):
    import scan_structure

    layouts = scan_structure.assign_heading_levels([p.layout for p in details.pages])
    return layouts[0]


def tables_of(layout):
    return [b for b in layout.blocks if b.kind == "table"]


def anchor_text(block, row, col):
    for c in block.cells:
        if c.row <= row < c.row + c.row_span and c.col <= col < c.col + c.col_span:
            return c.text
    return ""


def end_to_end(monkeypatch, tmp_path: Path, details, formats=("docx", "md")):
    """Подаёт результат OCR в process_single_file с поддельным Pullenti."""
    scan = tmp_path / "input.pdf"
    import fitz

    pdf = fitz.open()
    pdf.new_page().insert_text((30, 40), "scan")
    pdf.save(scan)
    pdf.close()
    monkeypatch.setattr(
        backend_api, "pdf_to_text_auto_detailed",
        lambda *a, **kw: (details.text, "ocr", details),
    )
    api = _backend()
    api.save_docx = True
    api.save_markdown = "md" in formats
    api.save_text = False
    api.save_pdf = False
    out = tmp_path / "out"
    mapping, seen = {}, {}
    count = api.process_single_file(
        scan, set(), set(), batch_mapping=mapping, batch_entity_seen=seen,
        defer_decoder=False, output_dir=out,
    )
    docx_path = sorted(p for p in out.glob("*.docx") if ".audit" not in p.name)[0]
    decoder = next(p for p in sorted(out.glob("*.json"))
                   if ".audit" not in p.name and ".provenance" not in p.name)
    return count, mapping, out, docx_path, decoder


def check_structured_end_to_end(monkeypatch, tmp_path: Path, details):
    from document_restorer import restore_document

    count, mapping, out, docx_path, decoder = end_to_end(monkeypatch, tmp_path, details)
    doc = Document(docx_path)
    assert doc.tables, "в .docx нет таблицы Word"
    table = doc.tables[0]
    assert max(len(r.cells) for r in table.rows) >= 4
    styles = {p.style.name for p in doc.paragraphs}
    assert styles & {"Heading 1", "Heading 2"}, styles
    body = "\n".join(c.text for r in table.rows for c in r.cells)
    assert "Петров Петр Петрович" not in body
    assert "[ФИО_" in body
    assert count >= 1
    restored = Document(restore_document(docx_path, decoder, tmp_path / "restored.docx"))
    rbody = "\n".join(c.text for r in restored.tables[0].rows for c in r.cells)
    assert "Петров Петр Петрович" in rbody and "[ФИО_" not in rbody
    md = sorted(out.glob("*.md"))
    assert md and "| --- " in md[0].read_text(encoding="utf-8").replace("|---", "| --- ")
    merged = sum(1 for r in table.rows for c in r.cells)  # python-docx повторяет объединённые
    return doc, table, merged


def structured_checks(layout):
    tables = tables_of(layout)
    assert tables, "таблица не определена"
    t = max(tables, key=lambda b: b.rows * b.cols)
    assert (t.rows, t.cols) == STRUCTURED_GRID, (t.rows, t.cols)
    return t
