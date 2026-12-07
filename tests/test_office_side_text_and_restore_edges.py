# -*- coding: utf-8 -*-
"""Кэши диаграмм, сводные таблицы, атрибуты Office и крайние случаи
восстановления. Все данные синтетические."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from openpyxl import Workbook, load_workbook

from document_restorer import DocumentRestorer, restore_document
from presentation_anonymizer import anonymize_pptx
from tests.test_pptx_and_text_anonymization import _build_test_backend
from tests.test_pptx_package_coverage import _build_pptx, _fake_anonymize
from xlsx_semantic import restore_sheet_title, sheet_token

PERSON = "Иванов Иван Иванович"
PHONE = "+7 916 123-45-67"
INN = "7701234567"


def _process(tmp_path, monkeypatch, src: Path, found=None) -> Path:
    api = _build_test_backend(monkeypatch, found or {PERSON: "PERSON"})
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    api.process_single_file(str(src), set(), set(), output_dir=out)
    [result] = [p for p in out.iterdir() if p.suffix == src.suffix]
    return result


def _package_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist())


def test_xlsx_chart_string_caches_are_anonymized(tmp_path, monkeypatch):
    from openpyxl.chart import BarChart, Reference, Series
    from openpyxl.chart.data_source import (
        AxDataSource, MultiLevelStrData, MultiLevelStrRef, StrData, StrRef, StrVal,
    )
    from openpyxl.chart.series import SeriesLabel

    wb = Workbook()
    ws = wb.active
    ws.append(["Клиент", "Сумма"])
    ws.append([PERSON, 10])
    chart = BarChart()
    series = Series(Reference(ws, min_col=2, min_row=2), title="Сумма")
    series.cat = AxDataSource(strRef=StrRef(f="Sheet!$A$2", strCache=StrData(pt=[StrVal(idx=0, v=PERSON)])))
    series.tx = SeriesLabel(v=PERSON)
    chart.series.append(series)
    ws.add_chart(chart, "D2")
    src = tmp_path / "диаграмма.xlsx"
    wb.save(src)

    result = _process(tmp_path, monkeypatch, src)
    assert PERSON not in _package_text(result)


def test_xlsx_pivot_tables_and_their_cache_are_removed(tmp_path, monkeypatch):
    from openpyxl.pivot.cache import CacheDefinition, CacheField, CacheSource, SharedItems, WorksheetSource
    from openpyxl.pivot.fields import Text
    from openpyxl.pivot.table import Location, TableDefinition

    wb = Workbook()
    ws = wb.active
    ws.append(["Клиент"])
    ws.append([PERSON])
    cache = CacheDefinition(
        cacheSource=CacheSource(type="worksheet", worksheetSource=WorksheetSource(ref="A1:A2", sheet=ws.title)),
        cacheFields=[CacheField(name="Клиент", sharedItems=SharedItems(_fields=[Text(v=PERSON)]))],
    )
    pivot = TableDefinition(name="Сводная", cacheId=1, location=Location(ref="C1:C2", firstHeaderRow=1,
                                                                        firstDataRow=1, firstDataCol=0),
                            dataCaption="Значения")
    pivot.cache = cache
    ws.add_pivot(pivot)
    src = tmp_path / "сводная.xlsx"
    wb.save(src)
    assert PERSON in _package_text(src)

    result = _process(tmp_path, monkeypatch, src)
    with zipfile.ZipFile(result) as zf:
        assert not [n for n in zf.namelist() if "pivot" in n.lower()]
    assert PERSON not in _package_text(result)
    assert load_workbook(result).active["A2"].value.startswith("[ФИО")


def _docx_with_attributes(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph(f"Клиент: {PERSON}")
    doc.element.body.insert(0, parse_xml(
        f'<w:sdt {nsdecls("w")}><w:sdtPr><w:dropDownList>'
        f'<w:listItem w:displayText="{PERSON}" w:value="{PERSON}"/></w:dropDownList></w:sdtPr>'
        f'<w:sdtContent><w:p><w:r><w:t>выбор</w:t></w:r></w:p></w:sdtContent></w:sdt>'))
    doc.element.body.insert(0, parse_xml(
        f'<w:p {nsdecls("w")}><w:r><w:fldChar w:fldCharType="begin"><w:ffData>'
        f'<w:helpText w:type="text" w:val="{PERSON}"/><w:statusText w:type="text" w:val="{PERSON}"/>'
        f'<w:textInput><w:default w:val="{PERSON}"/></w:textInput></w:ffData></w:fldChar></w:r>'
        f'<w:r><w:instrText>FORMTEXT</w:instrText></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f'<w:fldSimple w:instr="DDLIST"><w:r><w:t>x</w:t></w:r></w:fldSimple></w:p>'))
    doc.save(path)
    return path


def test_docx_form_and_list_attributes_are_anonymized_and_restored(tmp_path, monkeypatch):
    src = _docx_with_attributes(tmp_path / "форма.docx")
    result = _process(tmp_path, monkeypatch, src)
    assert PERSON not in _package_text(result)

    [decoder] = list(result.parent.glob("*ешифратор*.json"))
    restored = restore_document(result, decoder_path=decoder, output_path=tmp_path / "r.docx")
    with zipfile.ZipFile(restored) as zf:
        body = zf.read("word/document.xml").decode("utf-8")
    assert "[ФИО" not in body
    assert f'w:displayText="{PERSON}"' in body


def test_docx_restore_returns_alt_text_and_footnote_like_parts(tmp_path):
    doc = Document()
    doc.add_paragraph("Фото [ФИО_1]")
    doc.element.body.insert(0, parse_xml(
        f'<w:p {nsdecls("w")}><w:fldSimple w:instr="HYPERLINK &quot;mailto:[ФИО_1]&quot;">'
        f'<w:r><w:t>письмо</w:t></w:r></w:fldSimple></w:p>'))
    settings = doc.settings.element
    settings.append(parse_xml(
        f'<w:docVars {nsdecls("w")}><w:docVar w:name="v" w:val="[ФИО_1]"/></w:docVars>'))
    src = tmp_path / "письмо_cleaned.docx"
    doc.save(src)
    restorer = DocumentRestorer({"[ФИО_1]": PERSON})
    restorer._verify_document = lambda _p: None
    ok, message = restorer.restore_docx(src, tmp_path / "r.docx")
    assert ok, message
    with zipfile.ZipFile(tmp_path / "r.docx") as zf:
        text = zf.read("word/document.xml").decode() + zf.read("word/settings.xml").decode()
    assert "[ФИО_1]" not in text


def _rename_chart(path: Path) -> None:
    with zipfile.ZipFile(path) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in parts.items():
            data = data.replace(b"chart1.xml", b"chart_sales.xml")
            zf.writestr(name.replace("chart1.xml", "chart_sales.xml"), data)


def test_chart_with_unusual_part_name_loses_its_workbook(tmp_path):
    src = _build_pptx(tmp_path / "deck.pptx")
    _rename_chart(src)
    out = tmp_path / "deck_cleaned.pptx"
    anonymize_pptx(src, out, _fake_anonymize)
    with zipfile.ZipFile(out) as zf:
        assert not [n for n in zf.namelist() if n.startswith("ppt/embeddings/")]


@pytest.mark.parametrize("value", [PHONE, INN])
def test_digit_only_chart_labels_reach_the_detector(value):
    from office_drawingml import anonymize_xml_part

    chart = (
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        f'<c:strCache><c:pt idx="0"><c:v>{value}</c:v></c:pt></c:strCache>'
        f'<c:numCache><c:pt idx="0"><c:v>{INN}</c:v></c:pt></c:numCache></c:chartSpace>'
    ).encode("utf-8")
    out, _count, _rel = anonymize_xml_part(chart, lambda t: (t.replace(value, "[N]"), t.count(value)))
    assert out.count(value.encode()) == (1 if value == INN else 0)


def test_slash_style_sheet_token_is_reversible():
    mapping = {"/ФИО_1/": PERSON}
    token = sheet_token("/ФИО_1/")
    assert not set("[]:*?/\\") & set(token)
    restored = restore_sheet_title(token, mapping, lambda t: t.replace("/ФИО_1/", PERSON))
    assert restored == PERSON


@pytest.mark.parametrize("stem", [
    "Отчёт 2025-2026", "Протокол_20261207", "Акт 2026_12_07", "Приказ 07-12-2026",
])
def test_years_and_dates_in_file_names_are_kept(tmp_path, monkeypatch, stem):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    src = tmp_path / f"{stem}.docx"
    doc = Document()
    doc.add_paragraph("Без персональных данных")
    doc.save(src)
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    assert (out / f"{stem}_cleaned.docx").exists()


def _pair(tmp_path, name="a"):
    document = tmp_path / f"{name}.md"
    document.write_text("Клиент: [ФИО_1]", encoding="utf-8")
    decoder = tmp_path / f"{name}_Дешифратор.json"
    decoder.write_text(json.dumps({"[ФИО_1]": PERSON}, ensure_ascii=False), encoding="utf-8")
    return document, decoder


def test_unbound_decoder_with_same_name_in_same_folder_still_restores(tmp_path):
    document, _decoder = _pair(tmp_path)
    output = restore_document(document)
    assert PERSON in output.read_text(encoding="utf-8")


def test_unbound_decoder_with_another_name_is_not_applied(tmp_path):
    document, decoder = _pair(tmp_path)
    decoder.rename(tmp_path / "другое_Дешифратор.json")
    with pytest.raises(ValueError):
        restore_document(document)


def test_restore_refuses_to_overwrite_source_or_decoder(tmp_path):
    document, decoder = _pair(tmp_path)
    alias = tmp_path / "alias.md"
    os.link(document, alias)
    for target in (alias, decoder):
        with pytest.raises(ValueError):
            restore_document(document, decoder_path=decoder, output_path=target)
    assert document.read_text(encoding="utf-8") == "Клиент: [ФИО_1]"
    assert "[ФИО_1]" in decoder.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="права POSIX")
def test_outputs_follow_umask(tmp_path):
    document, decoder = _pair(tmp_path)
    deck = _build_pptx(tmp_path / "deck.pptx")
    previous = os.umask(0o022)
    try:
        restored = restore_document(document, decoder_path=decoder)
        anonymize_pptx(deck, tmp_path / "deck_cleaned.pptx", _fake_anonymize)
    finally:
        os.umask(previous)
    assert restored.stat().st_mode & 0o777 == 0o644
    assert (tmp_path / "deck_cleaned.pptx").stat().st_mode & 0o777 == 0o644


def test_quick_restore_does_not_change_auto_decoder_setting(tmp_path, monkeypatch):
    from tests.test_cli_context_menu import _install_webview_stub

    _install_webview_stub(monkeypatch)
    import main

    document, _decoder = _pair(tmp_path)
    wrapper = main.ApiWrapper.__new__(main.ApiWrapper)
    wrapper._window = None
    wrapper._api = type("Api", (), {})()
    wrapper._api.auto_decoder = False
    seen = []
    monkeypatch.setattr(wrapper, "_perform_restore_with_decoders",
                        lambda *_a: seen.append(wrapper._api.auto_decoder), raising=False)
    wrapper._execute_quick_restore([str(document)], "test")
    assert seen == [True]
    assert wrapper._api.auto_decoder is False


FIELD_CODES = [
    "PAGE \\* MERGEFORMAT", "NUMPAGES \\* CHARFORMAT",
    "DOCPROPERTY Company \\* MERGEFORMAT", "FORMTEXT",
]


def test_field_keywords_and_switches_are_not_replaced(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph(f"Клиент: {PERSON}")
    for code in FIELD_CODES:
        for parent in (doc.element.body, doc.sections[0].header._element):
            parent.insert(0, parse_xml(
                f'<w:p {nsdecls("w")}><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                f'<w:r><w:instrText xml:space="preserve">{code}</w:instrText></w:r>'
                f'<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                f'<w:fldSimple w:instr="{code}"/></w:p>'))
    src = tmp_path / "поля.docx"
    doc.save(src)
    result = _process(tmp_path, monkeypatch, src)
    text = _package_text(result)
    assert "SWIFT" not in text
    for code in FIELD_CODES:
        assert code in text


def test_person_inside_field_argument_is_still_anonymized():
    from office_drawingml import anonymize_xml_part

    part = (
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:fldSimple w:instr=\'MERGEFIELD "{PERSON}" \\* MERGEFORMAT\'/></w:hdr>'
    ).encode("utf-8")
    out, count, _rel = anonymize_xml_part(part, lambda t: (t.replace(PERSON, "[ФИО_1]"), t.count(PERSON)))
    assert count == 1 and PERSON.encode() not in out
    assert b"MERGEFIELD" in out and b"MERGEFORMAT" in out


def test_docx_comment_is_restored(tmp_path):
    doc = Document()
    run = doc.add_paragraph("Клиент: [ФИО_1]").runs[0]
    doc.add_comment(run, text="Уточнить у [ФИО_1]", author="Автор 1")
    src = tmp_path / "примечание_cleaned.docx"
    doc.save(src)
    restorer = DocumentRestorer({"[ФИО_1]": PERSON})
    restorer._verify_document = lambda _p: None
    ok, message = restorer.restore_docx(src, tmp_path / "r.docx")
    assert ok, message
    with zipfile.ZipFile(tmp_path / "r.docx") as zf:
        comments = zf.read("word/comments.xml").decode("utf-8")
    assert f"Уточнить у {PERSON}" in comments


def test_docx_chart_outside_charts_folder_is_anonymized(tmp_path, monkeypatch):
    from tests.test_docx_package_coverage import _add_part

    doc = Document()
    doc.add_paragraph("Диаграмма")
    src = tmp_path / "диаграмма.docx"
    doc.save(src)
    chart = (
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        f'<c:strCache><c:pt idx="0"><c:v>{PERSON}</c:v></c:pt></c:strCache></c:chartSpace>'
    )
    _add_part(
        src, "word/chart_sales.xml", chart,
        "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart", "rIdChart9",
    )
    assert PERSON not in _package_text(_process(tmp_path, monkeypatch, src))


def test_xlsx_literal_chart_label_is_restored(tmp_path):
    from openpyxl.chart import BarChart, Reference, Series
    from openpyxl.chart.series import SeriesLabel

    wb = Workbook()
    ws = wb.active
    ws.append(["[ФИО_1]", 10])
    chart = BarChart()
    series = Series(Reference(ws, min_col=2, min_row=1), title="x")
    series.tx = SeriesLabel(v="[ФИО_1]")
    chart.series.append(series)
    ws.add_chart(chart, "D2")
    src = tmp_path / "книга_cleaned.xlsx"
    wb.save(src)
    restorer = DocumentRestorer({"[ФИО_1]": PERSON})
    restorer._verify_document = lambda _p: None
    ok, message = restorer.restore_excel(src, tmp_path / "r.xlsx")
    assert ok, message
    assert "[ФИО_1]" not in _package_text(tmp_path / "r.xlsx")
