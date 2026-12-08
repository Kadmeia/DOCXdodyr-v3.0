# -*- coding: utf-8 -*-
"""Живая проверка Indra OCR: структура скана (на машине владельца, не на GitHub)."""

from __future__ import annotations

import importlib.util
import os

import pytest

from tests import scan_live_common as live
from tests.pdf_layout_fixtures import make_contract_pdf, make_structured_pdf

pytestmark = [
    pytest.mark.skipif(importlib.util.find_spec("indra_ocr") is None, reason="нет indra_ocr"),
    pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="нужен numpy"),
    pytest.mark.skipif(not os.environ.get("INDRA_OCR_MODEL_DIR"), reason="нет INDRA_OCR_MODEL_DIR"),
    pytest.mark.skipif(live.live_ocr_disabled(), reason="живой OCR не запускается на виртуальных машинах"),
]


def test_contract_table_cells_split(tmp_path):
    scan = live.scan_of(tmp_path, make_contract_pdf, "c")
    layout = live.first_layout(live.ocr_layouts(scan, "indra"))
    assert layout is not None
    assert any(b.kind == "heading" for b in layout.blocks)
    t = max(live.tables_of(layout), key=lambda b: b.rows * b.cols)
    assert (t.rows, t.cols) == (7, 5)
    name = next(c for c in t.cells if "Иванов Пётр Сергеевич" in c.text)
    passport = next(c for c in t.cells if "4510 12345" in c.text and c.row == name.row)
    assert passport.col != name.col


def test_structured_end_to_end(monkeypatch, tmp_path):
    scan = live.scan_of(tmp_path, make_structured_pdf, "s")
    details = live.ocr_layouts(scan, "indra")
    layout = live.first_layout(details)
    assert layout is not None and live.tables_of(layout)
    assert any(b.kind == "heading" for b in layout.blocks)
    live.check_structured_end_to_end(monkeypatch, tmp_path, details)
