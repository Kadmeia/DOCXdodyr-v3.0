"""Indra adapter: offline model loading, page rotation and redaction geometry.

The engine is replaced by a fake so these run on every platform.
"""
import importlib.util
import io
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

import ocr_backend
import pdf_layout_redact as plr

# numpy comes with the OCR requirements; other environments do not install it.
needs_numpy = pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="numpy is not installed")


def _png(width=1000, height=500, ink=()) -> bytes:
    image = Image.new("L", (width, height), 255)
    for box in ink:
        image.paste(0, box)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _model_dir(root):
    root.mkdir(parents=True, exist_ok=True)
    for name in ("det.onnx", "rec.onnx", "meta.json"):
        (root / name).write_bytes(b"synthetic")
    return root


def _line(text, box):
    return SimpleNamespace(text=text, box=box, conf=0.9)


def _fake_engine(monkeypatch, lines, rotation=0):
    calls = []

    def load(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(ocr=lambda _gray: SimpleNamespace(lines=lines, rotation=rotation))

    monkeypatch.setitem(sys.modules, "indra_ocr", SimpleNamespace(load=load))
    return calls


@pytest.fixture
def models(monkeypatch, tmp_path):
    folder = _model_dir(tmp_path / "models")
    monkeypatch.setenv("INDRA_OCR_MODEL_DIR", str(folder))
    return folder


def test_engine_is_loaded_from_local_models_without_math(monkeypatch, models):
    calls = _fake_engine(monkeypatch, [])
    ocr_backend._IndraOCRBackend()
    assert calls == [{"path": str(models), "threads": calls[0]["threads"], "math": False}]


def test_without_local_models_the_engine_is_not_loaded(monkeypatch):
    calls = _fake_engine(monkeypatch, [])
    monkeypatch.setattr(ocr_backend, "_find_indra_model_dir", lambda: None)
    with pytest.raises(ocr_backend.OCRBackendUnavailable):
        ocr_backend._IndraOCRBackend()
    assert calls == []  # load() without a path would download the models


def test_models_are_found_inside_the_frozen_bundle(monkeypatch, tmp_path):
    bundled = _model_dir(tmp_path / "_internal" / "resources" / "indra_models")
    monkeypatch.delenv("INDRA_OCR_MODEL_DIR", raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    assert ocr_backend._find_indra_model_dir() == str(bundled)


# A 100x20 box at (50, 40) of the stored 1000x500 image, as the engine reports it
# on the page it turned upright by ``rotation``.
STORED = (0.05, 0.08, 0.15, 0.12)
UPRIGHT_PIXELS = {
    0: [50, 40, 150, 60],
    90: [440, 50, 460, 150],
    180: [850, 440, 950, 460],
    270: [40, 850, 60, 950],
}


@needs_numpy
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_boxes_are_reported_on_the_stored_image(monkeypatch, models, rotation):
    box = UPRIGHT_PIXELS[rotation]
    _fake_engine(monkeypatch, [_line("Синтетов", box)], rotation)
    (region,) = ocr_backend._IndraOCRBackend().recognize_regions(_png())
    assert region.bbox == pytest.approx(STORED)
    assert region.words[0][1] == pytest.approx(STORED)
    assert region.rotation == rotation


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_reading_order_follows_the_upright_page(rotation):
    lines = [ocr_backend.upright_box((0.1, top, 0.9, top + 0.05), (360 - rotation) % 360) for top in (0.1, 0.5)]
    regions = [
        ocr_backend.OCRTextRegion(text, bbox=box, rotation=rotation)
        for text, box in zip(("первая строка", "вторая строка"), lines)
    ]
    assert ocr_backend.sort_and_group_page_regions(regions[::-1]) == ["первая строка", "вторая строка"]
    assert ocr_backend.layout_page_text(regions[::-1])[0] == "первая строка\nвторая строка"


@needs_numpy
def test_image_result_keeps_rotation_and_words(monkeypatch, tmp_path):
    region = ocr_backend.OCRTextRegion("Текст", bbox=STORED, words=(("Текст", STORED),), rotation=180)
    backend = SimpleNamespace(recognize_regions=lambda _data: [region])
    monkeypatch.setattr(
        ocr_backend, "create_ocr_backend",
        lambda **_kw: (ocr_backend.OCRBackendInfo("indra", "Indra", "test"), backend),
    )
    path = tmp_path / "scan.png"
    path.write_bytes(_png())
    (kept,) = ocr_backend.ocr_image_to_result(path).regions
    assert (kept.rotation, kept.words) == (180, region.words)


def _upright_to_stored(box, rotation):
    return ocr_backend.upright_box(box, (360 - rotation) % 360)


@pytest.mark.parametrize("rotation", [90, 180, 270])
@pytest.mark.parametrize("with_words", [True, False])
def test_rotated_value_is_painted_where_an_upright_one_would_be(rotation, with_words):
    """"один два три": only the middle word is replaced."""
    boxes = [(0.1, 0.2, 0.2, 0.24), (0.22, 0.2, 0.3, 0.24), (0.32, 0.2, 0.4, 0.24)]
    line = (0.1, 0.2, 0.4, 0.24)
    words = ((0, 4, boxes[0]), (5, 8, boxes[1]), (9, 12, boxes[2]))
    upright = plr.OcrLine(0, 12, line, words if with_words else ())
    turned = plr.OcrLine(
        0, 12, _upright_to_stored(line, rotation),
        tuple((s, e, _upright_to_stored(b, rotation)) for s, e, b in upright.words),
        rotation,
    )

    def rects(ocr_line):
        job = plr.PageJob("scan", "один два три", (plr.Replacement(5, 8, "[ФИО_1]"),), "", (ocr_line,))
        ((_, found),) = plr._scan_rects(job, False)
        return found[0]

    expected = rects(upright)
    if with_words:
        assert expected[0] < boxes[1][0] and expected[2] > boxes[1][2]  # padded along the line
    assert rects(turned) == pytest.approx(_upright_to_stored(expected, rotation))


def test_ocr_lines_keep_the_page_rotation():
    import pdf_layout_mode

    region = ocr_backend.OCRTextRegion("Текст", bbox=STORED, rotation=90)
    _text, spans = ocr_backend.layout_page_text([region])
    (line,) = pdf_layout_mode._lines([region], "Текст", spans)
    assert line.rotation == 90


@needs_numpy
def test_table_rules_are_not_restored_on_a_sideways_page():
    image = Image.new("L", (400, 400), 255)
    image.paste(0, (20, 200, 380, 204))
    assert plr._rule_pixels(image, [plr.OcrLine(0, 1, STORED)]) is not None
    assert plr._rule_pixels(image, [plr.OcrLine(0, 1, STORED, (), 90)]) is None


def test_verification_read_in_another_orientation_is_refused():
    import fitz

    with fitz.open() as source, fitz.open() as out:
        page = source.new_page(width=200, height=200)
        job = plr.PageJob(
            "scan", "секрет", (plr.Replacement(0, 6, "[X]"),), "[X]",
            (plr.OcrLine(0, 6, STORED, (), 90),),
        )
        garbage = ("zzz", (plr.OcrLine(0, 3, STORED, (), 270),))
        with pytest.raises(plr.LayoutModeError):
            plr._build_scan_page(out, page, job, lambda _png: garbage)
        plr._build_scan_page(out, page, job, lambda _png: ("[X]", (plr.OcrLine(0, 3, STORED, (), 90),)))


# Three "words" of 4 px letters 3 px apart, separated by 14 px spaces.
WORD_STARTS = (100, 145, 190)
LETTERS = [(start + 7 * i, 42, start + 7 * i + 4, 58) for start in WORD_STARTS for i in range(5)]
LINE_BOX = [98, 40, 224, 60]


def _word_spans(region, width=1000):
    return [(round(box[0] * width), round(box[2] * width)) for _text, box in region.words]


@needs_numpy
def test_word_boxes_come_from_the_blank_columns_of_the_image(monkeypatch, models):
    _fake_engine(monkeypatch, [_line("один два три", LINE_BOX)])
    (region,) = ocr_backend._IndraOCRBackend().recognize_regions(_png(ink=LETTERS))
    first, second, third = _word_spans(region)
    assert first == (98, 138) and second == (138, 183) and third == (183, 224)


@needs_numpy
def test_word_boxes_of_a_turned_page_are_read_on_the_upright_image(monkeypatch, models):
    _fake_engine(monkeypatch, [_line("один два три", LINE_BOX)], rotation=180)
    turned = [(1000 - x1, 500 - y1, 1000 - x0, 500 - y0) for x0, y0, x1, y1 in LETTERS]
    (region,) = ocr_backend._IndraOCRBackend().recognize_regions(_png(ink=turned))
    boxes = [ocr_backend.upright_box(box, 180) for _text, box in region.words]
    assert [round(box[0] * 1000) for box in boxes] == [98, 138, 183]


@needs_numpy
@pytest.mark.parametrize("text, extra_ink", [
    ("один два три", [(98, 50, 224, 51)]),   # underline: no blank columns
    ("одиндва три", []),                      # a space the engine did not read
    ("один д ва три", []),                    # a space that is not on the image
])
def test_unclear_word_borders_paint_the_whole_line(monkeypatch, models, text, extra_ink):
    _fake_engine(monkeypatch, [_line(text, LINE_BOX)])
    (region,) = ocr_backend._IndraOCRBackend().recognize_regions(_png(ink=LETTERS + extra_ink))
    assert _word_spans(region) == [(98, 224)] * len(text.split())


# ---- recognize_page: регионы и разметка за один прогон ----------------------

def _page_engine(monkeypatch, lines, rotation=0, with_blocks=False):
    runs = []

    def ocr(_gray):
        runs.append(1)
        page = SimpleNamespace(lines=lines, rotation=rotation)
        if with_blocks:
            page.blocks = [SimpleNamespace(label="Text")]
            page.markdown = "текст"
        return page

    def load(**kwargs):
        return SimpleNamespace(ocr=ocr)

    monkeypatch.setitem(sys.modules, "indra_ocr", SimpleNamespace(load=load))
    return runs


@needs_numpy
def test_recognize_page_returns_regions_and_layout_in_one_run(monkeypatch, models):
    import scan_structure

    runs = _page_engine(monkeypatch, [_line("Синтетов Иван", [50, 40, 150, 60]), _line("  ", [50, 80, 90, 90])])
    seen = {}

    def spy(page, regions, line_to_region, size, gray=None):
        seen.update(regions=list(regions), mapping=list(line_to_region), size=size, gray=gray)
        return built

    built = SimpleNamespace(blocks=("block",))
    monkeypatch.setattr(scan_structure, "layout_from_indra", spy)
    regions, layout = ocr_backend._IndraOCRBackend().recognize_page(_png())
    assert layout is built and runs == [1]
    assert [r.text for r in regions] == ["Синтетов Иван"]
    assert seen["mapping"] == [0, None] and seen["size"] == (1000, 500)
    assert seen["gray"].shape == (500, 1000)  # сохранённый растр


@needs_numpy
def test_recognize_page_size_is_upright_for_a_sideways_page(monkeypatch, models):
    import scan_structure

    _page_engine(monkeypatch, [_line("Синтетов", UPRIGHT_PIXELS[90])], rotation=90)
    seen = {}

    def spy(page, regions, line_to_region, size, gray=None):
        seen["size"], seen["shape"] = size, gray.shape
        return SimpleNamespace(blocks=("block",))

    monkeypatch.setattr(scan_structure, "layout_from_indra", spy)
    ocr_backend._IndraOCRBackend().recognize_page(_png())
    assert seen["size"] == (500, 1000) and seen["shape"] == (500, 1000)


@needs_numpy
def test_recognize_regions_is_a_plain_wrapper_without_layout(monkeypatch, models):
    import scan_structure

    runs = _page_engine(monkeypatch, [_line("Синтетов Иван", [50, 40, 150, 60])])

    def forbidden(*_a, **_k):
        raise AssertionError("layout_from_indra")

    monkeypatch.setattr(scan_structure, "layout_from_indra", forbidden)
    monkeypatch.setattr(scan_structure, "analyze_page_layout", forbidden)
    backend = ocr_backend._IndraOCRBackend()
    regions = backend.recognize_regions(_png())
    paged, layout = backend.recognize_page(_png(), with_layout=False)
    assert regions == paged and layout is None and runs == [1, 1]
    assert backend.recognize(_png()) == ["Синтетов Иван"]


@needs_numpy
def test_layout_failure_does_not_become_an_engine_error(monkeypatch, models):
    import scan_structure

    _page_engine(monkeypatch, [_line("Синтетов Иван", [50, 40, 150, 60])])

    def boom(*_a, **_k):
        raise ValueError("секретный текст")

    monkeypatch.setattr(scan_structure, "layout_from_indra", boom)
    regions, layout = ocr_backend._IndraOCRBackend().recognize_page(_png())
    assert [r.text for r in regions] == ["Синтетов Иван"] and layout is None


@needs_numpy
def test_empty_indra_layout_falls_back_to_geometry(monkeypatch, models):
    import scan_structure

    _page_engine(monkeypatch, [_line("Синтетов Иван", [50, 40, 150, 60])])
    seen = {}
    monkeypatch.setattr(scan_structure, "layout_from_indra", lambda *a, **k: None)

    def geometry(regions, gray=None):
        seen["regions"], seen["gray"] = list(regions), gray
        return "GEOMETRY"

    monkeypatch.setattr(scan_structure, "analyze_page_layout", geometry)
    regions, layout = ocr_backend._IndraOCRBackend().recognize_page(_png())
    assert layout == "GEOMETRY" and seen["regions"] == regions and seen["gray"].shape == (500, 1000)


@needs_numpy
def test_fake_pages_without_blocks_are_accepted(monkeypatch, models):
    _page_engine(monkeypatch, [_line("Синтетов Иван", [50, 40, 150, 60])])
    regions, _layout = ocr_backend._IndraOCRBackend().recognize_page(_png())
    assert len(regions) == 1


def test_engine_load_arguments_do_not_touch_the_layout(monkeypatch, models):
    calls = _fake_engine(monkeypatch, [])
    ocr_backend._IndraOCRBackend()
    assert set(calls[0]) == {"path", "threads", "math"} and calls[0]["math"] is False
    assert calls[0]["path"] == str(models)


def test_adapter_source_does_not_switch_layout_features():
    source = open(ocr_backend.__file__, encoding="utf-8").read()
    for forbidden in ("INDRA_TSR", "INDRA_TABLE_VERIFY", "tsr_rel_layer", "furniture="):
        assert forbidden not in source
