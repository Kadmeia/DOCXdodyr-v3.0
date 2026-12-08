# -*- coding: utf-8 -*-
"""Живая проверка Apple Vision: структура скана (только на Mac владельца)."""

from __future__ import annotations

import importlib.util
import sys

import pytest

from tests import scan_live_common as live
from tests.pdf_layout_fixtures import make_structured_pdf

pytestmark = [
    pytest.mark.skipif(sys.platform != "darwin", reason="Apple Vision только на macOS"),
    pytest.mark.skipif(importlib.util.find_spec("Vision") is None, reason="нет PyObjC Vision"),
    pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="нужен numpy"),
    pytest.mark.skipif(live.live_ocr_disabled(), reason="живой OCR не запускается на виртуальных машинах"),
]


def _check(layout):
    t = live.structured_checks(layout)
    part = next(c for c in t.cells if "Участник" in c.text)
    assert part.row_span == 2
    req = next(c for c in t.cells if "Реквизиты" in c.text)
    assert req.col_span == 2
    total = next(c for c in t.cells if "Итого" in c.text)
    assert total.col_span == 4
    name = next(c for c in t.cells if "Иванов Пётр Сергеевич" in c.text)
    passport = next(c for c in t.cells if "4510 12345" in c.text and c.row == name.row)
    assert passport.col != name.col
    assert all("|" not in c.text for c in t.cells)
    heads = [b for b in layout.blocks if b.kind == "heading"]
    assert len(heads) >= 2
    assert sum(1 for b in layout.blocks if b.kind == "list_item") >= 3


@pytest.mark.parametrize("skew", [0.0, 1.0])
def test_vision_structure(tmp_path, skew):
    scan = live.scan_of(tmp_path, make_structured_pdf, "s", skew_deg=skew)
    details = live.ocr_layouts(scan, "applevision")
    layout = live.first_layout(details)
    assert layout is not None and layout.source == "geometry"
    _check(layout)


def test_vision_end_to_end(monkeypatch, tmp_path):
    scan = live.scan_of(tmp_path, make_structured_pdf, "s")
    details = live.ocr_layouts(scan, "applevision")
    live.check_structured_end_to_end(monkeypatch, tmp_path, details)
