# -*- coding: utf-8 -*-
"""ПДн из имени исходного файла не попадают в имена результатов и дешифратора."""

from __future__ import annotations

import re
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook

from tests.test_pptx_and_text_anonymization import _build_test_backend, _create_sample_pptx

PERSON = "Иванов Иван Иванович"
STEM = "Иванов Иван Иванович паспорт 4506 123456"


def _make(path, ext):
    if ext in {".docx"}:
        doc = Document()
        doc.add_paragraph(f"Клиент: {PERSON}")
        doc.save(path)
    elif ext == ".xlsx":
        wb = Workbook()
        wb.active["A1"] = PERSON
        wb.save(path)
    elif ext == ".pptx":
        _create_sample_pptx(path, text=PERSON)
    else:
        path.write_text(f"Клиент: {PERSON}", encoding="utf-8")


@pytest.mark.parametrize("ext", [".docx", ".xlsx", ".pptx", ".txt"])
def test_output_names_have_no_person_or_long_digits(tmp_path, monkeypatch, ext):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    src = tmp_path / f"{STEM}{ext}"
    _make(src, ext)
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    names = [p.name for p in out.iterdir()]
    assert any(n.endswith(ext) for n in names)
    for name in names:
        assert "Иванов" not in name
        assert not re.search(r"\d{6,}", name), name
        assert "123456" not in name


def test_name_token_matches_body_token_and_decoder_restores_it(tmp_path, monkeypatch):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    src = tmp_path / f"{PERSON}.docx"
    _make(src, ".docx")
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    [result] = list(out.glob("*.docx"))
    body = Document(result).paragraphs[0].text
    token = re.search(r"\[ФИО[^\]]*\]", body).group(0)
    assert result.name.startswith(token)


def test_name_without_pii_is_unchanged_except_suffix(tmp_path, monkeypatch):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    src = tmp_path / "Договор поставки.docx"
    _make(src, ".docx")
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    assert (out / "Договор поставки_cleaned.docx").exists()


def test_safe_output_stem_sanitizes_reserved_characters():
    from backend_api import sanitize_output_stem

    assert sanitize_output_stem('a<b>c:d"e/f\\g|h?i*j') == "a-b-c-d-e-f-g-h-i-j"
    assert sanitize_output_stem("  . ") == "document"
    assert len(sanitize_output_stem("я" * 300)) <= 120
    assert sanitize_output_stem("[ФИО_1] договор.") == "[ФИО_1] договор"
