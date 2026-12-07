# -*- coding: utf-8 -*-
"""Tests for the PDF structure-preserving mode engine (app/pdf_layout_redact.py)."""

from __future__ import annotations

import zlib
from pathlib import Path

import fitz
import pytest
from pypdf import PdfReader

import pdf_layout_redact as plr
from tests.pdf_layout_fixtures import PII_VALUES, jpeg_with_exif, make_contract_pdf

PLACEHOLDERS = {value: f"[ПДН_{i + 1}]" for i, value in enumerate(PII_VALUES)}


def _jobs_for(path: Path, values=PII_VALUES, skip_occurrence=None) -> dict:
    """Build PageJobs by locating every occurrence of each value in the page text."""
    jobs = {}
    with fitz.open(path) as doc:
        for index, page in enumerate(doc):
            tp = plr.extract_text_page(page)
            text = tp.text
            reps = []
            for value in values:
                start = 0
                occurrence = 0
                while True:
                    pos = text.find(value, start)
                    if pos < 0:
                        break
                    if skip_occurrence != (value, occurrence):
                        reps.append(plr.Replacement(pos, pos + len(value), PLACEHOLDERS[value]))
                    occurrence += 1
                    start = pos + len(value)
            reps.sort(key=lambda r: r.start)
            cleaned, cursor = [], 0
            for r in reps:
                cleaned.append(text[cursor:r.start])
                cleaned.append(r.placeholder)
                cursor = r.end
            cleaned.append(text[cursor:])
            jobs[index] = plr.PageJob("text", text, tuple(reps), "".join(cleaned))
    return jobs


def _all_text(path: Path) -> tuple[str, str, bytes]:
    with fitz.open(path) as doc:
        mu = "\n".join(p.get_text() for p in doc)
        raw = b""
        for xref in range(1, doc.xref_length()):
            raw += doc.xref_object(xref, compressed=False).encode("latin-1", "replace")
            if doc.xref_is_stream(xref):
                try:
                    raw += doc.xref_stream(xref) or b""
                except Exception:
                    pass
    py = "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)
    return mu, py, raw


def _flat(text: str) -> str:
    return plr.squash(text)


def test_extract_text_page_chars_align(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        tp = plr.extract_text_page(doc[0])
    assert len(tp.chars) == len(tp.text)
    assert "Сидоров Николай Викторович" in tp.text
    for ch, box in zip(tp.text, tp.chars):
        if ch == "\n":
            assert box.bbox is None


def test_redact_text_removes_pii_everywhere(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    dst = tmp_path / "out.pdf"
    report = plr.redact_pdf(src, dst, _jobs_for(src))
    assert report.pages_text == 1
    mu, py, raw = _all_text(dst)
    for value in PII_VALUES:
        assert _flat(value) not in _flat(mu)
        assert _flat(value) not in _flat(py)
        assert value.encode("utf-16-be") not in raw
    assert "[ПДН_2]" in mu
    with fitz.open(src) as a, fitz.open(dst) as b:
        assert any(t.row_count >= 7 for t in b[0].find_tables().tables)
        assert len(b[0].get_drawings()) >= len(a[0].get_drawings())
        # structure words survive
        for word in ("ДОГОВОР", "Перечень", "получателей", "Подписи", "Поставщик", "БИК"):
            assert word in b[0].get_text()


def test_dense_lines_keep_neighbours(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf", line_height=1.0)
    dst = tmp_path / "out.pdf"
    plr.redact_pdf(src, dst, _jobs_for(src))
    pii_words = {w for v in PII_VALUES for w in v.replace(",", " ").split()}
    with fitz.open(src) as a, fitz.open(dst) as b:
        before = [w[4].strip(",.()«»") for w in a[0].get_text("words")]
        after = {w[4].strip(",.()«»") for w in b[0].get_text("words")}
    lost = {w for w in before if w and w not in pii_words and w not in after}
    # «4510 12345N» table cells share the token "4510" with the passport value
    assert lost <= {"4510"}, lost


def test_wrapped_pii_single_placeholder(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        text = plr.extract_text_page(doc[0]).text
        # the passport in the paragraph wraps onto the next visual line
        assert len(doc[0].search_for("4510 123456")) >= 3
    dst = tmp_path / "out.pdf"
    jobs = _jobs_for(src, values=["4510 123456"])
    plr.redact_pdf(src, dst, jobs)
    mu, py, _ = _all_text(dst)
    assert _flat("4510 123456") not in _flat(mu)
    assert mu.count(PLACEHOLDERS["4510 123456"]) == len(jobs[0].replacements)
    assert text.count("4510 123456") == len(jobs[0].replacements)


def test_exclusion_occurrence_kept(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    dst = tmp_path / "out.pdf"
    value = "Сидоров Николай Викторович"
    plr.redact_pdf(src, dst, _jobs_for(src, values=[value], skip_occurrence=(value, 1)))
    mu, _, _ = _all_text(dst)
    assert _flat(mu).count(_flat(value)) == 1


def test_output_drops_catalog_objects(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        doc.set_toc([[1, "Сидоров Николай Викторович", 1]])
        doc[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(50, 50, 200, 60),
                            "uri": "mailto:sidorov@example.invalid"})
        doc.set_metadata({"author": "Сидоров Николай Викторович"})
        doc.set_xml_metadata("<x:xmpmeta xmlns:x='adobe:ns:meta/'>sidorov@example.invalid</x:xmpmeta>")
        doc.save(tmp_path / "rich.pdf")
    src = tmp_path / "rich.pdf"
    dst = tmp_path / "out.pdf"
    plr.redact_pdf(src, dst, _jobs_for(src))
    with fitz.open(dst) as doc:
        assert doc.get_toc() == []
        assert list(doc[0].get_links()) == []
        assert not any(doc.metadata.get(k) for k in ("author", "title", "subject", "keywords"))
        assert "sidorov" not in (doc.get_xml_metadata() or "")
    _, _, raw = _all_text(dst)
    assert b"sidorov@example.invalid" not in raw


def test_jpeg_exif_stripped(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        doc[0].insert_image(fitz.Rect(480, 770, 540, 810), stream=jpeg_with_exif())
        doc.save(tmp_path / "img.pdf")
    src = tmp_path / "img.pdf"
    dst = tmp_path / "out.pdf"
    plr.redact_pdf(src, dst, _jobs_for(src))
    with fitz.open(dst) as doc:
        images = doc[0].get_images(full=True)
        assert images
        for img in images:
            stream = doc.xref_stream_raw(img[0])
            assert b"Exif" not in stream
            assert b"SyntheticDescription" not in stream


def test_verification_failure_raises(tmp_path, monkeypatch):
    src = make_contract_pdf(tmp_path / "c.pdf")
    dst = tmp_path / "out.pdf"
    monkeypatch.setattr(plr, "_redact_text_page", lambda page, tp, job: 0)
    with pytest.raises(plr.LayoutModeError) as err:
        plr.redact_pdf(src, dst, _jobs_for(src))
    assert err.value.code == "leak_check"
    assert not dst.exists()


def test_squash():
    assert plr.squash("4510 12-34­56\n") == "451012" + "3456"
    assert plr.squash("ИВАНОВ") == plr.squash("иванов")


def test_module_has_no_forbidden_imports():
    source = Path(plr.__file__).read_text(encoding="utf-8")
    for name in ("pytesseract", "tesserocr", "import backend_api", "import ocr_backend", "import pdf_convert"):
        assert name not in source


# ----------------------------------------------------------------- eligibility & classification
def _variant(tmp_path, name, mutate):
    src = make_contract_pdf(tmp_path / f"{name}_src.pdf")
    path = tmp_path / f"{name}.pdf"
    with fitz.open(src) as doc:
        save_kwargs = mutate(doc) or {}
        doc.save(path, **save_kwargs)
    return path


def _encrypt(doc):
    return {"encryption": fitz.PDF_ENCRYPT_AES_256, "user_pw": "u", "owner_pw": "o"}


def _form(doc):
    widget = fitz.Widget()
    widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "name"
    widget.rect = fitz.Rect(400, 700, 500, 720)
    doc[0].add_widget(widget)


def _layers(doc):
    ocg = doc.add_ocg("hidden", on=False)
    doc[0].insert_text((60, 820), "Hidden Layer", fontname="helv", oc=ocg)


def _offpage(doc):
    doc[0].insert_text((60, 900), "Offpage Secret 12345", fontname="helv")


def _rotated(doc):
    doc[0].insert_text((560, 600), "Rotated Text", fontname="helv", rotate=90)


@pytest.mark.parametrize("name,mutate,code", [
    ("enc", _encrypt, "encrypted"),
    ("form", _form, "form"),
    ("ocg", _layers, "layers"),
    ("off", _offpage, "offpage_text"),
    ("rot", _rotated, "rotated_text"),
])
def test_eligibility_refusals(tmp_path, name, mutate, code):
    path = _variant(tmp_path, name, mutate)
    result = plr.check_eligibility(path)
    assert not result.ok
    # MuPDF cannot see text beyond the MediaBox; pypdf can, so it is refused as hidden text
    expected = {code, "hidden_text"} if code == "offpage_text" else {code}
    assert result.code in expected


def test_eligibility_signed(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        cat = doc.pdf_catalog()
        sig = doc.get_new_xref()
        doc.update_object(sig, "<< /FT /Sig /T (Signature1) /V << /ByteRange [0 1 2 3] >> >>")
        doc.xref_set_key(cat, "AcroForm", f"<< /Fields [{sig} 0 R] /SigFlags 3 >>")
        doc.save(tmp_path / "signed.pdf")
    result = plr.check_eligibility(tmp_path / "signed.pdf")
    assert (result.ok, result.code) == (False, "signed")


def test_eligibility_ok_for_plain_contract(tmp_path):
    assert plr.check_eligibility(make_contract_pdf(tmp_path / "c.pdf")) == plr.Eligibility(True, "ok")


def test_classify_pages(tmp_path):
    from tests.pdf_layout_fixtures import make_scan_pdf

    src = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(src, tmp_path / "s.pdf")
    with fitz.open() as doc:
        doc.insert_pdf(fitz.open(src))
        doc.insert_pdf(fitz.open(scan))
        logo = doc.new_page(width=595, height=842)
        logo.insert_text((60, 100), "Letter text with a logo", fontname="helv")
        logo.insert_image(fitz.Rect(380, 40, 545, 150), stream=jpeg_with_exif(120, 80))
        doc.new_page(width=595, height=842)  # blank
        small = doc.new_page(width=595, height=842)
        small.insert_image(fitz.Rect(100, 100, 300, 250), stream=jpeg_with_exif(120, 80))
        infos = plr.classify_pages(doc)
    assert [i.kind for i in infos] == ["text", "scan", "text", "empty", "scan"]
    assert infos[2].has_raster_inserts and not infos[0].has_raster_inserts


# ----------------------------------------------------------------- scans
SCAN_VALUES = ["Сидоров Николай Викторович", "sidorov@example.invalid", "40702810900000012345"]


def _scan_job(text_pdf: Path, values=SCAN_VALUES, numeric=False):
    """Mock OCR: one line per value, bbox taken from the text PDF geometry."""
    lines, reps, parts, cursor = [], [], [], 0
    with fitz.open(text_pdf) as doc:
        page = doc[0]
        for value in values:
            rect = page.search_for(value)[0]
            norm = (rect.x0 / page.rect.width, rect.y0 / page.rect.height,
                    rect.x1 / page.rect.width, rect.y1 / page.rect.height)
            if parts:
                cursor += 1
            lines.append(plr.OcrLine(cursor, cursor + len(value), norm))
            reps.append(plr.Replacement(cursor, cursor + len(value), PLACEHOLDERS[value], numeric))
            parts.append(value)
            cursor += len(value)
    text = "\n".join(parts)
    cleaned = "\n".join(PLACEHOLDERS[v] for v in values)
    return plr.PageJob("scan", text, tuple(reps), cleaned, tuple(lines)), lines


def test_scan_rebuilt_from_new_raster(tmp_path):
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    job, lines = _scan_job(text_pdf)
    calls = []
    dst = tmp_path / "out.pdf"
    report = plr.redact_pdf(scan, dst, {0: job}, reocr=lambda png: calls.append(png) or "Договор поставки")
    assert report.pages_scan == 1 and len(calls) == 1
    with fitz.open(scan) as a, fitz.open(dst) as b:
        src_xrefs = {img[0] for img in a[0].get_images()}
        images = b[0].get_images(full=True)
        assert len(images) == 1
        assert b.xref_stream_raw(images[0][0]) != a.xref_stream_raw(next(iter(src_xrefs)))
        pix = fitz.Pixmap(b, images[0][0])
        if pix.n > 1:
            pix = fitz.Pixmap(fitz.csGRAY, pix)
        for line in lines:
            x0, y0, x1, y1 = line.bbox
            px = [pix.pixel(int((x0 + (x1 - x0) * fx) * pix.width), int((y0 + (y1 - y0) * fy) * pix.height))[0]
                  for fx in (0.1, 0.5, 0.9) for fy in (0.3, 0.5, 0.7)]
            assert min(px) >= plr._PLAQUE_GREY - 2, px  # shaded plaque, no ink left
        assert "[ПДН_2]" in b[0].get_text()
        assert not any(s.get("type") == 3 for s in b[0].get_texttrace())


def test_scan_reocr_leak_widens_then_rolls_back(tmp_path):
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    job, _ = _scan_job(text_pdf)
    calls = []
    with pytest.raises(plr.LayoutModeError) as err:
        plr.redact_pdf(scan, tmp_path / "out.pdf", {0: job},
                       reocr=lambda png: calls.append(1) or "почта sidorov@example.invalid")
    assert err.value.code == "scan_verify"
    assert len(calls) == 2
    assert not (tmp_path / "out.pdf").exists()


def test_scan_without_geometry_refused(tmp_path):
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    job, _ = _scan_job(text_pdf)
    job = plr.PageJob("scan", job.text, job.replacements, job.cleaned,
                      tuple(plr.OcrLine(l.start, l.end, (0.0, 0.0, 1.0, 1.0)) for l in job.ocr_lines))
    with pytest.raises(plr.LayoutModeError) as err:
        plr.redact_pdf(scan, tmp_path / "out.pdf", {0: job}, reocr=lambda png: "")
    assert err.value.code == "ocr_geometry"


def test_scan_partial_line_keeps_label(tmp_path):
    """A name inside a longer OCR line paints only its share (+1 char margin)."""
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    with fitz.open(text_pdf) as doc:
        page = doc[0]
        label = page.search_for("Генеральный директор")[0]
    line_text = "Генеральный директор Сидоров Николай Викторович"
    w, h = 595.0, 842.0
    line = plr.OcrLine(0, len(line_text), (label.x0 / w, label.y0 / h, (label.x0 + 2.4 * label.width) / w, label.y1 / h))
    start = line_text.index("Сидоров")
    end = start + len("Сидоров")  # 7 of 47 characters: share below 0.5
    job = plr.PageJob("scan", line_text, (plr.Replacement(start, end, "[ФИО_1]"),),
                      line_text[:start] + "[ФИО_1]" + line_text[end:], (line,))
    plr.redact_pdf(scan, tmp_path / "out.pdf", {0: job}, reocr=lambda png: "")
    with fitz.open(tmp_path / "out.pdf") as b:
        pix = fitz.Pixmap(b, b[0].get_images()[0][0])
        if pix.n > 1:
            pix = fitz.Pixmap(fitz.csGRAY, pix)
        # the label region keeps dark pixels
        x0, y0, x1, y1 = (int(label.x0 / w * pix.width), int(label.y0 / h * pix.height),
                          int(label.x1 / w * pix.width), int(label.y1 / h * pix.height))
        dark = sum(1 for x in range(x0, x1, 2) for y in range(y0, y1, 2) if pix.pixel(x, y)[0] < 128)
        assert dark > 20


def test_text_fragments_as_ocr_lines_cover_each_visual_line(tmp_path):
    src = make_contract_pdf(tmp_path / "c.pdf")
    with fitz.open(src) as doc:
        page = doc[0]
        tp = plr.extract_text_page(page)
        start = tp.text.index("Сидоров Николай Викторович")
        rep = plr.Replacement(start, start + len("Сидоров Николай Викторович"), "[ФИО_1]")
        lines = plr.text_fragments_as_ocr_lines(tp, [rep], page.rect)
        assert lines
        assert min(l.start for l in lines) == rep.start and max(l.end for l in lines) == rep.end
        for line in lines:
            x0, y0, x1, y1 = line.bbox
            assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1
            assert y1 - y0 < 0.05  # one visual line, not the whole page


def _dark_share(pix, bbox):
    x0, y0, x1, y1 = bbox
    px = [pix.pixel(int((x0 + (x1 - x0) * fx) * pix.width), int((y0 + (y1 - y0) * fy) * pix.height))[0]
          for fx in (0.1, 0.3, 0.5, 0.7, 0.9) for fy in (0.3, 0.5, 0.7)]
    return min(px)


def test_scan_redetects_lines_missed_by_first_ocr(tmp_path):
    """Re-OCR may read a line the first OCR dropped: detect it and paint it too."""
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    job, _ = _scan_job(text_pdf)
    with fitz.open(text_pdf) as doc:
        r = doc[0].search_for("Подписи сторон")[0]
    w, h = 595.0, 842.0
    missed = "Кузнецова Анна Павловна"  # not among the job's values
    missed_line = plr.OcrLine(0, len(missed), (r.x0 / w, r.y0 / h, r.x1 / w, r.y1 / h))
    state = {"painted": False}

    def reocr(png):
        if state["painted"]:
            return "", ()
        return missed, (missed_line,)

    def redetect(text):
        if missed in text:
            state["painted"] = True
            return (plr.Replacement(0, len(missed), "[ФИО_9]"),)
        return ()

    dst = tmp_path / "out.pdf"
    plr.redact_pdf(scan, dst, {0: job}, reocr=reocr, redetect=redetect)
    with fitz.open(dst) as b:
        assert "[ФИО_9]" in b[0].get_text()
        pix = fitz.Pixmap(b, b[0].get_images()[0][0])
        if pix.n > 1:
            pix = fitz.Pixmap(fitz.csGRAY, pix)
        assert _dark_share(pix, missed_line.bbox) >= plr._PLAQUE_GREY - 2


def test_scan_redetect_that_never_converges_rolls_back(tmp_path):
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    job, _ = _scan_job(text_pdf)
    line = plr.OcrLine(0, 5, (0.1, 0.9, 0.2, 0.92))
    with pytest.raises(plr.LayoutModeError) as err:
        plr.redact_pdf(scan, tmp_path / "out.pdf", {0: job},
                       reocr=lambda png: ("Петров", (line,)),
                       redetect=lambda text: (plr.Replacement(0, 5, "[ФИО_1]"),))
    assert err.value.code == "scan_verify"
    assert not (tmp_path / "out.pdf").exists()


def test_verify_ignores_needles_inside_placeholders(tmp_path):
    """A replaced word may be part of a placeholder added by re-detection
    ("Паспорт" inside [СЕРИЯ_ПАСПОРТА_1]); that is not a leak."""
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "c.pdf")
    scan = make_scan_pdf(text_pdf, tmp_path / "s.pdf")
    with fitz.open(text_pdf) as doc:
        r = doc[0].search_for("Паспорт")[0]
        other = doc[0].search_for("Подписи сторон")[0]
    w, h = 595.0, 842.0
    line = plr.OcrLine(0, 7, (r.x0 / w, r.y0 / h, r.x1 / w, r.y1 / h))
    job = plr.PageJob("scan", "Паспорт", (plr.Replacement(0, 7, "[ПДН_9]"),), "[ПДН_9]", (line,))
    extra_line = plr.OcrLine(0, 14, (other.x0 / w, other.y0 / h, other.x1 / w, other.y1 / h))
    state = {"n": 0}

    def redetect(text):
        state["n"] += 1
        return (plr.Replacement(0, 14, "[СЕРИЯ_ПАСПОРТА_1]"),) if state["n"] == 1 else ()

    plr.redact_pdf(scan, tmp_path / "out.pdf", {0: job},
                   reocr=lambda png: ("Подписи сторон", (extra_line,)), redetect=redetect)
    with fitz.open(tmp_path / "out.pdf") as b:
        assert "[СЕРИЯ_ПАСПОРТА_1]" in b[0].get_text()


def test_placeholders_stay_inside_table_cells(tmp_path):
    """Passport and phone cells are both replaced: no placeholder crosses a cell border."""
    src = make_contract_pdf(tmp_path / "c.pdf")
    values = ["4510 123451", "+7 (900) 123-45-61"]
    with fitz.open(src) as doc:
        tp = plr.extract_text_page(doc[0])
        cell_phone = doc[0].search_for("+7 (900) 123-45-61")[0]
    text = tp.text
    reps = []
    pos = text.index("4510 123451")
    reps.append(plr.Replacement(pos, pos + 4, "[СерияПаспорта_1]", True))
    reps.append(plr.Replacement(pos + 5, pos + 11, "[НомерПаспорта_1]", True))
    pos = text.index(values[1])
    reps.append(plr.Replacement(pos, pos + len(values[1]), "[Телефон_1]", True))
    cleaned = text
    for r in sorted(reps, key=lambda r: -r.start):
        cleaned = cleaned[:r.start] + r.placeholder + cleaned[r.end:]
    dst = tmp_path / "out.pdf"
    plr.redact_pdf(src, dst, {0: plr.PageJob("text", text, tuple(reps), cleaned)})
    with fitz.open(dst) as doc:
        page = doc[0]
        number = page.search_for("[НомерПаспорта_1]")
        serial = page.search_for("[СерияПаспорта_1]")
        phone = page.search_for("[Телефон_1]")
        assert number and serial and phone
        border = cell_phone.x0 - 3  # the vertical rule between the cells
        assert number[0].x1 <= border and serial[0].x1 <= border
        overlap = serial[0] & number[0]
        # side by side or stacked; glyph boxes include ascent/descent, allow a sliver
        assert overlap.is_empty or overlap.height < 0.3 * min(serial[0].height, number[0].height)
        assert serial[0].height >= 5 and number[0].height >= 5  # still legible
