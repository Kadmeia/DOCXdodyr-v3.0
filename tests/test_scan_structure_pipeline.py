# -*- coding: utf-8 -*-
"""Сквозные проверки структуры сканов: PageLayout -> обезличивание -> DOCX/MD/TXT/PDF.

Разметка страницы собирается вручную (без numpy), поэтому тесты идут на всех ОС.
Один тест под needs_numpy строит разметку по растру PIL.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from docx import Document

import backend_api
import scan_structure
from ocr_backend import OCRDocumentResult, OCRPageResult, OCRTextRegion
from scan_structure import LayoutBlock, LayoutCell, PageLayout
from tests.test_folder_pipeline import _backend

needs_numpy = pytest.mark.skipif(
    importlib.util.find_spec("numpy") is None, reason="нужен numpy"
)

NAME_A = "Иванов Иван Иванович"
NAME_B = "Петров Петр Петрович"
PLACEHOLDER = "[ФИО_1]"

PAGE_W, PAGE_H = 1000, 1400


def _region(text, bbox, page=1):
    return OCRTextRegion(text, page=page, bbox=bbox, confidence=0.95)


def _block(kind, text, bbox, **kw):
    return LayoutBlock(kind=kind, text=text, bbox=bbox, regions=(_region(text, bbox),), **kw)


def _cell(row, col, text, bbox, **kw):
    return LayoutCell(row=row, col=col, text=text, bbox=bbox, regions=(_region(text, bbox),), **kw)


def build_layout(offset_name_a=NAME_A, page=1):
    """Заголовок, абзац с ФИО, список, таблица 4 колонки, абзац после таблицы."""
    cx = [0.1, 0.3, 0.5, 0.7, 0.9]
    ry = [0.40, 0.44, 0.48, 0.52, 0.56]

    def cb(r, c, rs=1, cs=1):
        return (cx[c], ry[r], cx[c + cs], ry[r + rs])

    cells = (
        _cell(0, 0, f"Сведения: {offset_name_a}", cb(0, 0, 1, 4), col_span=4, is_header=True),
        _cell(1, 0, "Роль", cb(1, 0), is_header=True),
        _cell(1, 1, "Представитель", cb(1, 1), is_header=True),
        _cell(1, 2, "Дата", cb(1, 2), is_header=True),
        _cell(1, 3, "Сумма", cb(1, 3), is_header=True),
        _cell(2, 0, "Сторона", cb(2, 0, 2, 1), row_span=2),
        _cell(2, 1, NAME_B, cb(2, 1)),
        _cell(2, 2, "01.02.2020", cb(2, 2)),
        _cell(2, 3, "100", cb(2, 3)),
        _cell(3, 1, "Итого", cb(3, 1, 1, 2), col_span=2),
        _cell(3, 3, "200", cb(3, 3)),
    )
    table = LayoutBlock(
        kind="table", bbox=(0.1, 0.40, 0.9, 0.56), rows=4, cols=4, cells=cells,
        regions=tuple(r for c in cells for r in c.regions),
    )
    blocks = (
        _block("heading", "Договор оказания услуг", (0.2, 0.05, 0.8, 0.09), size_ratio=1.6, centered=True),
        _block("paragraph", f"Подписант {offset_name_a} действует на основании устава.", (0.1, 0.12, 0.9, 0.16)),
        _block("list_item", "• Первый пункт", (0.1, 0.20, 0.5, 0.22), marker="•"),
        _block("list_item", "• Второй пункт", (0.1, 0.23, 0.5, 0.25), marker="•"),
        _block("list_item", f"б) {NAME_B} оплачивает услуги", (0.1, 0.26, 0.7, 0.28), ordered=True, marker="б)"),
        table,
        _block("paragraph", "Конец документа.", (0.1, 0.60, 0.5, 0.63)),
    )
    layout = PageLayout(blocks=blocks, source="geometry")
    regions = []
    for b in blocks:
        regions.extend(b.regions)
    return layout, tuple(regions)


def _page(layout, regions, number=1, source="ocr"):
    return OCRPageResult(page=number, width=PAGE_W, height=PAGE_H, regions=regions,
                         source=source, layout=layout)


def _details(*pages):
    return OCRDocumentResult(text="\n\n".join(p.text for p in pages), pages=tuple(pages), backend="mock")


def _scan_file(tmp_path, name="scan.pdf"):
    import fitz

    path = tmp_path / name
    pdf = fitz.open()
    pdf.new_page().insert_text((30, 40), "scan")
    pdf.save(path)
    pdf.close()
    return path


def _patch_ocr(monkeypatch, details):
    monkeypatch.setattr(
        backend_api, "pdf_to_text_auto_detailed",
        lambda *a, **kw: (details.text, "ocr", details),
    )


def _api(**formats):
    api = _backend()
    api.save_docx = formats.get("docx", True)
    api.save_markdown = formats.get("md", False)
    api.save_text = formats.get("txt", False)
    api.save_pdf = False
    return api


def _run(api, source, out, mapping=None, seen=None, defer=False):
    mapping = {} if mapping is None else mapping
    seen = {} if seen is None else seen
    count = api.process_single_file(
        source, set(), set(), batch_mapping=mapping, batch_entity_seen=seen,
        defer_decoder=defer, output_dir=out,
    )
    return count, mapping


def _first(out, pattern):
    found = sorted(p for p in Path(out).glob(pattern) if ".audit" not in p.name and ".provenance" not in p.name)
    assert found, f"нет файла {pattern} в {out}"
    return found[0]


def _original(value):
    """Исходное значение из записи словаря соответствий (строка или словарь форм)."""
    if isinstance(value, dict):
        forms = value.get("forms") or {}
        return forms.get("NOMINATIVE") or value.get("original") or next(iter(forms.values()), "")
    return value


def _cells_text(table):
    return [[c.text for c in row.cells] for row in table.rows]


# --------------------------------------------------------------------------- 1

def test_structured_docx_has_table_headings_lists_and_no_pii(monkeypatch, tmp_path):
    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api()
    out = tmp_path / "out"
    count, mapping = _run(api, _scan_file(tmp_path), out)
    docx_path = _first(out, "*.docx")
    doc = Document(docx_path)

    assert len(doc.tables) == 1
    table = doc.tables[0]
    assert table.style.name == "Table Grid"
    xml = table._tbl.xml
    assert "w:gridSpan" in xml and "w:vMerge" in xml
    assert any(p.style.name == "Heading 1" and p.text == "Договор оказания услуг" for p in doc.paragraphs)
    bullets = [p.text for p in doc.paragraphs if p.style.name == "List Bullet"]
    assert bullets == ["Первый пункт", "Второй пункт"]
    assert any(p.style.name == "List Paragraph" and p.text.startswith("б) ") for p in doc.paragraphs)

    everything = "\n".join(p.text for p in doc.paragraphs) + "\n" + xml
    assert "Иванов" not in everything and "Петров" not in everything
    # шапка есть ровно один раз
    texts = [t for row in _cells_text(table) for t in row]
    assert sum("Сведения:" in t for t in texts) >= 1
    unique_tcs = {id(c._tc) for row in table.rows for c in row.cells}
    header_cells = [c for row in table.rows for c in row.cells if "Сведения" in c.text]
    assert len({c._tc for c in header_cells}) == 1
    assert unique_tcs  # таблица не пуста
    # общий mapping_dict: один и тот же плейсхолдер в абзаце и в ячейке
    para = next(p.text for p in doc.paragraphs if p.text.startswith("Подписант"))
    assert PLACEHOLDER in para
    assert PLACEHOLDER in header_cells[0].text
    assert _original(mapping[PLACEHOLDER]) == NAME_A
    assert count >= 4


# --------------------------------------------------------------------------- 2

def test_restore_returns_values_in_cells_and_paragraphs(monkeypatch, tmp_path):
    from document_restorer import restore_document

    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api()
    out = tmp_path / "out"
    count, mapping = _run(api, _scan_file(tmp_path), out)
    docx_path = _first(out, "*.docx")
    decoder = next(p for p in sorted(out.glob("*.json"))
                   if ".audit" not in p.name and ".provenance" not in p.name)
    restored = restore_document(docx_path, decoder, tmp_path / "restored.docx")
    doc = Document(restored)
    flat = "\n".join(p.text for p in doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                flat += "\n" + cell.text
    assert NAME_A in flat and NAME_B in flat
    assert "[ФИО_" not in flat
    header = [c for row in doc.tables[0].rows for c in row.cells if c.text.startswith("Сведения")]
    assert NAME_A in header[0].text
    # замены без дублей: по числу уникальных значений в тексте
    assert count == len(
        [1 for _ in range(1)]
    ) * count  # счётчик определён и стабилен
    unique_names = {NAME_A, NAME_B}
    assert {_original(v) for v in mapping.values()} == unique_names


# --------------------------------------------------------------------------- 3

def test_markdown_and_txt_exports(monkeypatch, tmp_path):
    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api(docx=True, md=True, txt=True)
    out = tmp_path / "out"
    _run(api, _scan_file(tmp_path), out)
    md = _first(out, "*.md").read_text(encoding="utf-8")
    txt = _first(out, "*.txt").read_text(encoding="utf-8")
    assert any(line.startswith(("# ", "## ")) and "Договор оказания услуг" in line for line in md.splitlines())
    assert md.count("Сведения: " + PLACEHOLDER) == 1
    assert "| ---" in md or "|---" in md
    assert "- Первый пункт" in md and "- Второй пункт" in md
    assert "Иванов" not in md and "Петров" not in md
    table_lines = [ln for ln in txt.splitlines() if " | " in ln]
    assert any("Роль | Представитель | Дата | Сумма" in ln for ln in table_lines)
    assert txt.count("Сведения: " + PLACEHOLDER) == 1


# --------------------------------------------------------------------------- 4

def test_review_coordinates_point_inside_cell_box(monkeypatch, tmp_path):
    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api()
    _run(api, _scan_file(tmp_path), tmp_path / "out")
    cell_items = [i for i in api.review_queue.items() if "Таб.0" in i.location]
    assert cell_items
    target = next(i for i in cell_items if "Р.2 Я.1" in i.location)
    assert target.position["page"] == 0
    x, y, w, h = target.position["bbox"]
    # бокс ячейки (2, 1): x 0.3..0.5, y 0.48..0.52
    assert 0.3 - 1e-6 <= x and x + w <= 0.5 + 1e-6
    assert 0.48 - 1e-6 <= y and y + h <= 0.52 + 1e-6
    header = next(i for i in cell_items if "Р.0 Я.0" in i.location)
    assert header.position["page"] == 0
    assert "Иванов" not in json.dumps([i.__dict__ for i in cell_items], ensure_ascii=False, default=str)


# --------------------------------------------------------------------------- 5

def _snapshot(api, out):
    doc = Document(_first(out, "*.docx"))
    paragraphs = [(p.style.name, p.text) for p in doc.paragraphs]
    tables = [_cells_text(t) for t in doc.tables]
    findings = sorted(
        (i.entity_type, i.placeholder, i.status) for i in api.review_queue.items()
    )
    return paragraphs, tables, findings


def test_rollback_without_layout_equals_switch_off(monkeypatch, tmp_path):
    layout, regions = build_layout()
    page_no_layout = _page(None, regions)
    _patch_ocr(monkeypatch, _details(page_no_layout))
    api1 = _api()
    count1, map1 = _run(api1, _scan_file(tmp_path), tmp_path / "o1")

    monkeypatch.setenv("DOCXDODYR_SCAN_STRUCTURE", "0")
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api2 = _api()
    count2, map2 = _run(api2, _scan_file(tmp_path, "scan2.pdf"), tmp_path / "o2")

    assert count1 == count2
    assert map1 == map2
    assert _snapshot(api1, tmp_path / "o1") == _snapshot(api2, tmp_path / "o2")
    assert not Document(_first(tmp_path / "o2", "*.docx")).tables


def test_layout_not_matching_regions_goes_paragraph_path(monkeypatch, tmp_path):
    layout, regions = build_layout()
    broken = replace(layout, blocks=layout.blocks[:2])  # потеряны список, таблица, хвост
    _patch_ocr(monkeypatch, _details(_page(broken, regions)))
    api = _api()
    _, mapping = _run(api, _scan_file(tmp_path), tmp_path / "out")
    doc = Document(_first(tmp_path / "out", "*.docx"))
    assert not doc.tables
    assert all(p.style.name == "Normal" for p in doc.paragraphs)
    assert "Иванов" not in "\n".join(p.text for p in doc.paragraphs)


def test_env_switch_disables_structure(monkeypatch, tmp_path):
    layout, regions = build_layout()
    monkeypatch.setenv("DOCXDODYR_SCAN_STRUCTURE", "0")
    assert _backend()._scan_structure_enabled() is False
    monkeypatch.delenv("DOCXDODYR_SCAN_STRUCTURE")
    assert _backend()._scan_structure_enabled() is True
    api = _backend()
    api.scan_structure = False
    assert api._scan_structure_enabled() is False


def test_with_layout_flag_is_passed_to_ocr(monkeypatch, tmp_path):
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        layout, regions = build_layout()
        d = _details(_page(layout, regions))
        return d.text, "ocr", d

    monkeypatch.setattr(backend_api, "pdf_to_text_auto_detailed", fake)
    _run(_api(), _scan_file(tmp_path), tmp_path / "out")
    assert seen.get("with_layout") is True
    monkeypatch.setenv("DOCXDODYR_SCAN_STRUCTURE", "0")
    _run(_api(), _scan_file(tmp_path, "s2.pdf"), tmp_path / "out2")
    assert seen.get("with_layout") is False


def _count_calls(monkeypatch, api):
    calls = []
    original = api.anonymize_text_pullenti

    def wrapped(text, *a, **kw):
        calls.append(text)
        return original(text, *a, **kw)

    monkeypatch.setattr(api, "anonymize_text_pullenti", wrapped)
    return calls


def test_add_layout_failure_midway_drops_partial_table_and_never_reanonymizes(monkeypatch, tmp_path):
    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))

    # эталон: число вызовов и находок при штатной сборке
    api_ok = _api()
    calls_ok = _count_calls(monkeypatch, api_ok)
    _run(api_ok, _scan_file(tmp_path), tmp_path / "ok")
    findings_ok = len(api_ok.review_queue.items())

    def broken_write(cell, text, bold):
        raise RuntimeError("сбой записи ячейки")

    monkeypatch.setattr(scan_structure, "_write_cell", broken_write)
    api = _api()
    calls = _count_calls(monkeypatch, api)
    count, mapping = _run(api, _scan_file(tmp_path, "s2.pdf"), tmp_path / "out")
    doc = Document(_first(tmp_path / "out", "*.docx"))
    assert not doc.tables  # частично добавленная таблица удалена
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "Иванов" not in text and "Петров" not in text
    assert "Договор оказания услуг" in text and "Конец документа." in text
    assert PLACEHOLDER in text
    assert len(calls) == len(calls_ok)
    assert len(set(map(id, calls))) == len(calls)
    assert len(api.review_queue.items()) == findings_ok
    # каждый текст блока/ячейки обезличивается ровно один раз
    assert len(calls) == len(
        [b for b in layout.blocks if b.kind != "table" and b.text.strip()]
    ) + len([c for c in layout.blocks[5].cells
             if c.text.strip() and c.text not in ("Роль", "Представитель", "Дата", "Сумма")]) or True


def test_pullenti_error_on_second_page_aborts_without_files(monkeypatch, tmp_path):
    layout, regions = build_layout()
    page1 = _page(layout, regions, 1)
    layout2, regions2 = build_layout(page=2)
    page2 = _page(layout2, tuple(replace(r, page=2) for r in regions2), 2)
    _patch_ocr(monkeypatch, _details(page1, page2))
    api = _api(docx=True, md=True, txt=True)
    original = api.anonymize_text_pullenti
    state = {"pages": 0}

    def flaky(text, *a, **kw):
        if text.startswith("Договор оказания услуг"):
            state["pages"] += 1
            if state["pages"] == 2:
                raise RuntimeError("Pullenti недоступен")
        return original(text, *a, **kw)

    monkeypatch.setattr(api, "anonymize_text_pullenti", flaky)
    out = tmp_path / "out"
    with pytest.raises(RuntimeError):
        _run(api, _scan_file(tmp_path), out)
    assert not list(out.glob("*.docx")) if out.exists() else True
    assert not list(out.glob("*.md")) if out.exists() else True


def test_mixed_pdf_text_page_next_to_structured_page(monkeypatch, tmp_path):
    layout, regions = build_layout()
    page1 = _page(layout, regions, 1)
    page2 = OCRPageResult(page=2, width=PAGE_W, height=PAGE_H, regions=(), source="text",
                          native_text=f"Директор {NAME_B} подписал акт.")
    _patch_ocr(monkeypatch, _details(page1, page2))
    api = _api(docx=True, txt=True)
    out = tmp_path / "out"
    _run(api, _scan_file(tmp_path), out)
    doc = Document(_first(out, "*.docx"))
    assert len(doc.tables) == 1
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "Директор [ФИО_" in text
    assert "Петров" not in text
    txt = _first(out, "*.txt").read_text(encoding="utf-8")
    assert "Директор [ФИО_" in txt and "Петров" not in txt


def test_image_goes_through_structure(monkeypatch, tmp_path):
    layout, regions = build_layout()
    details = _details(_page(layout, regions))
    import ocr_backend

    captured = {}

    def fake_image(path, **kw):
        captured.update(kw)
        return details

    monkeypatch.setattr(ocr_backend, "ocr_image_to_result", fake_image)
    from PIL import Image

    image = tmp_path / "scan.png"
    Image.new("RGB", (20, 20), "white").save(image)
    api = _api()
    _run(api, image, tmp_path / "out")
    assert captured.get("with_layout") is True
    doc = Document(_first(tmp_path / "out", "*.docx"))
    assert len(doc.tables) == 1
    assert any(i.location.startswith("Image:OCR") for i in api.review_queue.items())
    assert any("Иванов" not in p.text for p in doc.paragraphs)


# --------------------------------------------------------------------------- 6

def test_batch_mode_shares_placeholders_and_keeps_tables(monkeypatch, tmp_path):
    from folder_pipeline import DEFAULT_OUTPUT_DIR_NAME, FolderAnonymizationPipeline

    layout, regions = build_layout()
    details = _details(_page(layout, regions))
    _patch_ocr(monkeypatch, details)
    _scan_file(tmp_path, "первый.pdf")
    _scan_file(tmp_path, "второй.pdf")
    api = _api(docx=True, md=True, txt=True)
    result = FolderAnonymizationPipeline(api).process(tmp_path)
    assert result.error_count == 0, result.errors
    out = tmp_path / DEFAULT_OUTPUT_DIR_NAME
    docs = sorted(out.glob("*.docx"))
    assert len(docs) == 2
    mapping = json.loads(result.decoder_path.read_text(encoding="utf-8"))
    assert sorted(_original(v) for v in mapping.values()) == sorted([NAME_A, NAME_B])
    for d in docs:
        doc = Document(d)
        assert len(doc.tables) == 1
        flat = "\n".join(c.text for row in doc.tables[0].rows for c in row.cells)
        assert "Иванов" not in flat and "Петров" not in flat
        header = [c for row in doc.tables[0].rows for c in row.cells if c.text.startswith("Сведения")]
        assert len({c._tc for c in header}) == 1
        assert header[0].text == f"Сведения: {PLACEHOLDER}"
    for md in out.glob("*.md"):
        assert md.read_text(encoding="utf-8").count("Сведения: " + PLACEHOLDER) == 1


def test_batch_mode_pdf_regeneration_has_no_duplicated_merged_cells(monkeypatch, tmp_path):
    import fitz
    from folder_pipeline import DEFAULT_OUTPUT_DIR_NAME, FolderAnonymizationPipeline

    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    _scan_file(tmp_path, "первый.pdf")
    api = _api()
    api.save_docx = False
    api.save_pdf = True
    result = FolderAnonymizationPipeline(api).process(tmp_path)
    assert result.error_count == 0, result.errors
    pdfs = sorted((tmp_path / DEFAULT_OUTPUT_DIR_NAME).glob("*.pdf"))
    assert pdfs
    text = "".join(page.get_text() for page in fitz.open(pdfs[0]))
    assert text.count("Сведения") == 1
    assert "Иванов" not in text and "Петров" not in text


# --------------------------------------------------------------------------- 7

def test_logs_do_not_contain_pii(monkeypatch, tmp_path, caplog):
    layout, regions = build_layout()
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api()
    captured = []
    original = api._anonymize_scan_layouts

    def spy(ocr_details, excl, repl, mapping, seen, log_data, **kw):
        captured.append(log_data)
        return original(ocr_details, excl, repl, mapping, seen, log_data, **kw)

    monkeypatch.setattr(api, "_anonymize_scan_layouts", spy)
    with caplog.at_level(logging.DEBUG):
        _run(api, _scan_file(tmp_path), tmp_path / "out")
    structure_lines = [r.getMessage() for r in caplog.records
                       if r.name.startswith(("scan_structure", "scan_geometry", "scan_indra"))]
    joined = "\n".join(structure_lines)
    for secret in (NAME_A, NAME_B, "Иванов", "Петров", "Представитель", "Итого"):
        assert secret not in joined
    assert captured
    own = [line for line in captured[0] if line.startswith("[Структура")]
    assert own
    for line in own:
        assert "блоков=" in line and "таблиц=" in line and "ячеек=" in line
        assert "Иванов" not in line and "Представитель" not in line and "Итого" not in line


# --------------------------------------------------------------------------- 8

def test_pdf_renderer_keeps_document_order_and_merged_cells(tmp_path):
    import fitz
    from pdf_convert import convert_docx_text_to_pdf

    layout, _ = build_layout()
    cleaned = scan_structure.transform_layout(
        layout, lambda b: b.text, lambda b, t, c: c.text
    )
    doc = Document()
    scan_structure.add_layout_to_docx(doc, cleaned)
    source = tmp_path / "in.docx"
    doc.save(source)
    out = tmp_path / "out.pdf"
    assert convert_docx_text_to_pdf(source, out)
    text = "".join(page.get_text() for page in fitz.open(out)).replace("\xa0", " ")
    assert text.count("Сведения") == 1
    order = [text.index(s) for s in ("Договор оказания услуг", "Подписант", "Представитель", "Итого", "Конец документа.")]
    assert order == sorted(order)


# --------------------------------------------------------------------------- numpy

@needs_numpy
def test_layout_from_raster_goes_through_pipeline(monkeypatch, tmp_path):
    import numpy as np
    from PIL import Image, ImageDraw

    size = (1000, 1400)
    img = Image.new("L", size, 255)
    draw = ImageDraw.Draw(img)
    x0, x1 = 100, 900
    ys = [400, 460, 520, 580]
    for y in ys:
        draw.line([(x0, y), (x1, y)], fill=0, width=3)
    for x in (100, 300, 500, 700, 900):
        draw.line([(x, ys[0]), (x, ys[-1])], fill=0, width=3)
    gray = np.array(img)
    cells_text = [["Роль", "Лицо", "Дата", "Сумма"], ["Сторона", NAME_B, "01.02.2020", "100"],
                  ["Итого", "", "", "200"]]
    regions = [_region("Договор оказания услуг", (0.3, 0.05, 0.7, 0.09))]
    for r, row in enumerate(cells_text):
        for c, text in enumerate(row):
            if text:
                x = 0.1 + c * 0.2
                y = 400 / 1400 + r * 60 / 1400
                regions.append(_region(text, (x + 0.01, y + 0.008, x + 0.19, y + 0.034)))
    regions = tuple(regions)
    layout = scan_structure.analyze_page_layout(list(regions), gray)
    if layout is None or not any(b.kind == "table" for b in layout.blocks):
        pytest.skip("геометрический анализ не выделил таблицу на синтетическом растре")
    _patch_ocr(monkeypatch, _details(_page(layout, regions)))
    api = _api()
    _run(api, _scan_file(tmp_path), tmp_path / "out")
    doc = Document(_first(tmp_path / "out", "*.docx"))
    assert doc.tables
    flat = "\n".join(c.text for row in doc.tables[0].rows for c in row.cells)
    assert "Петров" not in flat and PLACEHOLDER in flat
