# -*- coding: utf-8 -*-
"""Категории GOV_AUTHORITY и COURT по умолчанию выключены, вывод не меняется."""

import json
from pathlib import Path

import pytest

from backend_api import BackendApi
from placeholders import (
    DEFAULT_DISABLED_PLACEHOLDERS,
    PLACEHOLDER_TEMPLATES,
    default_enabled_placeholders,
    generate_placeholders,
)

NEW_KEYS = {"GOV_AUTHORITY", "COURT"}


def _clean(api, text, **kwargs):
    return api.anonymize_text_pullenti(
        text, set(), kwargs.pop("replacements", set()),
        mapping_dict=kwargs.pop("mapping_dict", {}), entity_seen={}, **kwargs
    )[0]


def test_templates_and_default_set():
    assert PLACEHOLDER_TEMPLATES["GOV_AUTHORITY"] == "Орган"
    assert PLACEHOLDER_TEMPLATES["COURT"] == "Суд"
    assert DEFAULT_DISABLED_PLACEHOLDERS == frozenset(NEW_KEYS)
    assert default_enabled_placeholders() == set(PLACEHOLDER_TEMPLATES) - NEW_KEYS


def test_defaults_exclude_new_keys():
    api = BackendApi()
    assert not NEW_KEYS & set(api.enabled_placeholders)
    assert not NEW_KEYS & set(api.current_placeholders)
    settings = api.get_placeholder_settings()
    assert not NEW_KEYS & set(settings["enabled_placeholders"])
    assert NEW_KEYS <= set(settings["all_placeholders"])


def test_save_without_list_uses_default():
    api = BackendApi()
    assert api.save_placeholder_settings({"bracket_type": "square"})["success"]
    assert not NEW_KEYS & set(api.enabled_placeholders)


def test_old_settings_list_keeps_off():
    api = BackendApi()
    assert api.save_placeholder_settings({"enabled_placeholders": ["PER", "ORG"]})["success"]
    again = BackendApi()
    assert not NEW_KEYS & set(again.enabled_placeholders)
    assert "PER" in again.enabled_placeholders


def test_saved_new_keys_persist():
    api = BackendApi()
    keys = sorted(default_enabled_placeholders() | NEW_KEYS)
    assert api.save_placeholder_settings({"enabled_placeholders": keys})["success"]
    again = BackendApi()
    assert NEW_KEYS <= set(again.enabled_placeholders)
    assert again.current_placeholders["GOV_AUTHORITY"] == "[Орган]"
    assert again.current_placeholders["COURT"] == "[Суд]"


def test_generate_placeholders_default():
    assert not NEW_KEYS & set(generate_placeholders("square"))
    assert generate_placeholders("square", {"GOV_AUTHORITY"}) == {"GOV_AUTHORITY": "[Орган]"}
    assert generate_placeholders("slash", {"COURT"}) == {"COURT": "/Суд/"}


def test_example_settings_unchanged():
    path = Path(__file__).resolve().parents[1] / "settings.example.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert not NEW_KEYS & set(data["enabled_placeholders"])


@pytest.mark.parametrize("dst, label", [("[Орган]", "GOV_AUTHORITY"), ("[Суд]", "COURT")])
def test_custom_replacement_label(dst, label):
    api = BackendApi()
    mapping = {}
    out = _clean(api, "Ответ получен от Минфина.", replacements={f"Минфина -> {dst}"}, mapping_dict=mapping)
    token = dst[:-1] + "_1]"
    assert token in out
    assert mapping[token]["type"] == label


# Эталон снят на сборке после исправления инициалов (928b322), до кода
# органов власти: при выключенных категориях вывод обязан совпадать.
OFF_SNAPSHOT = [
    ("В Управление Росреестра по Московской области обратился ответчик.",
     "В Управление Росреестра по Московской области обратился ответчик."),
    ("УФНС России по г. Москве; ИФНС России № 15 по г. Москве; ГУ МВД России по Свердловской области.",
     "[Наименование_1]; ИФНС России № 15 по г. Москве; ГУ МВД России по Свердловской области."),
    ("ФССП России, Росимущество, ФАС России, Министерство финансов Российской Федерации, Федеральная налоговая служба.",
     "ФССП России, Росимущество, ФАС России, Министерство финансов Российской Федерации, Федеральная налоговая служба."),
    ("Администрация городского округа Химки приняла постановление.",
     "Администрация городского округа Химки приняла постановление."),
    ("Арбитражный суд города Москвы, г. Москва, ул. Ленина, д. 5.",
     "Арбитражный суд города Москвы, г. Москва, ул. Ленина, д. 5."),
    ("Решением Арбитражного суда Свердловской области от 01.02.2024 по делу № А60-12345/2023.",
     "Решением Арбитражного суда Свердловской области от 01.02.2024 по делу № [НомерДела_1]."),
    ("Мировой судья судебного участка № 5 Хамовнического района города Москвы вынес приказ.",
     "Мировой судья [Наименование_1] вынес приказ."),
    ("Судебная коллегия по гражданским делам Московского городского суда определила.",
     "Судебная коллегия по гражданским делам Московского городского суда определила."),
    ("Конституционный Суд Российской Федерации и Верховный Суд РФ.",
     "Конституционный Суд Российской Федерации и Верховный Суд РФ."),
    ("Нотариальная палата города Москвы; Банк России",
     "Нотариальная палата города Москвы; Банк России"),
    ("Судебный пристав-исполнитель ОСП по Центральному району г. Москвы Петров П.П.",
     "Судебный пристав-исполнитель ОСП по Центральному району г. Москвы [ФИО_1]"),
    ("Федеральная налоговая служба (ФНС России)",
     "Федеральная налоговая служба (ФНС России)"),
    ("Приказом Минфина России от 01.02.2020 № 12н утверждено.",
     "Приказом Минфина России от 01.02.2020 № 12н утверждено."),
    ("Постановление Пленума Верховного Суда Российской Федерации от 29.09.2015 № 43",
     "Постановление Пленума Верховного Суда Российской Федерации от 29.09.2015 № 43"),
    ("ООО «Роскомнадзор» и ФГБУ «ФКП Росреестра» по Московской области",
     "ООО «[Наименование_1]» и ФГБУ «[Наименование_2]» по Московской области"),
    ("Юридический департамент ООО «Ромашка»",
     "Юридический департамент ООО «[Наименование_1]»"),
    ("Обратился в ПФР, СФР и ФСС.",
     "Обратился в [Наименование_1], СФР и ФСС."),
    ("Прокуратура Свердловской области и Следственный комитет Российской Федерации.",
     "[Наименование_1] и Следственный комитет Российской Федерации."),
    ("Отдел ЗАГС Ленинского района",
     "Отдел [Наименование_1] Ленинского района"),
    ("Дело № А40-12345/2020 рассмотрено Девятым арбитражным апелляционным судом.",
     "Дело № [НомерДела_1] рассмотрено Девятым арбитражным апелляционным судом."),
    ("выдан ОУФМС России по г. Москве в районе Хамовники",
     "выдан [Наименование_1] в районе Хамовники"),
    ("ФКУ ИК-2 УФСИН России по Свердловской области",
     "[Наименование_1] [Наименование_2]"),
    ("Постановлением ОСП по Центральному району г. Москвы от 01.02.2024 № 123-ИП",
     "Постановлением ОСП по Центральному району г. Москвы от 01.02.2024 № 123-ИП"),
    ("Приказ УФНС России по г. Москве от 01.02.2020 № 12",
     "Приказ [Наименование_1] от [Дата_1] № 12"),
    ("Нотариальная палата города Москвы; ООО «Ромашка»",
     "Нотариальная палата города Москвы; ООО «[Наименование_1]»"),
]


@pytest.fixture(scope="module")
def default_api():
    return BackendApi()


@pytest.mark.parametrize("source, expected", OFF_SNAPSHOT)
def test_off_snapshot(default_api, source, expected):
    assert _clean(default_api, source) == expected
