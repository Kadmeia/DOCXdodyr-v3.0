"""Проверка синтетических PDF-фикстур структуры."""
import importlib.util

import fitz
import pytest

from tests.pdf_layout_fixtures import (
    STRUCTURED_GRID,
    STRUCTURED_TABLE,
    STRUCTURED_TEXT,
    make_scan_pdf,
    make_structured_pdf,
)

needs_pil = pytest.mark.skipif(importlib.util.find_spec("PIL") is None, reason="нужен Pillow")


def test_structured_table_constant_is_consistent():
    rows, cols = STRUCTURED_GRID
    covered = set()
    for row, col, row_span, col_span, text in STRUCTURED_TABLE:
        assert text and row_span >= 1 and col_span >= 1
        assert row + row_span <= rows and col + col_span <= cols
        for r in range(row, row + row_span):
            for c in range(col, col + col_span):
                assert (r, c) not in covered, (r, c)
                covered.add((r, c))
    assert len(covered) == rows * cols
    assert any(rs == 2 for _r, _c, rs, _cs, _t in STRUCTURED_TABLE)
    assert any(cs == 4 for _r, _c, _rs, cs, _t in STRUCTURED_TABLE)


def test_structured_pdf_text_is_extractable(tmp_path):
    path = make_structured_pdf(tmp_path / "s.pdf")
    with fitz.open(path) as pdf:
        assert len(pdf) == 1
        text = pdf[0].get_text().replace("\xa0", " ")
    for _r, _c, _rs, _cs, cell in STRUCTURED_TABLE:
        assert cell in text, cell
    assert text.count("Петров Петр Петрович") == 1
    assert text.count("4510 12345N") == 3
    assert STRUCTURED_TEXT["title"] in text
    assert text.count("•") == 3
    for item in STRUCTURED_TEXT["numbered"] + [STRUCTURED_TEXT["subheading"], STRUCTURED_TEXT["after_table"]]:
        assert item in text, item
    for signature in STRUCTURED_TEXT["signatures"]:
        assert signature in text


@needs_pil
def test_scan_pdf_skew_changes_the_raster(tmp_path):
    src = make_structured_pdf(tmp_path / "s.pdf")
    flat = make_scan_pdf(src, tmp_path / "flat.pdf", dpi=72)
    again = make_scan_pdf(src, tmp_path / "again.pdf", dpi=72)
    tilted = make_scan_pdf(src, tmp_path / "tilted.pdf", dpi=72, skew_deg=1.5)

    def pixels(path):
        with fitz.open(path) as pdf:
            return pdf[0].get_pixmap(dpi=72).samples

    assert pixels(flat) == pixels(again)
    assert pixels(flat) != pixels(tilted)
