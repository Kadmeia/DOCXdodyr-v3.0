# -*- coding: utf-8 -*-
"""Папочный режим: после финальной сверки PDF остаётся необратимым,
а сертификат отражает фактическое состояние файла."""

from __future__ import annotations

import json

import fitz
import pytest
from docx import Document

import backend_api
import pdf_convert
from folder_pipeline import DEFAULT_OUTPUT_DIR_NAME, FolderAnonymizationPipeline
from tests.test_folder_pipeline import _backend


@pytest.fixture
def text_pdf_converter(monkeypatch):
    # Без Word/LibreOffice: детерминированная сборка PDF с текстовым слоем.
    monkeypatch.setattr(pdf_convert, "convert_to_pdf", pdf_convert.convert_docx_text_to_pdf)
    monkeypatch.setattr(backend_api, "convert_to_pdf", pdf_convert.convert_docx_text_to_pdf)


def _two_documents(root):
    for name in ("договор.docx", "акт.docx"):
        doc = Document()
        doc.add_paragraph("Подписант: Иванов Иван Иванович")
        doc.save(root / name)


def _pdf_text(path) -> str:
    with fitz.open(str(path)) as document:
        return "".join(page.get_text() for page in document)


def test_folder_irreversible_pdf_has_no_text_layer_after_reconcile(tmp_path, text_pdf_converter):
    _two_documents(tmp_path)
    api = _backend()
    api.save_pdf = True
    api.save_original = False
    api.irreversible_pdf = True
    result = FolderAnonymizationPipeline(api).process(tmp_path)
    assert result.error_count == 0
    pdfs = sorted((tmp_path / DEFAULT_OUTPUT_DIR_NAME).rglob("*.pdf"))
    assert len(pdfs) == 2
    for pdf in pdfs:
        assert _pdf_text(pdf).strip() == ""
        audit = pdf.with_name(pdf.name + ".audit.json")
        if audit.is_file():
            hidden = json.loads(audit.read_text(encoding="utf-8")).get("hidden_data", {})
            assert hidden.get("text_layer_removed") is True


def test_folder_pdf_without_irreversible_keeps_text_layer(tmp_path, text_pdf_converter):
    _two_documents(tmp_path)
    api = _backend()
    api.save_pdf = True
    api.save_original = False
    api.irreversible_pdf = False
    result = FolderAnonymizationPipeline(api).process(tmp_path)
    assert result.error_count == 0
    for pdf in (tmp_path / DEFAULT_OUTPUT_DIR_NAME).rglob("*.pdf"):
        text = _pdf_text(pdf)
        assert "[ФИО" in text
        assert "Иванов" not in text


def test_folder_irreversible_pdf_fails_closed_when_flatten_keeps_text(tmp_path, text_pdf_converter, monkeypatch):
    import hidden_data
    import shutil

    _two_documents(tmp_path)
    api = _backend()
    api.save_pdf = True
    api.save_original = False
    api.irreversible_pdf = True

    original = hidden_data.flatten_pdf_to_images
    calls = {"n": 0}

    def _fake_flatten(src, dst, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:  # одиночная обработка — честно
            return original(src, dst, **kwargs)
        shutil.copy2(src, dst)  # финальная сверка — «сломанный» растр
        return None

    monkeypatch.setattr(hidden_data, "flatten_pdf_to_images", _fake_flatten)
    with pytest.raises(RuntimeError, match="текстовый слой"):
        FolderAnonymizationPipeline(api).process(tmp_path)
    for pdf in (tmp_path / DEFAULT_OUTPUT_DIR_NAME).rglob("*.pdf"):
        assert _pdf_text(pdf).strip() == ""
