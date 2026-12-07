# -*- coding: utf-8 -*-
"""Регрессии: фамилии-роли, границы органов, НПА, ПФР/СФР."""

import pytest

from backend_api import BackendApi
from placeholders import default_enabled_placeholders, generate_placeholders


def _api(extra):
    api = BackendApi()
    api.current_placeholders = generate_placeholders("square", default_enabled_placeholders() | set(extra))
    return api


@pytest.fixture(scope="module")
def api_off():
    return _api(set())


@pytest.fixture(scope="module")
def api_on():
    return _api({"GOV_AUTHORITY", "COURT"})


def _clean(api, text):
    return api.anonymize_text_pullenti(text, set(), set(), mapping_dict={}, entity_seen={})[0]


@pytest.mark.parametrize("source, expected", [
    ("Адвокатов Иван Петрович заключил договор.", "[ФИО_1] заключил договор."),
    ("Продавцов Иван Петрович и Кредиторов Пётр Сергеевич заключили договор.",
     "[ФИО_1] и [ФИО_2] заключили договор."),
    ("Экспертов И.П. подписал.", "[ФИО_1] подписал."),
    ("И.П. Продавцов подписал.", "[ФИО_1] подписал."),
    ("Том Сойер и Тома Иванова пришли.", "[ФИО_1] и [ФИО_2] пришли."),
])
def test_role_like_surnames_are_masked(api_off, source, expected):
    assert _clean(api_off, source) == expected


@pytest.mark.parametrize("source, expected", [
    ("Ответчик И.И.Петров возражал.", "Ответчик [ФИО_1] возражал."),
    ("Приложение А. Иванов", "Приложение [ФИО_1]"),
])
def test_role_words_still_stripped(api_off, source, expected):
    assert _clean(api_off, source) == expected


@pytest.mark.parametrize("source, expected", [
    ("Прокуратура Свердловской области и Кировский районный суд г. Екатеринбурга",
     "[Орган_1] и [Суд_1]"),
    ("УФНС России по Свердловской области\nОктябрьский районный суд г. Екатеринбурга",
     "[Орган_1]\n[Суд_1]"),
])
def test_court_adjective_not_absorbed(api_on, source, expected):
    assert _clean(api_on, source) == expected


@pytest.mark.parametrize("source", [
    "Администрация района Петров П.П. подписала.",
    "Прокуратура района Сидорова С.С. направила.",
    "Администрация района\nПетров П.П. подписала.",
])
def test_surname_not_taken_as_place(api_on, source):
    out = _clean(api_on, source)
    assert "[ФИО_1]" in out
    assert "П.П." not in out and "С.С." not in out


@pytest.mark.parametrize("source", [
    "Юридический департамент по Москве",
    "Отдел продаж по Москве и Московской области ООО «Ромашка»",
    "Управление по работе с клиентами по Северо-Западному федеральному округу",
    "Департамент продаж по городу Москве",
    "Отделение банка по Республике Татарстан",
    "Инспекция качества по Московской области",
    "Присоединение к ТП № 1234",
    "ОП № 3 ООО «Альфа»",
])
def test_commercial_units_not_authorities(api_on, source):
    assert "[Орган" not in _clean(api_on, source)


@pytest.mark.parametrize("source", [
    "Приказ Федеральной службы по надзору в сфере защиты прав потребителей и благополучия человека от 01.01.2020 № 1",
    "Приказом Министерства по чрезвычайным ситуациям от 01.01.2020 № 1",
])
def test_federal_npa_with_po_not_masked(api_on, source):
    assert "[Орган" not in _clean(api_on, source)


def test_pfr_and_sfr_distinct(api_on):
    out = _clean(api_on, "С 01.01.2023 ПФР реорганизован, его правопреемником стал СФР.")
    assert "[Орган_1]" in out and "[Орган_2]" in out
