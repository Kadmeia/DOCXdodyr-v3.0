# -*- coding: utf-8 -*-
"""Missed OCR lines, word-level painting on scans and shaded plaques (synthetic data)."""

from __future__ import annotations

import fitz
import pytest

import ocr_backend as ob
import pdf_layout_redact as plr
from tests.pdf_layout_fixtures import make_contract_pdf
from tests.test_pdf_layout_redact import PLACEHOLDERS, _jobs_for

LINES = [  # Latin: the Base-14 font used to draw them has no Cyrillic glyphs
    "First line of the synthetic supply contract",
    "Second line with the buyer details",
    "Third line with the signatures of parties",
]


def _page_png(with_table: bool = False) -> tuple[bytes, list[tuple[float, float, float, float]]]:
    """Render three text lines; return PNG bytes and each line's normalised bbox."""
    doc = fitz.open()
    page = doc.new_page(width=400, height=300)
    boxes = []
    for i, line in enumerate(LINES):
        y = 60 + i * 60
        page.insert_text((40, y), line, fontname="helv", fontsize=12)
        x1 = 40 + fitz.get_text_length(line, "helv", 12)
        boxes.append((40 / 400, (y - 12) / 300, x1 / 400, (y + 3) / 300))
    if with_table:
        page.draw_rect(fitz.Rect(20, 20, 380, 280), color=(0, 0, 0), width=1.5)
        page.draw_line((200, 20), (200, 280), color=(0, 0, 0), width=1.5)
    png = page.get_pixmap(dpi=144).tobytes("png")
    doc.close()
    return png, boxes


def _region(text, bbox):
    return ob.OCRTextRegion(text, bbox=bbox, confidence=1.0)


def test_recover_missed_lines_reads_uncovered_lines():
    pytest.importorskip("numpy")  # declared for macOS/Windows; core-only Linux degrades
    png, boxes = _page_png()
    calls = []

    def recognize(crop):
        calls.append(crop)
        return [_region(f"line{len(calls)}", (0.05, 0.1, 0.95, 0.9))]

    found = ob.recover_missed_lines(png, [_region(LINES[0], boxes[0])], recognize)
    assert len(calls) == 2  # lines 2 and 3, line 1 is covered
    added = found[1:]
    assert [r.text for r in added] == ["line1", "line2"]
    for region, box in zip(added, boxes[1:]):
        mid = (region.bbox[1] + region.bbox[3]) / 2
        assert box[1] - 0.02 <= mid <= box[3] + 0.02


def test_recover_missed_lines_ignores_table_borders():
    pytest.importorskip("numpy")  # declared for macOS/Windows; core-only Linux degrades
    png, boxes = _page_png(with_table=True)
    calls = []
    regions = [_region(line, box) for line, box in zip(LINES, boxes)]
    found = ob.recover_missed_lines(png, regions, lambda crop: calls.append(crop) or [])
    assert calls == []
    assert found == regions


def test_recover_missed_lines_drops_duplicates_and_survives_errors():
    png, boxes = _page_png()
    regions = [_region(LINES[0], boxes[0])]
    assert ob._mostly_covered((0.1, 0.1, 0.3, 0.12), [_region("x", (0.05, 0.09, 0.25, 0.13))])
    assert not ob._mostly_covered((0.1, 0.1, 0.3, 0.12), [_region("x", (0.25, 0.09, 0.5, 0.13))])

    def broken(crop):
        raise RuntimeError("engine failed")

    assert ob.recover_missed_lines(png, regions, broken) == regions


def test_ocr_line_with_words_maps_tokens():
    words = (("паспорт", (0.1, 0.1, 0.2, 0.12)), ("4510", (0.21, 0.1, 0.26, 0.12)), ("123456,", (0.27, 0.1, 0.35, 0.12)))
    line = plr.ocr_line_with_words(10, 29, "паспорт 4510 123456,", (0.1, 0.1, 0.35, 0.12), words)
    assert [(s, e) for s, e, _ in line.words] == [(10, 17), (18, 22), (23, 30)]
    mismatch = plr.ocr_line_with_words(0, 5, "один два", (0, 0, 1, 1), words)
    assert mismatch.words == ()


def test_scan_rects_paint_only_value_words():
    text = "паспорт 4510 123456, адрес"
    words = (("паспорт", (0.10, 0.1, 0.20, 0.12)), ("4510", (0.21, 0.1, 0.26, 0.12)),
             ("123456,", (0.27, 0.1, 0.35, 0.12)), ("адрес", (0.36, 0.1, 0.45, 0.12)))
    line = plr.ocr_line_with_words(0, len(text), text, (0.10, 0.1, 0.45, 0.12), words)
    start = text.index("4510")
    rep = plr.Replacement(start, start + len("4510 123456"), "[ПАСПОРТ_1]", numeric=True)
    job = plr.PageJob("scan", text, (rep,), "", (line,))
    [(_, [rect])] = plr._scan_rects(job, widen=False)
    assert 0.19 < rect[0] < 0.21 and 0.35 <= rect[2] < 0.36  # "паспорт" and "адрес" stay
    [(_, [wide])] = plr._scan_rects(job, widen=True)
    assert wide == line.bbox


def test_text_page_plaque_covers_whole_removed_value(tmp_path):
    value = "Петрова Ивана Алексеевича"
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        rect = doc[0].search_for(value)[0]
    dst = tmp_path / "out.pdf"
    plr.redact_pdf(src, dst, _jobs_for(src, values=[value]))
    with fitz.open(dst) as doc:
        pix = doc[0].get_pixmap(dpi=144, colorspace=fitz.csGRAY)
        scale = 144 / 72
        # The far right end of the old value lies beyond the short label.
        x = int((rect.x1 - 2) * scale)
        y = int((rect.y0 + rect.height / 2) * scale)
        shade = pix.pixel(x, y)[0]
        assert abs(shade - plr._PLAQUE_GREY) <= 3, shade
        assert PLACEHOLDERS[value] in doc[0].get_text()
