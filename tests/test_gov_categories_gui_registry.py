# -*- coding: utf-8 -*-
"""Реестр категорий GUI: переключатели «Органы власти» и «Суды»."""

import re
from pathlib import Path

from placeholders import PLACEHOLDER_TEMPLATES

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "web" / "script.js").read_text(encoding="utf-8")
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


def _block(start_marker, end_marker="\n];"):
    start = JS.index(start_marker)
    return JS[start:JS.index(end_marker, start)]


CATEGORIES = _block("const PLACEHOLDER_CATEGORIES = [")
SECTIONS = _block("const LEGAL_SECTIONS = [")


def _category(cat_id):
    match = re.search(r"\{\s*id: '" + cat_id + r"',(.*?)\n    \}", CATEGORIES, re.S)
    assert match, cat_id
    return match.group(1)


def test_all_category_keys_exist_in_templates():
    keys = re.findall(r"keys: \[([^\]]*)\]", CATEGORIES)
    flat = [k.strip().strip("'") for row in keys for k in row.split(",") if k.strip()]
    assert len(keys) == 39
    assert set(flat) <= set(PLACEHOLDER_TEMPLATES)


def test_new_cards():
    gov, court = _category("gov_authority"), _category("court")
    assert "keys: ['GOV_AUTHORITY']" in gov and "tag: 'Орган'" in gov and "defaultOff: true" in gov
    assert "keys: ['COURT']" in court and "tag: 'Суд'" in court and "defaultOff: true" in court
    assert "Свидетельства и акты ЗАГС" in gov and "Доверенности и реестры нотариуса" in gov


def test_each_new_card_in_one_section():
    rows = dict(re.findall(r"id: '(sec_\w+)'.*?categoryIds: \[([^\]]*)\]", SECTIONS, re.S))
    assert "'gov_authority'" in rows["sec_orgs"]
    assert "'court'" in rows["sec_legal"]
    all_ids = re.findall(r"'(\w+)'", ",".join(rows.values()))
    assert all_ids.count("gov_authority") == 1 and all_ids.count("court") == 1
    assert len(all_ids) == 39


def test_descriptions():
    assert "Органы власти и суды вынесены в отдельные категории" in _category("org")
    assert "И. И. Иванов" in _category("fio")


def test_fallback_mode_respects_default_off():
    fallback = JS[JS.index("if (!placeholderState.all || Object.keys(placeholderState.all).length === 0)"):]
    fallback = fallback[:fallback.index("renderPlaceholderCheckboxes();")]
    assert "defaultOff" in fallback
    assert "placeholderState.all" in fallback


def test_counters():
    assert "37 из 39" in HTML and "Активно 37 из 39 категорий" in HTML
    assert "37 из 37" not in HTML
    assert "Группировка 39 категорий" in JS
