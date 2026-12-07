# -*- coding: utf-8 -*-
"""DOCX: ПДн во вложенных таблицах, врезках/SDT колонтитулов и сносок,
диаграммах, SmartArt, замещающем тексте и кодах полей не должны уходить в результат.
Все документы синтетические."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from PIL import Image

from tests.test_pptx_and_text_anonymization import _build_test_backend

PERSON = "Иванов Иван Иванович"
COMPANY = "ООО Ромашка"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_DECLS = (
    nsdecls("w", "wp", "a")
    + ' xmlns:v="urn:schemas-microsoft-com:vml"'
    + ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
)


def _textbox_paragraph(text: str):
    return parse_xml(
        f'<w:p {_NS_DECLS}><w:r><mc:AlternateContent>'
        f'<mc:Choice Requires="wps"><w:drawing><wp:anchor distT="0" distB="0" distL="0" distR="0" '
        f'simplePos="0" relativeHeight="1" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
        f'<wp:simplePos x="0" y="0"/><wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH>'
        f'<wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="100" cy="100"/><wp:wrapNone/><wp:docPr id="10" name="Врезка"/>'
        f'<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        f'<wps:wsp xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:txbx>'
        f'<w:txbxContent><w:p><w:r><w:t>Конфиденциально: {text}</w:t></w:r></w:p></w:txbxContent>'
        f'</wps:txbx><wps:bodyPr/></wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>'
        f'<mc:Fallback><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>Конфиденциально: {text}'
        f'</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>'
        f'</mc:AlternateContent></w:r></w:p>'
    )


def _sdt_block(text: str):
    return parse_xml(
        f'<w:sdt {nsdecls("w")}><w:sdtPr><w:alias w:val="Исполнитель"/></w:sdtPr><w:sdtContent>'
        f'<w:p><w:r><w:t>Исполнитель: {text}</w:t></w:r></w:p></w:sdtContent></w:sdt>'
    )


def _png() -> io.BytesIO:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, format="PNG")
    buf.seek(0)
    return buf


def _package_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return "\n".join(
            zf.read(name).decode("utf-8", errors="ignore")
            for name in zf.namelist() if name.endswith((".xml", ".rels"))
        )


def _add_part(path: Path, part: str, data: str, content_type: str, rel_type: str, rel_id: str,
              owner_rels: str = "word/_rels/document.xml.rels", target: str | None = None,
              extra: dict[str, bytes] | None = None) -> None:
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            payload = zin.read(info.filename)
            if info.filename == "[Content_Types].xml":
                extension = b'' if b'Extension="xlsx"' in payload else (
                    b'<Default Extension="xlsx" ContentType="application/'
                    b'vnd.openxmlformats-officedocument.spreadsheetml.sheet"/>')
                payload = payload.replace(
                    b"</Types>",
                    extension + f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>'.encode())
            elif info.filename == owner_rels:
                payload = payload.replace(
                    b"</Relationships>",
                    f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target or part[5:]}"/>'
                    f'</Relationships>'.encode())
            zout.writestr(info, payload)
        zout.writestr(part, data)
        for name, payload in (extra or {}).items():
            zout.writestr(name, payload)
    tmp.replace(path)


def _process(tmp_path, monkeypatch, src: Path) -> Path:
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON", COMPANY: "ORGANIZATION"})
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    api.process_single_file(str(src), set(), set(), output_dir=out_dir)
    [result] = [p for p in out_dir.glob("*.docx")]
    return result


def test_nested_tables_two_levels_are_anonymized(tmp_path, monkeypatch):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "Реквизиты сторон"
    inner = outer.cell(0, 1).add_table(rows=1, cols=1)
    inner.cell(0, 0).text = f"Заказчик: {PERSON}"
    deepest = inner.cell(0, 0).add_table(rows=1, cols=1)
    deepest.cell(0, 0).text = f"Поставщик: {COMPANY}"
    src = tmp_path / "nested.docx"
    doc.save(src)

    text = _package_text(_process(tmp_path, monkeypatch, src))
    assert PERSON not in text
    assert COMPANY not in text
    assert "Заказчик: [ФИО" in text


def test_textbox_and_sdt_in_header_and_footer_are_anonymized(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Основной текст")
    header = doc.sections[0].header
    header._element.append(_textbox_paragraph(PERSON))
    header._element.append(_sdt_block(PERSON))
    footer = doc.sections[0].footer
    footer._element.append(_sdt_block(COMPANY))
    nested = footer.add_table(rows=1, cols=1, width=doc.sections[0].page_width)
    nested.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = PERSON
    src = tmp_path / "header.docx"
    doc.save(src)

    text = _package_text(_process(tmp_path, monkeypatch, src))
    assert PERSON not in text
    assert COMPANY not in text


def test_textbox_and_sdt_in_footnotes_are_anonymized(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Текст со сноской")
    src = tmp_path / "notes.docx"
    doc.save(src)
    footnotes = (
        f'<w:footnotes {_NS_DECLS}>'
        f'<w:footnote w:id="1"><w:p><w:r><w:t>Сноска</w:t></w:r></w:p>'
        f'<w:sdt><w:sdtContent><w:p><w:r><w:t>{PERSON}</w:t></w:r></w:p></w:sdtContent></w:sdt>'
        f'</w:footnote></w:footnotes>'
    )
    _add_part(src, "word/footnotes.xml", footnotes,
              "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "rId900")

    text = _package_text(_process(tmp_path, monkeypatch, src))
    assert PERSON not in text


def test_alt_text_and_field_codes_are_anonymized(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph().add_run().add_picture(_png())
    doc_pr = doc.element.body.xpath(".//wp:docPr")[0]
    doc_pr.set("descr", f"Скан паспорта {PERSON}")
    doc_pr.set("title", f"Паспорт {PERSON}")
    para = doc.add_paragraph()
    para._p.append(parse_xml(
        f'<w:r {nsdecls("w")}><w:fldChar w:fldCharType="begin"/></w:r>'))
    para._p.append(parse_xml(
        f'<w:r {nsdecls("w")}><w:instrText xml:space="preserve"> AUTHOR "{PERSON}" </w:instrText></w:r>'))
    para._p.append(parse_xml(f'<w:r {nsdecls("w")}><w:fldChar w:fldCharType="end"/></w:r>'))
    src = tmp_path / "alt.docx"
    doc.save(src)

    text = _package_text(_process(tmp_path, monkeypatch, src))
    assert PERSON not in text
    assert "Скан паспорта [ФИО" in text


def test_chart_and_smartart_text_is_anonymized_and_workbook_removed(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Диаграмма ниже")
    src = tmp_path / "chart.docx"
    doc.save(src)
    chart = (
        f'<c:chartSpace xmlns:c="{C_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}"><c:chart><c:title><c:tx><c:rich>'
        f'<a:bodyPr/><a:p><a:r><a:t>Выручка {COMPANY}</a:t></a:r></a:p></c:rich></c:tx></c:title>'
        f'<c:plotArea><c:barChart><c:ser><c:cat><c:strRef><c:f>Лист1!$A$2</c:f><c:strCache><c:ptCount val="1"/>'
        f'<c:pt idx="0"><c:v>{PERSON}</c:v></c:pt></c:strCache></c:strRef></c:cat></c:ser></c:barChart>'
        f'</c:plotArea></c:chart><c:externalData r:id="rId1"/></c:chartSpace>'
    )
    chart_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/package" '
        'Target="../embeddings/Microsoft_Excel_Worksheet1.xlsx"/></Relationships>'
    )
    _add_part(src, "word/charts/chart1.xml", chart,
              "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart", "rId901",
              extra={"word/charts/_rels/chart1.xml.rels": chart_rels.encode(),
                     "word/embeddings/Microsoft_Excel_Worksheet1.xlsx": PERSON.encode("utf-8")})
    smartart = (
        f'<dgm:dataModel xmlns:dgm="{DGM_NS}" xmlns:a="{A_NS}"><dgm:ptLst><dgm:pt modelId="1"><dgm:t><a:bodyPr/>'
        f'<a:p><a:r><a:t>Руководитель {PERSON}</a:t></a:r></a:p></dgm:t></dgm:pt></dgm:ptLst></dgm:dataModel>'
    )
    _add_part(src, "word/diagrams/data1.xml", smartart,
              "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/diagramData", "rId902")

    result = _process(tmp_path, monkeypatch, src)
    text = _package_text(result)
    assert PERSON not in text
    assert COMPANY not in text
    with zipfile.ZipFile(result) as zf:
        names = zf.namelist()
        assert not any(n.startswith("word/embeddings/") for n in names)
        assert b"externalData" not in zf.read("word/charts/chart1.xml")


def test_restore_reaches_nested_tables_and_header_textboxes(tmp_path):
    from document_restorer import DocumentRestorer

    doc = Document()
    doc.add_paragraph("Основной текст")
    outer = doc.add_table(rows=1, cols=1)
    outer.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = "Заказчик: [ФИО_1]"
    doc.sections[0].header._element.append(_textbox_paragraph("[ФИО_1]"))
    doc.sections[0].header._element.append(_sdt_block("[ФИО_1]"))
    src = tmp_path / "cleaned.docx"
    doc.save(src)
    out = tmp_path / "restored.docx"
    restorer = DocumentRestorer({"[ФИО_1]": PERSON})
    restorer._verify_document = lambda _path: None  # привязка дешифратора проверяется отдельными тестами
    ok, _msg = restorer.restore_docx(src, out)
    assert ok
    text = _package_text(out)
    assert "[ФИО_1]" not in text
    assert f"Заказчик: {PERSON}" in text


def test_split_field_codes_simple_fields_and_vml_alt_text_in_footnotes(tmp_path, monkeypatch):
    doc = Document()
    para = doc.add_paragraph()
    para._p.append(parse_xml(
        f'<w:fldSimple {nsdecls("w")} w:instr=\' AUTHOR "{PERSON}" \'><w:r><w:t>автор</w:t></w:r></w:fldSimple>'))
    doc.add_paragraph()._p.append(parse_xml(
        f'<w:r {_NS_DECLS} xmlns:o="urn:schemas-microsoft-com:office:office"><w:pict>'
        f'<v:shape alt="Подпись {PERSON}"><v:imagedata o:title="{PERSON}"/></v:shape></w:pict></w:r>'))
    src = tmp_path / "fields.docx"
    doc.save(src)
    half = PERSON.split(" ", 1)
    footnotes = (
        f'<w:footnotes {_NS_DECLS}><w:footnote w:id="1"><w:p>'
        f'<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> AUTHOR "{half[0]} </w:instrText></w:r>'
        f'<w:r><w:instrText xml:space="preserve">{half[1]}" </w:instrText></w:r>'
        f'<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f'<w:r><w:drawing><wp:inline><wp:docPr id="5" name="Фото" descr="Фото {PERSON}"/></wp:inline></w:drawing></w:r>'
        f'</w:p></w:footnote></w:footnotes>'
    )
    _add_part(src, "word/footnotes.xml", footnotes,
              "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "rId900")

    text = _package_text(_process(tmp_path, monkeypatch, src))
    assert PERSON not in text
    assert f'{half[0]} </w:instrText>' not in text


def test_chart_ex_multilevel_categories_and_chart_user_shapes_are_anonymized(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Диаграммы")
    src = tmp_path / "charts.docx"
    doc.save(src)
    chart = (
        f'<c:chartSpace xmlns:c="{C_NS}" xmlns:a="{A_NS}"><c:chart><c:plotArea><c:barChart><c:ser>'
        f'<c:cat><c:multiLvlStrRef><c:f>Лист1!$A$2:$B$2</c:f><c:multiLvlStrCache><c:ptCount val="1"/>'
        f'<c:lvl><c:pt idx="0"><c:v>{PERSON}</c:v></c:pt></c:lvl></c:multiLvlStrCache></c:multiLvlStrRef></c:cat>'
        f'<c:val><c:numRef><c:f>Лист1!$C$2</c:f><c:numCache><c:ptCount val="1"/><c:pt idx="0"><c:v>42</c:v></c:pt>'
        f'</c:numCache></c:numRef></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    _add_part(src, "word/charts/chart1.xml", chart,
              "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart", "rId901")
    cx = "http://schemas.microsoft.com/office/drawing/2014/chartex"
    chart_ex = (
        f'<cx:chartSpace xmlns:cx="{cx}"><cx:chartData><cx:data id="0"><cx:strDim type="cat">'
        f'<cx:lvl ptCount="1"><cx:pt idx="0">{COMPANY}</cx:pt></cx:lvl></cx:strDim>'
        f'<cx:numDim type="val"><cx:lvl ptCount="1"><cx:pt idx="0">7</cx:pt></cx:lvl></cx:numDim>'
        f'</cx:data></cx:chartData></cx:chartSpace>'
    )
    _add_part(src, "word/charts/chartEx1.xml", chart_ex,
              "application/vnd.ms-office.chartex+xml",
              "http://schemas.microsoft.com/office/2014/relationships/chartEx", "rId902")
    shapes = (
        f'<c:userShapes xmlns:c="{C_NS}" xmlns:a="{A_NS}" '
        f'xmlns:cdr="http://schemas.openxmlformats.org/drawingml/2006/chartDrawing"><cdr:relSizeAnchor>'
        f'<cdr:sp><cdr:txBody><a:p><a:r><a:t>Подпись {PERSON}</a:t></a:r></a:p></cdr:txBody></cdr:sp>'
        f'</cdr:relSizeAnchor></c:userShapes>'
    )
    _add_part(src, "word/drawings/drawing1.xml", shapes,
              "application/vnd.openxmlformats-officedocument.drawingml.chartshapes+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chartUserShapes", "rId903")

    result = _process(tmp_path, monkeypatch, src)
    text = _package_text(result)
    assert PERSON not in text
    assert COMPANY not in text
    with zipfile.ZipFile(result) as zf:
        assert b"<c:v>42</c:v>" in zf.read("word/charts/chart1.xml")


def test_glossary_building_blocks_are_dropped(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Текст")
    src = tmp_path / "glossary.docx"
    doc.save(src)
    glossary = (
        f'<w:glossaryDocument {nsdecls("w")}><w:docParts><w:docPart><w:docPartBody>'
        f'<w:p><w:r><w:t>Подпись: {PERSON}</w:t></w:r></w:p></w:docPartBody></w:docPart></w:docParts>'
        f'</w:glossaryDocument>'
    )
    _add_part(src, "word/glossary/document.xml", glossary,
              "application/vnd.openxmlformats-officedocument.wordprocessingml.document.glossary+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/glossaryDocument", "rId904",
              target="glossary/document.xml")

    result = _process(tmp_path, monkeypatch, src)
    assert PERSON not in _package_text(result)
    Document(result)


def test_footnotes_and_comments_are_anonymized_even_when_policy_keeps_them(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("Текст со сноской")
    src = tmp_path / "keep.docx"
    doc.save(src)
    footnotes = (
        f'<w:footnotes {_NS_DECLS}><w:footnote w:id="1"><w:p><w:r><w:t>Подписант: Иванов </w:t></w:r>'
        f'<w:r><w:t>Иван Иванович</w:t></w:r></w:p></w:footnote></w:footnotes>'
    )
    _add_part(src, "word/footnotes.xml", footnotes,
              "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
              "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "rId900")
    api = _build_test_backend(monkeypatch, {PERSON: "PERSON", COMPANY: "ORGANIZATION"})
    api.hidden_data_policy = {**api._default_hidden_data_policy(), "footnotes": "keep", "comments": "keep"}
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    api.process_single_file(str(src), set(), set(), output_dir=out_dir)
    [result] = list(out_dir.glob("*.docx"))

    with zipfile.ZipFile(result) as zf:
        notes = zf.read("word/footnotes.xml").decode("utf-8")
    assert "Иванов" not in notes and "Иванович" not in notes
    assert "Подписант: [ФИО" in notes
