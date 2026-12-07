# -*- coding: utf-8 -*-
"""XLSX: ПДн в названиях листов обезличиваются, ссылки формул следуют за
переименованием, восстановление возвращает исходные названия."""

from __future__ import annotations

import json

from openpyxl import Workbook, load_workbook

from tests.test_pptx_and_text_anonymization import _build_test_backend
from xlsx_semantic import restore_sheet_title, sheet_token

PERSON = "Иванов Иван Иванович"


def _process(tmp_path, monkeypatch, src):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    out = tmp_path / "out"
    out.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out)
    [result] = [p for p in out.iterdir() if p.suffix in {".xlsx", ".xlsm"}]
    decoders = list(out.glob("*ешифратор*.json"))
    return result, decoders


def _book(tmp_path, name="книга.xlsx"):
    wb = Workbook()
    summary = wb.active
    summary.title = "Сводка"
    summary["A1"] = "Итого"
    summary["B1"] = f"='{PERSON}'!B2"
    client = wb.create_sheet(PERSON)
    client["A2"] = "Сумма"
    client["B2"] = 100
    src = tmp_path / name
    wb.save(src)
    return src


def test_sheet_title_with_person_name_is_masked_and_formula_follows(tmp_path, monkeypatch):
    result, _ = _process(tmp_path, monkeypatch, _book(tmp_path))
    wb = load_workbook(result)
    titles = wb.sheetnames
    assert PERSON not in titles
    assert "Иванов" not in "".join(titles)
    masked = titles[1]
    assert masked.startswith("(ФИО")
    assert wb["Сводка"]["B1"].value == f"='{masked}'!B2"


def test_sheet_token_is_legal_and_bounded():
    token = sheet_token("[ФИО_1]: отчёт/копия*?\\ " + "x" * 40)
    assert len(token) <= 31
    assert not set("[]:*?/\\") & set(token)
    assert token.startswith("(ФИО_1)")


def test_restore_sheet_title_uses_mapping():
    mapping = {"[ФИО_1]": PERSON, "[RU_ACCOUNT_1]": "40702810900000000001"}

    def apply(text):
        for key, value in mapping.items():
            text = text.replace(key, value)
        return text

    assert restore_sheet_title("(ФИО_1)", mapping, apply) == PERSON
    assert restore_sheet_title("Счёт (RU_ACCOUNT_1)", mapping, apply) == "Счёт 40702810900000000001"
    assert restore_sheet_title("(Скобки)", mapping, apply) == "(Скобки)"


def test_restore_excel_restores_sheet_titles_and_formulas(tmp_path, monkeypatch):
    from document_restorer import DocumentRestorer

    result, decoders = _process(tmp_path, monkeypatch, _book(tmp_path))
    assert decoders
    mapping = json.loads(decoders[0].read_text(encoding="utf-8"))
    restorer = DocumentRestorer(mapping)
    restorer._verify_document = lambda _path: None
    restored = tmp_path / "restored.xlsx"
    ok, _ = restorer.restore_excel(result, restored)
    assert ok
    wb = load_workbook(restored)
    assert wb.sheetnames == ["Сводка", PERSON]
    assert wb["Сводка"]["B1"].value == f"='{PERSON}'!B2"


def test_sheet_title_collision_keeps_xlsm_extension(tmp_path, monkeypatch):
    wb = Workbook()
    wb.active.title = PERSON
    wb.create_sheet("(ФИО_1)")
    src = tmp_path / "книга.xlsx"
    wb.save(src)
    result, _ = _process(tmp_path, monkeypatch, src)
    titles = load_workbook(result).sheetnames
    assert len(set(t.lower() for t in titles)) == 2
    assert PERSON not in titles
    assert result.suffix == ".xlsx"


def test_hyperlinks_validation_and_conditional_formatting_follow_renamed_sheet(tmp_path, monkeypatch):
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.worksheet.datavalidation import DataValidation

    src = _book(tmp_path)
    wb = load_workbook(src)
    summary = wb["Сводка"]
    summary["C1"] = "Перейти"
    summary["C1"].hyperlink = f"#'{PERSON}'!A1"
    summary["C1"].hyperlink.location = f"'{PERSON}'!A1"
    validation = DataValidation(type="list", formula1=f"'{PERSON}'!$A$2:$A$3")
    summary.add_data_validation(validation)
    validation.add("D1")
    summary.conditional_formatting.add("E1", FormulaRule(formula=[f"'{PERSON}'!$B$2>1"]))
    wb.save(src)

    result, _ = _process(tmp_path, monkeypatch, src)
    import zipfile
    with zipfile.ZipFile(result) as zf:
        text = "".join(zf.read(n).decode("utf-8", "ignore") for n in zf.namelist() if n.endswith(".xml"))
    assert PERSON not in text
    out = load_workbook(result)
    [new_title] = [t for t in out.sheetnames if t != "Сводка"]
    assert f"'{new_title}'!" in text.replace("&apos;", "'")


def test_chart_series_references_follow_renamed_sheet(tmp_path, monkeypatch):
    from openpyxl.chart import BarChart, Reference

    src = _book(tmp_path)
    wb = load_workbook(src)
    chart = BarChart()
    client = wb[PERSON]
    chart.add_data(Reference(client, min_col=2, min_row=2, max_row=2))
    chart.set_categories(Reference(client, min_col=1, min_row=2, max_row=2))
    wb["Сводка"].add_chart(chart, "D1")
    wb.save(src)

    result, _ = _process(tmp_path, monkeypatch, src)
    import zipfile
    with zipfile.ZipFile(result) as zf:
        charts = [n for n in zf.namelist() if n.startswith("xl/charts/")]
        text = "".join(zf.read(n).decode("utf-8", "ignore") for n in charts)
    assert charts and PERSON not in text
