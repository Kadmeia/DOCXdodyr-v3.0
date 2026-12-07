# -*- coding: utf-8 -*-
"""Реестр, склонение и восстановление органов власти и судов."""

import pytest
from docx import Document

from backend_api import BackendApi
from document_restorer import DocumentRestorer
from entity_inflection import EntityInflector
from entity_registry import EntityResolver, canonical_keys, entity_seen_from_mapping, grammar_profile
from placeholders import default_enabled_placeholders, generate_placeholders


@pytest.fixture(scope="module")
def api():
    api = BackendApi()
    api.current_placeholders = generate_placeholders(
        "square", default_enabled_placeholders() | {"GOV_AUTHORITY", "COURT"}
    )
    return api


def _anon(api, text, mapping=None):
    mapping = {} if mapping is None else mapping
    seen = {}
    return api.anonymize_text_pullenti(text, set(), set(), mapping_dict=mapping, entity_seen=seen)[0], mapping


@pytest.mark.parametrize("source, expected", [
    ("Федеральная налоговая служба (ФНС России)", "[Орган_1] ([Орган_1])"),
    ("Управление Росреестра по Московской области отказало; Управлением Росреестра по Московской области получено.",
     "[Орган_1] отказало; [Орган_1] получено."),
    ("Иск в Арбитражный суд г. Москвы; решение Арбитражного суда города Москвы.",
     "Иск в [Суд_1]; решение [Суд_1]."),
])
def test_forms_share_token(api, source, expected):
    assert _anon(api, source)[0] == expected


def test_cases_share_token(api):
    out, mapping = _anon(api, "Управление Росреестра по Московской области отказало; "
                              "с Управлением Росреестра по Московской области согласовано.")
    assert out.count("[Орган_1]") == 2 and "[Орган_2]" not in out
    assert {"NOMINATIVE", "INSTRUMENTAL"} <= set(mapping["[Орган_1]"]["forms"])


def test_abbrev_head_is_nominative():
    assert grammar_profile("ФНС России", "GOV_AUTHORITY")["case"] == "NOMINATIVE"
    assert grammar_profile("Управлением Росреестра по Московской области", "GOV_AUTHORITY")["case"] == "INSTRUMENTAL"


def _record(original, label="GOV_AUTHORITY"):
    return {"type": label, "original": original, "language": "RU",
            **{k: v for k, v in grammar_profile(original, label).items() if k != "language"},
            "forms": {}}


def test_inflect_authority():
    inflector = EntityInflector()
    assert inflector.inflect(_record("Управление Росреестра по Московской области"), "INSTRUMENTAL") == \
        "Управлением Росреестра по Московской области"
    assert inflector.inflect(_record("УФНС России по г. Москве"), "INSTRUMENTAL") == "УФНС России по г. Москве"
    assert inflector.inflect(_record("Мировой судья судебного участка № 5", "COURT"), "INSTRUMENTAL") == \
        "Мировым судьёй судебного участка № 5"
    assert inflector.inflect(_record("Арбитражный суд города Москвы", "COURT"), "GENITIVE") == \
        "Арбитражного суда города Москвы"


def test_mapping_collision_keeps_first():
    mapping = {
        "[Орган_1]": {"type": "GOV_AUTHORITY", "original": "ФНС России", "forms": {}},
        "[Орган_2]": {"type": "GOV_AUTHORITY", "original": "Федеральная налоговая служба", "forms": {}},
    }
    seen = entity_seen_from_mapping(mapping)
    key = canonical_keys("ФНС России", "GOV_AUTHORITY")[0]
    assert seen[key] == "[Орган_1]"
    assert EntityResolver(seen, mapping).resolve("ФНС", "GOV_AUTHORITY", "[Орган]") == "[Орган_1]"


def test_docx_restore_roundtrip(api, tmp_path, bind_decoder):
    source_text = "В Управление Росреестра по Московской области обратился Иванов И.И."
    masked, mapping = _anon(api, source_text)
    assert "Росреестр" not in masked and "[Орган_1]" in masked
    path = tmp_path / "masked.docx"
    document = Document()
    document.add_paragraph(masked)
    document.save(path)
    bind_decoder(path, mapping)
    ok, _message = DocumentRestorer(mapping).restore_docx(path)
    assert ok
    assert Document(tmp_path / "masked_восстановлено.docx").paragraphs[0].text == source_text
