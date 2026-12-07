# -*- coding: utf-8 -*-
"""Пакетный режим: имена подпапок, повторное применение имён из других
документов к диаграммам и alt-text, имена тем оформления."""

from __future__ import annotations

import json
import zipfile

from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference

from batch_reconcile import reconcile_docx, reconcile_pptx, reconcile_xlsx
from document_restorer import META_KEY
from folder_pipeline import FolderAnonymizationPipeline
from privacy_audit import clean_file_metadata
from tests.test_pptx_and_text_anonymization import _build_test_backend

PERSON = "Иванов Иван Иванович"
MAPPING = {
    "[ФИО_1]": {"type": "PER", "original": PERSON},
    "[ФИО_2]": {"type": "PER", "original": "Света"},
    "[ОРГ_1]": {"type": "ORG", "original": "Ромашка"},
}

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"


def _chart():
    return (
        f'<c:chartSpace xmlns:c="{C}" xmlns:a="{A}"><c:chart><c:title><c:tx><c:rich><a:p>'
        f"<a:r><a:t>Отчёт: Иванов Иван </a:t></a:r><a:r><a:t>Иванович, Ромашка</a:t></a:r></a:p></c:rich></c:tx>"
        f'</c:title><c:cat><c:strCache><c:pt idx="0"><c:v>Света</c:v></c:pt>'
        f'<c:pt idx="1"><c:v>света мало</c:v></c:pt></c:strCache></c:cat></c:chart></c:chartSpace>'
    )


def _zip(path, parts):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return path


def _read(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name).decode("utf-8")


def _assert_chart_reconciled(xml):
    assert PERSON not in xml and "Иванов Иван" not in xml
    assert "Отчёт: [ФИО_1], Ромашка" in xml
    assert ">[ФИО_2]<" in xml and "света мало" in xml


def test_docx_chart_and_alt_text_get_names_found_elsewhere(tmp_path):
    body = (
        f'<w:document xmlns:w="{W}" xmlns:wp="{WP}"><w:body><w:p><w:r><w:t>света достаточно</w:t></w:r>'
        f'<w:r><w:drawing><wp:inline><wp:docPr id="1" name="Рисунок" descr="Фото: {PERSON}"/></wp:inline>'
        f"</w:drawing></w:r></w:p></w:body></w:document>"
    )
    path = _zip(tmp_path / "a.docx", {"word/document.xml": body, "word/charts/chart1.xml": _chart()})
    assert reconcile_docx(path, MAPPING) >= 3
    _assert_chart_reconciled(_read(path, "word/charts/chart1.xml"))
    document = _read(path, "word/document.xml")
    assert 'descr="Фото: [ФИО_1]"' in document and "света достаточно" in document


def test_pptx_chart_and_alt_text_get_names_found_elsewhere(tmp_path):
    slide = (
        f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:pic><p:nvPicPr>'
        f'<p:cNvPr id="2" name="Фото" descr="{PERSON}"/></p:nvPicPr></p:pic></p:spTree></p:cSld></p:sld>'
    )
    path = _zip(tmp_path / "a.pptx", {"ppt/slides/slide1.xml": slide, "ppt/charts/chart1.xml": _chart()})
    assert reconcile_pptx(path, MAPPING) >= 3
    _assert_chart_reconciled(_read(path, "ppt/charts/chart1.xml"))
    assert 'descr="[ФИО_1]"' in _read(path, "ppt/slides/slide1.xml")


def test_xlsx_chart_and_header_get_names_found_elsewhere(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws["A1"] = 1
    ws.oddHeader.left.text = "света достаточно"
    chart = BarChart()
    chart.title = f"Отчёт: {PERSON}"
    chart.add_data(Reference(ws, min_col=1, min_row=1), titles_from_data=False)
    ws.add_chart(chart, "C3")
    path = tmp_path / "a.xlsx"
    wb.save(path)
    assert reconcile_xlsx(path, MAPPING) >= 1
    xml = _read(path, "xl/charts/chart1.xml")
    assert PERSON not in xml and "Отчёт: [ФИО_1]" in xml
    assert load_workbook(path).active.oddHeader.left.text == "света достаточно"


def _folder(tmp_path, monkeypatch, subdirs, relative_files):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON", "Петров П.П": "PERSON"})
    root = tmp_path / "Дело"
    for subdir in subdirs:
        (root / subdir).mkdir(parents=True, exist_ok=True)
    for relative in relative_files:
        doc = Document()
        doc.add_paragraph(f"Клиент: {PERSON}")
        doc.save(root / relative)
    result = FolderAnonymizationPipeline(api).process(root)
    assert not result.errors, result.errors
    return root, result


def test_subfolder_names_have_no_person(tmp_path, monkeypatch):
    sub = f"{PERSON}/Переписка"
    root, result = _folder(tmp_path, monkeypatch, [sub], [f"{sub}/письмо.docx", f"{sub}/ответ.docx"])
    relative = [p.relative_to(result.output_dir) for p in result.output_files]
    assert len(relative) == 2
    assert all("Иванов" not in str(p) for p in relative)
    parents = {p.parent for p in relative}
    assert len(parents) == 1
    top, nested = parents.pop().parts
    assert top.startswith("[ФИО") and nested == "Переписка"
    assert not [p for p in result.output_dir.rglob("*") if "Иванов" in p.name]
    body = Document(result.output_files[0]).paragraphs[0].text
    assert top in body, "папка и текст используют один токен"
    mapping = json.loads(result.decoder_path.read_text(encoding="utf-8"))
    assert all("Иванов" not in d["path"] for d in mapping[META_KEY]["documents"])


def test_ordinary_folder_names_with_dots_are_kept(tmp_path, monkeypatch):
    _, result = _folder(tmp_path, monkeypatch, ["Акты v.2", "a_b"], ["Акты v.2/х.docx", "a_b/х.docx"])
    assert sorted(p.parent.name for p in result.output_files) == ["a_b", "Акты v.2"]


def test_folder_names_that_mask_to_the_same_text_stay_separate(tmp_path, monkeypatch):
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    monkeypatch.setattr(api, "safe_output_dir_name", lambda name, *a, **k: ("одно", 1), raising=True)
    root = tmp_path / "Дело"
    for sub in ("первая", "вторая"):
        (root / sub).mkdir(parents=True)
        doc = Document()
        doc.add_paragraph("Текст")
        doc.save(root / sub / "х.docx")
    result = FolderAnonymizationPipeline(api).process(root)
    assert sorted(p.parent.name for p in result.output_files) == ["одно", "одно_2"]


THEME = (
    f'<a:theme xmlns:a="{A}" name="Тема {PERSON}"><a:themeElements>'
    f'<a:clrScheme name="{PERSON}"><a:dk1/></a:clrScheme><a:fontScheme name="{PERSON}"/>'
    f'<a:fmtScheme name="{PERSON}"/></a:themeElements><a:extLst><a:ext uri="x">'
    f'<t:themeFamily xmlns:t="http://schemas.microsoft.com/office/thememl/2012/main" name="Тема {PERSON}"/>'
    f"</a:ext></a:extLst></a:theme>"
)


def test_theme_names_are_neutral_in_every_office_format(tmp_path):
    for suffix, folder in ((".pptx", "ppt"), (".docx", "word"), (".xlsx", "xl")):
        src = _zip(tmp_path / f"a{suffix}", {f"{folder}/theme/theme1.xml": THEME})
        out = tmp_path / f"b{suffix}"
        report = clean_file_metadata(src, out)
        assert not report.error
        xml = _read(out, f"{folder}/theme/theme1.xml")
        assert "Иванов" not in xml
        assert 'name="Office Theme"' in xml and "<a:dk1/>" in xml


def test_docx_restore_returns_chart_and_alt_text(tmp_path):
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from document_restorer import DocumentRestorer

    doc = Document()
    doc.add_paragraph("Клиент: [ФИО_1]")
    chart = Part(PackURI("/word/charts/chart1.xml"),
                 "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
                 _chart().replace("Света", "[ФИО_1]").encode("utf-8"), doc.part.package)
    doc.part.relate_to(chart, RELATIONSHIP_TYPE.CHART)
    src = tmp_path / "a.docx"
    doc.save(src)
    restorer = DocumentRestorer({"[ФИО_1]": PERSON})
    restorer._verify_document = lambda _path: None
    ok, message = restorer.restore_docx(src, tmp_path / "b.docx")
    assert ok, message
    assert f">{PERSON}<" in _read(tmp_path / "b.docx", "word/charts/chart1.xml")
    assert Document(tmp_path / "b.docx").paragraphs[0].text == f"Клиент: {PERSON}"


def test_read_only_fallback_directory_name_has_no_person(tmp_path, monkeypatch):
    import folder_pipeline

    api = _build_test_backend(monkeypatch, {PERSON: "PERSON"})
    root = tmp_path / PERSON
    root.mkdir()
    doc = Document()
    doc.add_paragraph("Текст")
    doc.save(root / "х.docx")
    home = tmp_path / "home"
    monkeypatch.setattr(folder_pipeline.Path, "home", classmethod(lambda cls: home))
    original_touch = folder_pipeline.Path.touch

    def touch(self, *args, **kwargs):
        if self.name.startswith(".docxdodyr_write_test_") and self.parent.name == PERSON:
            raise PermissionError("read-only")
        return original_touch(self, *args, **kwargs)

    monkeypatch.setattr(folder_pipeline.Path, "touch", touch)
    result = FolderAnonymizationPipeline(api).process(root)
    assert "Иванов" not in result.output_dir.name
    assert result.output_dir.parent == home / "Downloads" / "DOCXdodyr_Output"
