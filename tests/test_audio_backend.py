# -*- coding: utf-8 -*-
"""Правки backend_api для режима «Аудио и видео»: record_review, обёртка
для транскрипта, notify у токена операции."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend_api
from backend_api import BackendApi, UnifiedOperationManager

from tests.test_pptx_and_text_anonymization import _build_test_backend

SPEECH = "Сегодня Иванов Иван Иванович позвонил в ООО «Вектор»."


def _review_state(api):
    queue = getattr(api, "review_queue", None)
    items = queue.items() if queue is not None else []
    return items, dict(getattr(api, "_review_private", {}) or {})


def test_record_review_default_keeps_queue(monkeypatch):
    api = _build_test_backend(monkeypatch)
    text, count, _ = api.anonymize_text_pullenti(SPEECH, mapping_dict={}, entity_seen={}, apply_qwen=False)
    assert count == 2
    assert "Иванов" not in text
    assert api.review_queue is not None
    assert api._review_private


def test_record_review_false_leaves_queue_and_private_empty(monkeypatch):
    api = _build_test_backend(monkeypatch)
    text, count, _ = api.anonymize_text_pullenti(
        SPEECH, mapping_dict={}, entity_seen={}, apply_qwen=False, record_review=False,
    )
    assert count == 2
    assert "Иванов" not in text
    items, private = _review_state(api)
    assert items == []
    assert private == {}


def test_safe_output_stem_record_review_false(monkeypatch):
    api = _build_test_backend(monkeypatch)
    path = Path("Иванов Иван Иванович_встреча.m4a")
    stem, n = api._safe_output_stem(path, {}, {}, set(), set(), record_review=False)
    assert "Иванов" not in stem
    assert n >= 1
    items, private = _review_state(api)
    assert items == []
    assert private == {}


def test_safe_output_stem_default_still_records(monkeypatch):
    api = _build_test_backend(monkeypatch)
    path = Path("Иванов Иван Иванович_встреча.m4a")
    api._safe_output_stem(path, {}, {}, set(), set())
    items, private = _review_state(api)
    assert items and private


def test_transcript_wrapper_returns_spans_in_input_coordinates(monkeypatch):
    api = _build_test_backend(monkeypatch)
    state = SimpleNamespace(mapping_dict={}, entity_seen={})
    result, captures = api.anonymize_transcript_text(SPEECH, state)
    assert "Иванов" not in result and "Вектор" not in result
    assert len(captures) == 2
    starts = [c[0] for c in captures]
    assert starts == sorted(starts)
    fio = SPEECH.index("Иванов Иван Иванович")
    org = SPEECH.index("Вектор")
    assert (captures[0][0], captures[0][1]) == (fio, fio + len("Иванов Иван Иванович"))
    assert (captures[1][0], captures[1][1]) == (org, org + len("Вектор"))
    for start, end, placeholder in captures:
        assert placeholder.startswith("[")
        assert SPEECH[start:end]
    assert state.mapping_dict
    items, private = _review_state(api)
    assert items == [] and private == {}


def test_transcript_wrapper_accepts_dict_state_and_empty_text(monkeypatch):
    api = _build_test_backend(monkeypatch)
    state = {"mapping_dict": {}, "entity_seen": {}}
    assert api.anonymize_transcript_text("", state) == ("", [])
    result, captures = api.anonymize_transcript_text("Привет, мир.", state)
    assert result == "Привет, мир." and captures == []


def test_transcript_wrapper_custom_replacement_not_logged(monkeypatch, caplog):
    api = _build_test_backend(monkeypatch)
    api.custom_replacements = {"секретный проект => [Проект]"}
    text = "Обсудим секретный проект завтра."
    state = SimpleNamespace(mapping_dict={}, entity_seen={})
    with caplog.at_level(logging.DEBUG):
        result, captures = api.anonymize_transcript_text(text, state)
    assert "секретный проект" not in result
    assert len(captures) == 1
    start, end, placeholder = captures[0]
    assert text[start:end] == "секретный проект"
    assert "секретный проект" not in caplog.text
    assert "Обсудим" not in caplog.text


def test_transcript_wrapper_uses_current_exclusions(monkeypatch):
    api = _build_test_backend(monkeypatch)
    api.user_exclusions = {"Вектор"}
    state = SimpleNamespace(mapping_dict={}, entity_seen={})
    result, captures = api.anonymize_transcript_text(SPEECH, state)
    assert "Вектор" in result
    assert len(captures) == 1


def _manager(alerts):
    backend = SimpleNamespace(_window=object())
    return UnifiedOperationManager(backend), backend


def test_start_operation_token_notify_false_is_silent(monkeypatch):
    alerts = []
    monkeypatch.setattr(backend_api.ui_bridge, "ui_alert", lambda w, m: alerts.append(m))
    manager, _ = _manager(alerts)
    first = manager.start_operation_token("a")
    assert first
    assert manager.start_operation_token("b", notify=False) is None
    assert alerts == []


def test_start_operation_token_notify_default_alerts(monkeypatch):
    alerts = []
    monkeypatch.setattr(backend_api.ui_bridge, "ui_alert", lambda w, m: alerts.append(m))
    manager, _ = _manager(alerts)
    assert manager.start_operation_token("a")
    assert manager.start_operation_token("b") is None
    assert len(alerts) == 1
