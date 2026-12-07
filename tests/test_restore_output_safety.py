# -*- coding: utf-8 -*-
"""Повторное восстановление не перезаписывает прежний результат; запись атомарна."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook

from document_restorer import DocumentRestorer

PERSON = "Иванов Иван Иванович"
MAPPING = {"[ФИО_1]": PERSON}


def _restorer() -> DocumentRestorer:
    restorer = DocumentRestorer(MAPPING)
    restorer._verify_document = lambda _path: None  # привязку проверяют отдельные тесты
    return restorer


def _make(tmp_path: Path, fmt: str) -> tuple[Path, str]:
    src = tmp_path / f"Договор_cleaned.{fmt}"
    if fmt == "docx":
        doc = Document()
        doc.add_paragraph("Заказчик: [ФИО_1]")
        doc.save(src)
        return src, "restore_docx"
    if fmt == "xlsx":
        wb = Workbook()
        wb.active["A1"] = "Заказчик: [ФИО_1]"
        wb.save(src)
        return src, "restore_excel"
    if fmt == "pptx":
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("ppt/slides/slide1.xml",
                        '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:t>Заказчик: [ФИО_1]</a:t></p:sld>')
        return src, "restore_pptx"
    src.write_text("Заказчик: [ФИО_1]", encoding="utf-8")
    return src, "restore_markdown" if fmt == "md" else "restore_text"


@pytest.mark.parametrize("fmt", ["docx", "xlsx", "pptx", "md", "txt"])
def test_second_restore_creates_unique_file_and_keeps_first(tmp_path, fmt):
    src, method = _make(tmp_path, fmt)
    restorer = _restorer()
    ok, _ = getattr(restorer, method)(src)
    assert ok
    first = tmp_path / f"Договор_cleaned_восстановлено.{fmt}"
    assert first.exists()
    first.write_bytes(first.read_bytes() + b"")  # пользователь «правил» файл
    edited_bytes = first.read_bytes()
    ok, _ = getattr(restorer, method)(src)
    assert ok
    second = tmp_path / f"Договор_cleaned_восстановлено_1.{fmt}"
    assert second.exists()
    assert first.read_bytes() == edited_bytes


def test_user_edit_survives_second_docx_restore(tmp_path):
    src, _ = _make(tmp_path, "docx")
    restorer = _restorer()
    assert restorer.restore_docx(src)[0]
    first = tmp_path / "Договор_cleaned_восстановлено.docx"
    edited = Document(first)
    edited.add_paragraph("Правка юриста")
    edited.save(first)
    assert restorer.restore_docx(src)[0]
    assert "Правка юриста" in [p.text for p in Document(first).paragraphs]


def test_failed_save_keeps_existing_output_and_leaves_no_temp(tmp_path, monkeypatch):
    src, _ = _make(tmp_path, "docx")
    target = tmp_path / "chosen.docx"
    target.write_bytes(b"previous result")
    import docx.document

    def _boom(self, path):
        Path(path).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(docx.document.Document, "save", _boom)
    ok, _ = _restorer().restore_docx(src, target)
    assert not ok
    assert target.read_bytes() == b"previous result"
    files = sorted(p.name for p in tmp_path.iterdir() if p.is_file())
    assert files == sorted([src.name, "chosen.docx"])


def test_restore_document_returns_unique_path(tmp_path, monkeypatch):
    import document_restorer

    src, _ = _make(tmp_path, "docx")
    decoder = tmp_path / "Договор_Дешифратор.json"
    decoder.write_text('{"[ФИО_1]": "' + PERSON + '"}', encoding="utf-8")
    monkeypatch.setattr(document_restorer.DocumentRestorer, "_verify_document", lambda self, _p: None)
    monkeypatch.setattr(document_restorer, "find_decoder_near_document", lambda *_a, **_k: decoder)
    first = document_restorer.restore_document(src)
    second = document_restorer.restore_document(src)
    assert first != second
    assert first.exists() and second.exists()


def test_restore_refuses_to_write_over_the_source_document(tmp_path):
    import pytest
    from docx import Document
    from document_restorer import restore_document

    document = tmp_path / "Договор_cleaned.docx"
    Document().save(document)
    before = document.read_bytes()
    with pytest.raises(ValueError, match="совпадает"):
        restore_document(document, output_path=document)
    assert document.read_bytes() == before
