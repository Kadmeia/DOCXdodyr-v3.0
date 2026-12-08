# -*- coding: utf-8 -*-
"""Orchestration of the "preserve PDF structure" mode inside the backend.

The engine (:mod:`pdf_layout_redact`) knows nothing about detection; this
module runs eligibility, page classification, OCR of scan pages, detection
through ``BackendApi.anonymize_text_pullenti`` with captured offsets and the
redaction itself.  Failures after detection started fall back to a flat
result built from the texts that were already anonymised.
Logs carry only codes, page numbers and counters.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import fitz

import pdf_layout_redact as plr

logger = logging.getLogger(__name__)

FALLBACK_PREFIX = "Режим «Сохранять структуру PDF» не применён"
_CHUNK = 8000


@dataclass
class LayoutOutcome:
    cleaned_text: str
    count: int = 0
    logs: list = field(default_factory=list)
    pdf_path: Path | None = None
    fallback_code: str | None = None


def fallback_message(code: str) -> str:
    reason = plr.MESSAGES.get(code, plr.MESSAGES["internal"])
    return f"{FALLBACK_PREFIX}: {reason}. Файл обработан в текстовом режиме."


def _chunks(text: str):
    """Yield ``(offset, chunk)`` pieces of at most ~8000 characters split at ``\\n``."""
    start = 0
    while start < len(text):
        end = min(len(text), start + _CHUNK)
        if end < len(text):
            cut = text.rfind("\n", start + 1, end)
            if cut > start:
                end = cut + 1
        yield start, text[start:end]
        start = end


def _numeric(fragment: str) -> bool:
    chars = [c for c in fragment if not c.isspace()]
    return bool(chars) and sum(c.isdigit() for c in chars) / len(chars) >= 0.5


def _detect(api, text, exclusions, custom, mapping_dict, entity_seen):
    """Return ``(cleaned, count, logs, replacements, invariant_ok)`` for one page text."""
    from legal_pullenti import apply_replacements

    cleaned_parts, logs, reps = [], [], []
    count, ok = 0, True
    for offset, chunk in _chunks(text):
        if not chunk.strip():
            cleaned_parts.append(chunk)
            continue
        captured = []
        cleaned, n, chunk_logs = api.anonymize_text_pullenti(
            chunk, exclusions, custom, prev_paragraphs=None,
            mapping_dict=mapping_dict, entity_seen=entity_seen,
            captured_replacements=captured, apply_qwen=False,
        )
        if apply_replacements(chunk, captured)[0] != cleaned:
            ok = False
        cleaned_parts.append(cleaned)
        count += n
        logs.extend(chunk_logs)
        for start, end, placeholder in captured:
            reps.append(plr.Replacement(
                offset + start, offset + end, placeholder, _numeric(chunk[start:end]),
            ))
    return "".join(cleaned_parts), count, logs, tuple(sorted(reps, key=lambda r: r.start)), ok


def _ocr_layout(page_result):
    from ocr_backend import layout_page_text

    regions = tuple(page_result.regions)
    text, spans = layout_page_text(regions)
    return text, _lines(regions, text, spans)


def _lines(regions, text, spans):
    return tuple(
        plr.ocr_line_with_words(start, end, text[start:end], regions[index].bbox,
                                getattr(regions[index], "words", ()),
                                getattr(regions[index], "rotation", 0))
        for index, start, end in spans
    )


def _inside(bbox, rects) -> bool:
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    return any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3] for r in rects)


def _insert_regions(page_result, image_rects, page_rect):
    """OCR regions whose centre lies in one of the raster inserts of a text page."""
    from dataclasses import replace

    rect = fitz.Rect(page_rect)
    norm = [
        ((x0 - rect.x0) / rect.width, (y0 - rect.y0) / rect.height,
         (x1 - rect.x0) / rect.width, (y1 - rect.y0) / rect.height)
        for x0, y0, x1, y1 in image_rects
    ]
    return replace(page_result, regions=tuple(
        r for r in page_result.regions if _inside(r.bbox, norm)
    ))


def run_layout_mode(api, file_p: Path, exclusions, custom, mapping_dict, entity_seen, *, resources):
    """Run the mode for one PDF.

    Returns a refusal code (``str``) when nothing was detected yet (P0 refusal,
    OCR unavailable): the caller then runs the existing text branch untouched.
    Otherwise returns a :class:`LayoutOutcome`; ``pdf_path`` is ``None`` and
    ``fallback_code`` is set after a failure in P1-P6.
    """
    from pdf_convert import PDFOCRCancelled, assess_pdf_text_quality, ocr_pdf_to_result

    eligibility = plr.check_eligibility(file_p)
    if not eligibility.ok:
        logger.info("PDF layout mode: not eligible (%s)", eligibility.code)
        return eligibility.code

    def quality_ok(text: str) -> bool:
        try:
            return bool(assess_pdf_text_quality(text, page_count=1)[0])
        except Exception:
            return False

    try:
        with fitz.open(file_p) as doc:
            infos = plr.classify_pages(doc, quality_ok=quality_ok)
            text_pages = {
                i: plr.extract_text_page(doc[i]) for i, info in enumerate(infos) if info.kind == "text"
            }
            page_rects = [tuple(page.rect) for page in doc]
    except Exception as exc:
        logger.warning("PDF layout mode: classification failed (%s)", type(exc).__name__)
        return "internal"

    lang = getattr(api, "ocr_lang", "rus+eng")
    preferred = getattr(api, "preferred_ocr", None)
    ocr_needed = [i for i, info in enumerate(infos) if info.kind == "scan" or info.has_raster_inserts]
    ocr_pages = {}
    if ocr_needed:
        try:
            result = ocr_pdf_to_result(
                str(file_p), lang=lang, preferred_backend=preferred,
                page_numbers=[i + 1 for i in ocr_needed], cancel_check=api.is_cancelled,
            )
        except PDFOCRCancelled:
            raise
        except Exception as exc:
            logger.info("PDF layout mode: OCR unavailable (%s)", type(exc).__name__)
            return "ocr_unavailable"
        ocr_pages = {page.page - 1: page for page in result.pages}

    # ---- detection (P3): from here on a failure yields a flat result
    failure = None
    jobs: dict[int, plr.PageJob] = {}
    cleaned_parts, logs = [], []
    total = 0
    for index, info in enumerate(infos):
        if api.is_cancelled():
            raise PDFOCRCancelled("Обработка PDF отменена пользователем")
        if info.kind == "empty":
            continue
        kind = "text" if info.kind == "text" else "ocr"
        api._active_review_location = f"PDF:{kind.upper()}:стр.{index + 1}"
        api._active_review_coordinate = {"scope": "pdf", "kind": kind, "page": index}
        api._active_ocr_span_map = []
        if info.kind == "scan":
            page_result = ocr_pages.get(index)
            if page_result is None:
                failure = failure or "ocr_unusable"
                continue
            text, lines = _ocr_layout(page_result)
            if not text.strip():
                failure = failure or "ocr_unusable"
                continue
            cleaned, n, page_logs, reps, ok = _detect(api, text, exclusions, custom, mapping_dict, entity_seen)
            if not ok:
                failure = failure or "internal"
            if reps:
                jobs[index] = plr.PageJob("scan", text, reps, cleaned, lines)
        else:
            tp = text_pages[index]
            text = tp.text
            cleaned, n, page_logs, reps, ok = _detect(api, text, exclusions, custom, mapping_dict, entity_seen)
            if not ok:
                failure = failure or "internal"
            job = plr.PageJob("text", text, reps, cleaned) if reps else None
            if info.has_raster_inserts:
                page_result = ocr_pages.get(index)
                insert_text, insert_lines = (
                    _ocr_layout(_insert_regions(page_result, info.image_rects, page_rects[index]))
                    if page_result is not None else ("", ())
                )
                if insert_text.strip():
                    i_clean, i_n, i_logs, i_reps, i_ok = _detect(
                        api, insert_text, exclusions, custom, mapping_dict, entity_seen,
                    )
                    if not i_ok:
                        failure = failure or "internal"
                    n += i_n
                    page_logs = list(page_logs) + list(i_logs)
                    cleaned = cleaned + "\n" + i_clean
                    if i_reps:
                        # Personal data inside a picture: rebuild the page as a raster.
                        shift = len(text) + 1
                        lines = plr.text_fragments_as_ocr_lines(tp, reps, page_rects[index]) + tuple(
                            plr.OcrLine(l.start + shift, l.end + shift, l.bbox, (), l.rotation)
                            for l in insert_lines
                        )
                        all_reps = reps + tuple(
                            plr.Replacement(r.start + shift, r.end + shift, r.placeholder, r.numeric)
                            for r in i_reps
                        )
                        job = plr.PageJob("scan", text + "\n" + insert_text, all_reps, cleaned, lines)
            if job is not None:
                jobs[index] = job
        cleaned_parts.append(cleaned)
        total += n
        logs.extend(f"[PDF стр.{index + 1}] {line}" for line in page_logs)

    cleaned_text = "\n\n".join(cleaned_parts)
    outcome = LayoutOutcome(cleaned_text, total, logs)
    if failure is None:
        workdir = Path(tempfile.mkdtemp(prefix="docxdodyr-layout-"))
        resources.callback(shutil.rmtree, workdir, ignore_errors=True)
        destination = workdir / f"{file_p.stem}.pdf"
        reocr = None
        if any(job.kind == "scan" for job in jobs.values()):
            reocr = _reocr(lang, preferred)

        def redetect(text):
            # Lines the first OCR dropped but the check OCR of the painted
            # raster reads: detect them as well.
            cleaned, n, found_logs, reps, _ok = _detect(
                api, text, exclusions, custom, mapping_dict, entity_seen,
            )
            outcome.count += n
            outcome.logs.extend(f"[PDF контрольный OCR] {line}" for line in found_logs)
            return reps

        try:
            report = plr.redact_pdf(
                file_p, destination, jobs, reocr=reocr, redetect=redetect,
                cancel_check=api.is_cancelled,
            )
            outcome.pdf_path = destination
            logger.info(
                "PDF layout mode: text pages %d, scan pages %d, fragments %d",
                report.pages_text, report.pages_scan, report.fragments,
            )
        except InterruptedError as exc:
            raise PDFOCRCancelled("Обработка PDF отменена пользователем") from exc
        except plr.LayoutModeError as exc:
            failure = exc.code
        except PermissionError:
            raise
        except Exception as exc:
            logger.warning("PDF layout mode: internal error (%s)", type(exc).__name__)
            failure = "internal"
    if failure is not None:
        logger.info("PDF layout mode: fallback (%s)", failure)
        outcome.fallback_code = failure
        outcome.pdf_path = None
    return outcome


def _reocr(lang, preferred):
    from ocr_backend import create_ocr_backend, layout_page_text
    from pdf_convert import _OCR_BACKEND_CACHE

    key = (lang, preferred)
    cached = _OCR_BACKEND_CACHE.get(key)
    if cached is None:
        try:
            cached = create_ocr_backend(preferred=preferred, language=lang)
        except Exception:
            return None
        _OCR_BACKEND_CACHE[key] = cached
    backend = cached[1]

    def reocr(png: bytes):
        regions = tuple(backend.recognize_regions(png) or ())
        text, spans = layout_page_text(regions)
        return text, _lines(regions, text, spans)

    return reocr
