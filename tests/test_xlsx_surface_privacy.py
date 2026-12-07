# -*- coding: utf-8 -*-
"""XLSX: ПДн вне ячеек — колонтитулы, авторы комментариев, проверка данных,
тексты диаграмм — не попадают в результат и восстанавливаются по дешифратору."""

from __future__ import annotations

import json
import zipfile

from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.worksheet.datavalidation import DataValidation

from tests.test_pptx_and_text_anonymization import _build_test_backend

PERSON = "Иванов Иван Иванович"
HEADERS = ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter")


def _book(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Лист"
    ws["A1"] = f"Клиент: {PERSON}"
    ws["B1"] = 1
    for name in HEADERS:
        item = getattr(ws, name)
        item.left.text = PERSON
        item.center.text = f"Исп. {PERSON} &P"
    ws["A1"].comment = Comment(f"Позвонить: {PERSON}", PERSON)
    validation = DataValidation(
        type="list", formula1=f'"{PERSON},нет"', promptTitle=PERSON, prompt=f"Спросить: {PERSON}",
        errorTitle=PERSON, error=f"Ошибся: {PERSON}",
    )
    ws.add_data_validation(validation)
    validation.add("C1")
    by_reference = DataValidation(type="list", formula1="$A$1:$A$2")
    ws.add_data_validation(by_reference)
    by_reference.add("D1")
    chart = BarChart()
    chart.title = f"Отчёт: {PERSON}"
    chart.x_axis.title = PERSON
    chart.y_axis.title = PERSON
    chart.add_data(Reference(ws, min_col=2, min_row=1), titles_from_data=False)
    ws.add_chart(chart, "E3")
    src = tmp_path / "книга.xlsx"
    wb.save(src)
    return src


def _process(tmp_path, monkeypatch, src, **flags):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    for key, value in flags.items():
        setattr(api, key, value)
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    return out


def _package(path):
    with zipfile.ZipFile(path) as zf:
        return {n: zf.read(n).decode("utf-8", "ignore") for n in zf.namelist()}


def _result(tmp_path, monkeypatch):
    out = _process(tmp_path, monkeypatch, _book(tmp_path))
    [result] = list(out.glob("*.xlsx"))
    return out, result


def test_headers_and_footers_are_anonymized_and_codes_survive(tmp_path, monkeypatch):
    _, result = _result(tmp_path, monkeypatch)
    ws = load_workbook(result).active
    for name in HEADERS:
        item = getattr(ws, name)
        assert "Иванов" not in f"{item.left.text}{item.center.text}", name
        assert item.left.text.startswith("[ФИО"), name
        assert item.center.text.endswith("&[Page]") or item.center.text.endswith("&P"), name


def test_data_validation_messages_and_literal_list_are_anonymized(tmp_path, monkeypatch):
    _, result = _result(tmp_path, monkeypatch)
    literal, by_reference = load_workbook(result).active.data_validations.dataValidation
    for attr in ("prompt", "promptTitle", "error", "errorTitle", "formula1"):
        assert "Иванов" not in getattr(literal, attr), attr
    assert literal.formula1.startswith('"[ФИО') and literal.formula1.endswith(',нет"')
    assert by_reference.formula1 == "$A$1:$A$2"


def test_comment_author_is_neutral(tmp_path, monkeypatch):
    _, result = _result(tmp_path, monkeypatch)
    comment = load_workbook(result).active["A1"].comment
    assert comment.author == "Автор 1"
    assert "Иванов" not in comment.text and comment.text.count("[ФИО") == 1


def test_chart_titles_are_anonymized_and_references_survive(tmp_path, monkeypatch):
    _, result = _result(tmp_path, monkeypatch)
    parts = _package(result)
    charts = "".join(v for n, v in parts.items() if n.startswith("xl/charts/"))
    assert charts and "Иванов" not in charts
    assert "'Лист'!$B$1" in charts.replace("&apos;", "'")


def test_no_part_of_the_package_keeps_the_name(tmp_path, monkeypatch):
    _, result = _result(tmp_path, monkeypatch)
    assert [n for n, v in _package(result).items() if "Иванов" in v] == []


def test_working_copy_for_batch_reconciliation_is_also_clean(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    api.save_markdown = True
    api.process_single_file(
        str(_book(tmp_path)), set(), set(), batch_mapping={}, batch_entity_seen={},
        defer_decoder=True, output_dir=out,
    )
    assert [n for n, v in _package(api._last_reconcile_temp).items() if "Иванов" in v] == []


def test_threaded_comment_parts_do_not_reach_the_result(tmp_path, monkeypatch):
    src = _book(tmp_path)
    with zipfile.ZipFile(src, "a") as zf:
        zf.writestr("xl/persons/person.xml", f'<personList><person displayName="{PERSON}"/></personList>')
        zf.writestr("xl/threadedComments/threadedComment1.xml",
                    f"<ThreadedComments><threadedComment><text>{PERSON}</text></threadedComment></ThreadedComments>")
    out = _process(tmp_path, monkeypatch, src)
    [result] = list(out.glob("*.xlsx"))
    names = _package(result)
    assert not [n for n in names if "persons" in n or "threadedComment" in n]


def test_long_replacement_respects_excel_limits_without_cutting_a_token(tmp_path, monkeypatch):
    wb = Workbook()
    ws = wb.active
    validation = DataValidation(type="whole", promptTitle="Ввод для Ли Ян Ли Ян Ли Ян")
    ws.add_data_validation(validation)
    validation.add("A1")
    src = tmp_path / "limits.xlsx"
    wb.save(src)
    api = _build_test_backend(monkeypatch, {"Ли Ян": "PERSON"})
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    [result] = list(out.glob("*.xlsx"))
    [validation] = load_workbook(result).active.data_validations.dataValidation
    title = validation.promptTitle
    assert len(title) <= 32 and "Ли Ян" not in title
    assert title.count("[") == title.count("]")


def test_restore_returns_headers_validation_comment_and_chart(tmp_path, monkeypatch):
    from document_restorer import DocumentRestorer

    out, result = _result(tmp_path, monkeypatch)
    [decoder] = list(out.glob("*ешифратор*.json"))
    restorer = DocumentRestorer(json.loads(decoder.read_text(encoding="utf-8")))
    restorer._verify_document = lambda _path: None
    restored = tmp_path / "restored.xlsx"
    ok, message = restorer.restore_excel(result, restored)
    assert ok, message
    ws = load_workbook(restored).active
    assert ws.oddHeader.left.text == PERSON
    literal = ws.data_validations.dataValidation[0]
    assert literal.prompt == f"Спросить: {PERSON}" and literal.formula1 == f'"{PERSON},нет"'
    assert PERSON in ws["A1"].comment.text
    charts = "".join(v for n, v in _package(restored).items() if n.startswith("xl/charts/"))
    assert PERSON in charts


def test_values_recognised_only_through_table_context_are_masked_outside_cells(tmp_path, monkeypatch):
    wb = Workbook()
    ws = wb.active
    ws.append(["Полное наименование ИП", "Сумма"])
    ws.append(["ИП Сидоров", 5])
    ws.oddHeader.left.text = "ИП Сидоров"
    ws.oddHeader.right.text = "Реестр: Сидоров"
    chart = BarChart()
    chart.title = "Сидоров"
    chart.add_data(Reference(ws, min_col=2, min_row=2), titles_from_data=False)
    chart.set_categories(Reference(ws, min_col=1, min_row=2))
    ws.add_chart(chart, "D3")
    validation = DataValidation(type="list", formula1='"ИП Сидоров,нет"')
    ws.add_data_validation(validation)
    validation.add("C1")
    src = tmp_path / "реестр.xlsx"
    wb.save(src)
    out = _process(tmp_path, monkeypatch, src)  # детектор «Сидоров» не знает
    [result] = list(out.glob("*.xlsx"))
    assert "Сидоров" not in load_workbook(result).active["A2"].value
    assert [n for n, v in _package(result).items() if "Сидоров" in v] == []


def test_whole_header_stays_within_excel_limit_and_keeps_codes(tmp_path, monkeypatch):
    wb = Workbook()
    ws = wb.active
    for part in ("left", "center", "right"):
        getattr(ws.oddHeader, part).text = "Ли Ян; " * 11 + "&P"
    src = tmp_path / "header.xlsx"
    wb.save(src)
    api = _build_test_backend(monkeypatch, {"Ли Ян": "PERSON"})
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    [result] = list(out.glob("*.xlsx"))
    item = load_workbook(result).active.oddHeader
    packed = str(item)
    assert len(packed) <= 255 and "Ли Ян" not in packed
    assert packed.count("[") == packed.count("]")
    assert not packed.rstrip().endswith("&")
    assert item.left.text and item.left.text.startswith("[ФИО")
