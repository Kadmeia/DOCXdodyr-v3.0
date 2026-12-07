# -*- coding: utf-8 -*-
"""Дешифратор, найденный автоматическим поиском, не считается выбранным явно
и проходит строгую проверку привязки; явный выбор сверяется с документом."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from docx import Document

import document_restorer
from document_restorer import META_KEY, DocumentRestorer
from tests.test_cli_context_menu import _capture_cli_json, _install_webview_stub

FOREIGN = "Чужой Клиент Петрович"


def _doc(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_paragraph("Клиент: [ФИО_1]")
    doc.save(path)
    return path


def _restored(folder: Path):
    return [p for p in folder.rglob("*восстановлено*")]


def test_cli_legacy_flat_decoder_in_parent_folder_is_not_applied(tmp_path, monkeypatch):
    _install_webview_stub(monkeypatch)
    import main
    printed = _capture_cli_json(monkeypatch, main)
    document = _doc(tmp_path / "дела" / "клиент" / "Договор_cleaned.docx")
    (tmp_path / "дела" / "Договор_Дешифратор.json").write_text(
        json.dumps({"[ФИО_1]": FOREIGN}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["main.py", "--restore", str(document), "--headless"])
    with pytest.raises(SystemExit):
        main.handle_cli_arguments()
    payload = json.loads(printed[-1])
    assert payload["status"] == "error"
    assert not _restored(tmp_path)


def test_cli_does_not_pass_discovered_decoder_as_explicit(tmp_path, monkeypatch):
    _install_webview_stub(monkeypatch)
    import main
    _capture_cli_json(monkeypatch, main)
    document = _doc(tmp_path / "Договор_cleaned.docx")
    decoder = tmp_path / "Договор_Дешифратор.json"
    decoder.write_text("{}", encoding="utf-8")
    calls = []
    monkeypatch.setattr(document_restorer, "find_decoder_near_document", lambda *_a, **_k: decoder)
    monkeypatch.setattr(document_restorer, "restore_document",
                        lambda path, decoder_path=None, **_k: calls.append(decoder_path) or Path(path))
    monkeypatch.setattr(sys, "argv", ["main.py", "--restore", str(document), "--headless"])
    main.handle_cli_arguments()
    assert calls == [None]


def test_finder_restore_does_not_pass_discovered_decoders_as_explicit(tmp_path, monkeypatch):
    _install_webview_stub(monkeypatch)
    import main
    document = _doc(tmp_path / "Договор_cleaned.docx")
    decoder = tmp_path / "Договор_Дешифратор.json"
    decoder.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(document_restorer, "find_decoder_near_document", lambda *_a, **_k: decoder)
    wrapper = main.ApiWrapper.__new__(main.ApiWrapper)
    wrapper._window = None
    wrapper._api = type("Api", (), {})()
    captured = []
    monkeypatch.setattr(wrapper, "_perform_restore_with_decoders",
                        lambda docs, decoders, title: captured.append(list(decoders)), raising=False)
    wrapper._execute_quick_restore([str(document)], "test")
    assert captured == [[]]


def test_gui_auto_restore_ignores_single_foreign_json(tmp_path):
    from tests.test_pptx_and_text_anonymization import _build_test_backend

    document = _doc(tmp_path / "Договор_cleaned.docx")
    (tmp_path / "заметки.json").write_text(json.dumps({"[ФИО_1]": FOREIGN}, ensure_ascii=False), encoding="utf-8")
    api = _build_test_backend(pytest.MonkeyPatch())
    api.settings = {}
    api.auto_decoder = True
    api.restore_doc_paths = [str(document)]
    api.restore_json_paths = []
    api.start_operation = lambda *_a, **_k: True
    api.finish_operation = lambda *_a, **_k: None
    result = api._run_restore()
    assert result["errors"] and not result["successes"]
    assert not _restored(tmp_path)


def _v2_decoder(path: Path, entry_path: str, sha: str) -> Path:
    payload = {
        "[ФИО_1]": FOREIGN,
        META_KEY: {
            "schema": document_restorer.DECODER_SCHEMA_V2, "complete": True, "run_id": "run1",
            "documents": [{"path": entry_path, "sha256": sha}],
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_explicit_decoder_of_another_document_is_rejected(tmp_path):
    document = _doc(tmp_path / "Договор_cleaned.docx")
    decoder = _v2_decoder(tmp_path / "Акт_Дешифратор.json", "Акт_cleaned.docx", "0" * 64)
    restorer = DocumentRestorer(json.loads(decoder.read_text(encoding="utf-8")), bound_decoder_path=decoder)
    with pytest.raises(ValueError, match="не принадлежит"):
        restorer._verify_document(document)


def test_explicit_decoder_with_matching_hash_is_accepted(tmp_path):
    document = _doc(tmp_path / "Договор_cleaned.docx")
    decoder = _v2_decoder(tmp_path / "Договор_Дешифратор.json", "Договор_cleaned.docx",
                          document_restorer._sha256(document))
    restorer = DocumentRestorer(json.loads(decoder.read_text(encoding="utf-8")), bound_decoder_path=decoder)
    restorer._verify_document(document)


def test_explicit_legacy_flat_decoder_still_allowed_for_manual_choice(tmp_path):
    document = _doc(tmp_path / "Договор_cleaned.docx")
    decoder = tmp_path / "старый.json"
    decoder.write_text(json.dumps({"[ФИО_1]": FOREIGN}, ensure_ascii=False), encoding="utf-8")
    logs = []
    restorer = DocumentRestorer({"[ФИО_1]": FOREIGN}, log_callback=logs.append, bound_decoder_path=decoder)
    restorer._verify_document(document)
    assert any("без привязки" in line for line in logs)


def test_single_decoder_fallback_does_not_climb_to_parent_folder(tmp_path):
    _v2_decoder(tmp_path / "Акт_Дешифратор.json", "Акт_cleaned.docx", "0" * 64)
    document = _doc(tmp_path / "другое дело" / "ответ_нейросети.docx")
    assert document_restorer.find_decoder_near_document(document, allow_edited=True) is None
