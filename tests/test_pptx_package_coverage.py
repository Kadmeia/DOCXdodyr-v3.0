# -*- coding: utf-8 -*-
"""PPTX: обезличивание всех текстовых частей пакета и безопасное восстановление.

Синтетический пакет собирается из сырого XML: python-pptx не требуется.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from lxml import etree

from presentation_anonymizer import anonymize_pptx, restore_pptx

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P188 = "http://schemas.microsoft.com/office/powerpoint/2018/8/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
P14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"

PERSON = "Иванов Иван Иванович"
COMPANY = "ООО Ромашка"


def _fake_anonymize(text: str):
    replaced = text.replace(PERSON, "[ФИО_1]").replace(COMPANY, "[Организация_1]")
    count = (text.count(PERSON) + text.count(COMPANY))
    return replaced, count, [f"замен: {count}"] if count else []


def _sp(text: str, descr: str = "") -> str:
    descr_attr = f' descr="{descr}" title="{descr}"' if descr else ""
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Shape"{descr_attr}/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
        f'<p:txBody><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>'
    )


def _slide_like(root_tag: str, body: str) -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:{root_tag} xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{R}" xmlns:mc="{MC}" xmlns:p14="{P14}" '
        f'mc:Ignorable="p14"><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:{root_tag}>'
    )


def _build_pptx(path: Path) -> Path:
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/></Types>'
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            '</Relationships>'
        ),
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{P}"/>',
        "ppt/slides/slide1.xml": _slide_like("sld", _sp(f"Докладчик: {PERSON}", descr=f"Фото {PERSON}")),
        "ppt/slideLayouts/slideLayout1.xml": _slide_like("sldLayout", _sp(f"Для: {COMPANY}")),
        "ppt/slideMasters/slideMaster1.xml": _slide_like("sldMaster", _sp(f"Подготовил {PERSON}")),
        "ppt/handoutMasters/handoutMaster1.xml": _slide_like("handoutMaster", _sp(f"Раздатка {COMPANY}")),
        "ppt/notesMasters/notesMaster1.xml": _slide_like("notesMaster", _sp(f"Мастер заметок {COMPANY}")),
        "ppt/comments/modernComment_100_1.xml": (
            f'<p188:cmLst xmlns:a="{A}" xmlns:p188="{P188}"><p188:cm id="{{1}}" authorId="{{A}}">'
            f'<p188:txBody><a:bodyPr/><a:p><a:r><a:t>Проверь {PERSON}</a:t></a:r></a:p></p188:txBody>'
            f'</p188:cm></p188:cmLst>'
        ),
        "ppt/authors.xml": (
            f'<p188:authorLst xmlns:p188="{P188}"><p188:author id="{{A}}" name="Петров Пётр" '
            f'initials="ПП" userId="petrov@example.invalid" providerId="AD"/></p188:authorLst>'
        ),
        "ppt/commentAuthors.xml": (
            f'<p:cmAuthorLst xmlns:p="{P}"><p:cmAuthor id="0" name="Петров Пётр" initials="ПП" '
            f'lastIdx="1" clrIdx="0"/></p:cmAuthorLst>'
        ),
        "ppt/comments/comment1.xml": (
            f'<p:cmLst xmlns:p="{P}"><p:cm authorId="0" idx="1"><p:text>Позвонить {PERSON}</p:text></p:cm></p:cmLst>'
        ),
        "ppt/charts/chart1.xml": (
            f'<c:chartSpace xmlns:c="{C}" xmlns:a="{A}" xmlns:r="{R}"><c:chart><c:title><c:tx><c:rich><a:bodyPr/>'
            f'<a:p><a:r><a:t>Выручка {COMPANY}</a:t></a:r></a:p></c:rich></c:tx></c:title>'
            f'<c:plotArea><c:barChart><c:ser><c:tx><c:strRef><c:f>Лист1!$B$1</c:f><c:strCache><c:ptCount val="1"/>'
            f'<c:pt idx="0"><c:v>{PERSON}</c:v></c:pt></c:strCache></c:strRef></c:tx>'
            f'<c:val><c:numRef><c:numCache><c:pt idx="0"><c:v>42</c:v></c:pt></c:numCache></c:numRef></c:val>'
            f'</c:ser></c:barChart></c:plotArea></c:chart><c:externalData r:id="rId1"/></c:chartSpace>'
        ),
        "ppt/charts/_rels/chart1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/package" '
            'Target="../embeddings/Microsoft_Excel_Worksheet1.xlsx"/></Relationships>'
        ),
        "ppt/diagrams/data1.xml": (
            f'<dgm:dataModel xmlns:dgm="{DGM}" xmlns:a="{A}"><dgm:ptLst><dgm:pt modelId="1"><dgm:t><a:bodyPr/>'
            f'<a:p><a:r><a:t>Руководитель {PERSON}</a:t></a:r></a:p></dgm:t></dgm:pt></dgm:ptLst></dgm:dataModel>'
        ),
        "ppt/theme/theme1.xml": f'<a:theme xmlns:a="{A}" name="Тема {COMPANY}"/>',
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
        zf.writestr("ppt/embeddings/Microsoft_Excel_Worksheet1.xlsx", b"PK\x05\x06" + b"\0" * 18)
    return path


def _package_text(path: Path, *, skip_theme: bool = True) -> str:
    chunks = []
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if skip_theme and name.startswith("ppt/theme/"):
                continue
            if name.endswith((".xml", ".rels")):
                chunks.append(zf.read(name).decode("utf-8"))
    return "\n".join(chunks)


def test_all_text_parts_of_presentation_are_anonymized(tmp_path):
    src = _build_pptx(tmp_path / "deck.pptx")
    out = tmp_path / "deck_cleaned.pptx"
    total, _logs, _text = anonymize_pptx(src, out, _fake_anonymize)
    assert total >= 9
    text = _package_text(out)
    assert PERSON not in text
    assert COMPANY not in text
    for token in ("[ФИО_1]", "[Организация_1]"):
        assert token in text


def test_comment_authors_are_neutralized(tmp_path):
    out = tmp_path / "deck_cleaned.pptx"
    anonymize_pptx(_build_pptx(tmp_path / "deck.pptx"), out, _fake_anonymize)
    text = _package_text(out)
    assert "Петров" not in text
    assert "ПП" not in text
    assert "petrov@example.invalid" not in text


def test_chart_embedded_workbook_is_removed_with_its_relationship(tmp_path):
    out = tmp_path / "deck_cleaned.pptx"
    anonymize_pptx(_build_pptx(tmp_path / "deck.pptx"), out, _fake_anonymize)
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        chart = zf.read("ppt/charts/chart1.xml")
        rels = zf.read("ppt/charts/_rels/chart1.xml.rels").decode("utf-8")
    assert not any(name.startswith("ppt/embeddings/") for name in names)
    assert b"externalData" not in chart
    assert "embeddings" not in rels
    # Числовой кэш диаграммы не меняется.
    assert b"<c:v>42</c:v>" in chart


def test_namespace_prefixes_and_mc_ignorable_survive(tmp_path):
    out = tmp_path / "deck_cleaned.pptx"
    anonymize_pptx(_build_pptx(tmp_path / "deck.pptx"), out, _fake_anonymize)
    with zipfile.ZipFile(out) as zf:
        slide = zf.read("ppt/slides/slide1.xml").decode("utf-8")
        for name in zf.namelist():
            if name.endswith(".xml"):
                etree.fromstring(zf.read(name))
    assert "ns0:" not in slide
    assert 'mc:Ignorable="p14"' in slide
    assert "<p:sld" in slide


def test_restore_pptx_escapes_xml_special_characters(tmp_path):
    out = tmp_path / "deck_cleaned.pptx"
    anonymize_pptx(_build_pptx(tmp_path / "deck.pptx"), out, _fake_anonymize)
    restored = tmp_path / "deck_restored.pptx"
    value = 'Иванов & Партнёры <"АО">'
    ok, _msg = restore_pptx(out, restored, {"[ФИО_1]": value, "[Организация_1]": "Рога & Копыта"})
    assert ok
    with zipfile.ZipFile(restored) as zf:
        assert zf.testzip() is None
        for name in zf.namelist():
            if name.endswith(".xml"):
                etree.fromstring(zf.read(name))
        slide = etree.fromstring(zf.read("ppt/slides/slide1.xml"))
        layout = etree.fromstring(zf.read("ppt/slideLayouts/slideLayout1.xml"))
    texts = [t.text for t in slide.iter(f"{{{A}}}t")]
    assert f"Докладчик: {value}" in texts
    c_nv = next(slide.iter(f"{{{P}}}cNvPr"))
    assert c_nv.get("descr") == f"Фото {value}"
    assert "Для: Рога & Копыта" in [t.text for t in layout.iter(f"{{{A}}}t")]


def test_restore_pptx_reports_failure_on_broken_xml(tmp_path):
    src = tmp_path / "broken.pptx"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", "<p:sld xmlns:p='x'><unclosed>[ФИО_1]</p:sld>")
    ok, msg = restore_pptx(src, tmp_path / "out.pptx", {"[ФИО_1]": "Иванов"})
    assert not ok
    assert not (tmp_path / "out.pptx").exists()
    assert re.search("ошибк", msg, re.I)


def test_backend_pptx_output_passes_hidden_policy_and_metadata_cleanup(tmp_path, monkeypatch):
    from tests.test_pptx_and_text_anonymization import _build_test_backend, _create_sample_pptx

    api = _build_test_backend(monkeypatch)
    src = _create_sample_pptx(tmp_path / "deck.pptx", text=PERSON)
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>Петров Пётр</dc:creator>'
        '<cp:lastModifiedBy>Петров Пётр</cp:lastModifiedBy></cp:coreProperties>'
    )
    with zipfile.ZipFile(src, "a") as zf:
        zf.writestr("docProps/core.xml", core)
        zf.writestr("docProps/app.xml", '<Properties xmlns="x"><Company>ООО Тест</Company></Properties>')
        zf.writestr("ppt/commentAuthors.xml",
                    f'<p:cmAuthorLst xmlns:p="{P}"><p:cmAuthor id="0" name="Петров Пётр" initials="ПП"/></p:cmAuthorLst>')
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert api.process_single_file(str(src), set(), set(), output_dir=out_dir) > 0
    [result] = list(out_dir.glob("*.pptx"))
    text = _package_text(result)
    assert "Петров" not in text
    assert "ООО Тест" not in text
    assert PERSON not in text


def test_metadata_cleanup_refuses_unknown_binary_format(tmp_path):
    from privacy_audit import clean_file_metadata

    src = tmp_path / "file.bin"
    src.write_bytes(b"\0synthetic")
    report = clean_file_metadata(src, tmp_path / "out.bin")
    assert report.error
    assert not (tmp_path / "out.bin").exists()


def test_hidden_policy_leaves_no_dangling_relationship_ids_in_slides(tmp_path):
    from hidden_data import apply_hidden_data_policy

    src = tmp_path / "ole.pptx"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("[Content_Types].xml",
                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                    '<Default Extension="xml" ContentType="application/xml"/></Types>')
        zf.writestr("ppt/slides/slide1.xml", _slide_like(
            "sld",
            '<p:sp><p:txBody><a:p><a:r><a:rPr><a:hlinkClick r:id="rId2"/></a:rPr><a:t>ссылка</a:t></a:r></a:p>'
            '</p:txBody></p:sp><p:graphicFrame><a:graphic><a:graphicData><p:oleObj r:id="rId3"/>'
            '</a:graphicData></a:graphic></p:graphicFrame>'))
        zf.writestr("ppt/slides/_rels/slide1.xml.rels",
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
                    'Target="https://example.invalid" TargetMode="External"/>'
                    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject" '
                    'Target="../embeddings/oleObject1.bin"/></Relationships>')
        zf.writestr("ppt/embeddings/oleObject1.bin", b"synthetic")
    out = tmp_path / "out.pptx"
    apply_hidden_data_policy(src, out, {"embedded_objects": "remove", "external_links": "remove"})
    with zipfile.ZipFile(out) as zf:
        slide = zf.read("ppt/slides/slide1.xml").decode("utf-8")
        assert not any(n.startswith("ppt/embeddings/") for n in zf.namelist())
    assert 'r:id="rId2"' not in slide and 'r:id="rId3"' not in slide
    assert "ссылка" in slide
    assert 'mc:Ignorable="p14"' in slide


def test_text_attributes_and_vml_parts_are_anonymized():
    from office_drawingml import anonymize_xml_part

    def transform(text):
        return text.replace("Иванов", "[ФИО_1]"), text.count("Иванов")

    slide = (
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:cSld name="Слайд Иванов"><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="2" name="Иванов.jpg"/>'
        '</p:nvSpPr><p:txBody><a:p><a:r><a:rPr><a:hlinkClick r:id="" action="ppaction://hlinksldjump" '
        'tooltip="Иванов"/></a:rPr><a:t>ссылка</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
    ).encode("utf-8")
    out, count, _ = anonymize_xml_part(slide, transform)
    assert b"\xd0\x98\xd0\xb2\xd0\xb0\xd0\xbd\xd0\xbe\xd0\xb2" not in out and count == 3

    vml = (
        '<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">'
        '<v:shape alt="Иванов"><v:imagedata o:title="Иванов"/></v:shape></xml>'
    ).encode("utf-8")
    out, count, _ = anonymize_xml_part(vml, transform)
    assert "Иванов".encode("utf-8") not in out and count == 2


def test_chart_ex_text_is_anonymized_and_its_workbook_removed():
    from office_drawingml import anonymize_xml_part

    def transform(text):
        return text.replace("Иванов", "[ФИО_1]"), text.count("Иванов")

    chart = (
        '<cx:chartSpace xmlns:cx="http://schemas.microsoft.com/office/drawing/2014/chartex" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<cx:chartData><cx:externalData r:id="rId1"/><cx:data id="0"><cx:strDim type="cat"><cx:lvl ptCount="1">'
        '<cx:pt idx="0">Иванов</cx:pt></cx:lvl></cx:strDim></cx:data></cx:chartData></cx:chartSpace>'
    ).encode("utf-8")
    out, count, rel = anonymize_xml_part(chart, transform)
    assert rel == "rId1" and count == 1
    assert b"externalData" not in out
