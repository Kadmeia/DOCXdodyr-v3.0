# -*- coding: utf-8 -*-
"""Backend integration of the "preserve PDF structure" mode (synthetic PDFs only)."""

from __future__ import annotations

import fitz
import pytest

import pdf_layout_redact as plr
from backend_api import BackendApi
from pdf_convert import PDFOCRCancelled
from tests.pdf_layout_fixtures import make_contract_pdf

_PERSONS = ["Сидоров Николай Викторович", "Петрова Ивана Алексеевича", "sidorov@example.invalid"]


@pytest.fixture(scope="module")
def shared_api():
    return BackendApi(lazy_pullenti=False)


@pytest.fixture
def api(shared_api):
    api = shared_api
    api.save_docx = False
    api.save_pdf = False
    api.save_markdown = False
    api.save_text = False
    api.save_original = False
    api.save_decoder = False
    api.save_audit_files = False
    api.save_log_files = True
    api.irreversible_pdf = False
    api.pdf_preserve_layout = True
    api._folder_mode_active = False
    api._window = None
    api.reset_cancellation()
    return api


def _run(api, src, out):
    out.mkdir(exist_ok=True)
    return api.process_single_file(
        str(src), set(), set(), batch_mapping={}, batch_entity_seen={}, output_dir=str(out),
    )


def _pdf_text(path):
    with fitz.open(path) as doc:
        return "".join(page.get_text() for page in doc)


def _drawings(path):
    with fitz.open(path) as doc:
        return sum(len(page.get_drawings()) for page in doc)


@pytest.fixture
def alerts(api, monkeypatch):
    import ui_bridge

    seen = []
    api._window = object()
    monkeypatch.setattr(ui_bridge, "ui_alert", lambda _w, message, *a, **k: seen.append(message))
    monkeypatch.setattr(ui_bridge, "ui_set_global_progress", lambda *a, **k: None, raising=False)
    return seen


def test_mode_keeps_table_lines_and_removes_people(api, tmp_path, alerts):
    src = make_contract_pdf(tmp_path / "contract.pdf")
    original_drawings = _drawings(src)
    out = tmp_path / "out"

    assert _run(api, src, out) > 0

    result = out / "contract_cleaned.pdf"
    assert result.exists()
    text = plr.squash(_pdf_text(result))
    for value in _PERSONS:
        assert plr.squash(value) not in text
    assert "[" in _pdf_text(result)
    assert _drawings(result) >= original_drawings * 0.9
    assert not [m for m in alerts if "Сохранять структуру PDF" in m]


def test_mode_off_uses_text_branch(api, tmp_path, monkeypatch):
    api.pdf_preserve_layout = False
    monkeypatch.setattr(api, "_run_pdf_layout_mode", lambda *a, **k: pytest.fail("layout mode used"), raising=False)
    src = make_contract_pdf(tmp_path / "contract.pdf")
    _run(api, src, tmp_path / "out")
    assert (tmp_path / "out" / "contract_cleaned.pdf").exists()


@pytest.mark.parametrize("folder, docx_only", [(True, False), (False, True)])
def test_mode_not_requested(api, tmp_path, monkeypatch, folder, docx_only):
    api._folder_mode_active = folder
    api.save_docx = docx_only
    monkeypatch.setattr(api, "_run_pdf_layout_mode", lambda *a, **k: pytest.fail("layout mode used"), raising=False)
    src = make_contract_pdf(tmp_path / "contract.pdf")
    _run(api, src, tmp_path / "out")


def test_ineligible_pdf_falls_back_with_message(api, tmp_path, monkeypatch, alerts):
    monkeypatch.setattr(plr, "check_eligibility", lambda _p: plr.Eligibility(False, "signed"))
    src = make_contract_pdf(tmp_path / "contract.pdf")
    out = tmp_path / "out"
    _run(api, src, out)
    result = out / "contract_cleaned.pdf"
    assert result.exists()
    assert any("Сохранять структуру PDF" in m and plr.MESSAGES["signed"] in m for m in alerts)
    assert plr.squash("Сидоров Николай Викторович") not in plr.squash(_pdf_text(result))


def test_engine_failure_falls_back_to_flat_pdf(api, tmp_path, monkeypatch, alerts):
    def broken(*_a, **_k):
        raise plr.LayoutModeError("leak_check")

    monkeypatch.setattr(plr, "redact_pdf", broken)
    src = make_contract_pdf(tmp_path / "contract.pdf")
    out = tmp_path / "out"
    assert _run(api, src, out) > 0
    result = out / "contract_cleaned.pdf"
    assert result.exists()
    assert any(plr.MESSAGES["leak_check"] in m for m in alerts)
    text = plr.squash(_pdf_text(result))
    for value in _PERSONS:
        assert plr.squash(value) not in text
    assert not list(out.glob(".*layout-tmp*"))
    for message in alerts:
        for value in _PERSONS:
            assert plr.squash(value) not in plr.squash(message)


def test_cancel_inside_mode_propagates(api, tmp_path, monkeypatch):
    def cancelled(*_a, **_k):
        raise InterruptedError("cancelled")

    monkeypatch.setattr(plr, "redact_pdf", cancelled)
    src = make_contract_pdf(tmp_path / "contract.pdf")
    out = tmp_path / "out"
    with pytest.raises(PDFOCRCancelled):
        _run(api, src, out)
    assert not (out / "contract_cleaned.pdf").exists()


def test_settings_roundtrip(api):
    api.update_settings({"pdf_preserve_layout": False})
    assert api.get_settings()["pdf_preserve_layout"] is False
    api.update_settings({"pdf_preserve_layout": True})
    assert api.get_settings()["pdf_preserve_layout"] is True


def _ocr_available():
    try:
        from ocr_backend import create_ocr_backend

        create_ocr_backend()
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _ocr_available(), reason="no local OCR engine")
def test_scan_pdf_is_rebuilt_from_raster(api, tmp_path, alerts):
    from tests.pdf_layout_fixtures import make_scan_pdf

    text_pdf = make_contract_pdf(tmp_path / "text.pdf")
    src = make_scan_pdf(text_pdf, tmp_path / "scan.pdf", dpi=200)
    out = tmp_path / "out"
    assert _run(api, src, out) > 0
    result = out / "scan_cleaned.pdf"
    assert result.exists()
    fallback = [m for m in alerts if "Сохранять структуру PDF" in m]
    if fallback:
        pytest.skip(f"structure mode fell back on this OCR engine: {fallback[0]}")
    with fitz.open(result) as doc:
        assert doc.page_count == 1
        assert doc[0].get_images()
        text = plr.squash(doc[0].get_text())
    assert "[" in text
    assert plr.squash("Сидоров Николай Викторович") not in text
