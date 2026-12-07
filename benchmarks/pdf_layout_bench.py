# -*- coding: utf-8 -*-
"""Benchmark of the "preserve PDF structure" mode on synthetic PDFs (not run in CI).

    python benchmarks/pdf_layout_bench.py [--pages 1 10 50] [--scan-pages 2]

Detection (Pullenti) is excluded on purpose: it costs the same in both modes.
Text pages: native text extraction of the text mode vs. ``extract_text_page``
plus ``redact_pdf`` (P4-P6).  Scan pages: one OCR pass plus the raster
rebuild with the check OCR (the mode needs OCR twice per page).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "app")]

import fitz  # noqa: E402

import pdf_layout_redact as plr  # noqa: E402
from tests.pdf_layout_fixtures import PII_VALUES, make_contract_pdf, make_scan_pdf  # noqa: E402


def _find(text: str) -> list:
    """Stand-in for detection: every occurrence of the synthetic values."""
    reps = []
    for n, value in enumerate(PII_VALUES):
        start = 0
        while (pos := text.find(value, start)) >= 0:
            reps.append(plr.Replacement(pos, pos + len(value), f"[ПДН_{n + 1}]", value[:1].isdigit()))
            start = pos + len(value)
    return sorted(reps, key=lambda r: r.start)


def _text_jobs(path: Path) -> dict:
    jobs = {}
    with fitz.open(path) as doc:
        for index, page in enumerate(doc):
            tp = plr.extract_text_page(page)
            reps = _find(tp.text)
            cleaned, cursor = [], 0
            for r in reps:
                cleaned += [tp.text[cursor:r.start], r.placeholder]
                cursor = r.end
            cleaned.append(tp.text[cursor:])
            jobs[index] = plr.PageJob("text", tp.text, tuple(reps), "".join(cleaned))
    return jobs


def bench_text(workdir: Path, pages: int) -> tuple[float, float]:
    from pdf_convert import pdf_to_text_auto_detailed

    src = make_contract_pdf(workdir / f"text_{pages}.pdf", pages=pages)
    t0 = time.perf_counter()
    pdf_to_text_auto_detailed(str(src))
    flat = time.perf_counter() - t0
    t0 = time.perf_counter()
    jobs = _text_jobs(src)
    plr.redact_pdf(src, workdir / f"text_{pages}_out.pdf", jobs)
    layout = time.perf_counter() - t0
    return flat * 1000 / pages, layout * 1000 / pages


def bench_scan(workdir: Path, pages: int):
    from ocr_backend import create_ocr_backend, layout_page_text
    from pdf_convert import ocr_pdf_to_result

    try:
        info, backend = create_ocr_backend()
    except Exception as exc:  # pragma: no cover - platform dependent
        return None, f"OCR недоступен: {exc}"
    text_pdf = make_contract_pdf(workdir / "scan_src.pdf", pages=pages)
    scan = make_scan_pdf(text_pdf, workdir / "scan.pdf", dpi=200)
    t0 = time.perf_counter()
    result = ocr_pdf_to_result(str(scan), lang="rus+eng")
    ocr = time.perf_counter() - t0
    jobs = {}
    for page in result.pages:
        regions = tuple(page.regions)
        text, spans = layout_page_text(regions)
        lines = tuple(plr.OcrLine(s, e, tuple(regions[i].bbox)) for i, s, e in spans)
        reps = _find(text)
        cleaned, cursor = [], 0
        for r in reps:
            cleaned += [text[cursor:r.start], r.placeholder]
            cursor = r.end
        cleaned.append(text[cursor:])
        if reps:
            jobs[page.page - 1] = plr.PageJob("scan", text, tuple(reps), "".join(cleaned), lines)

    def reocr(png):
        found = tuple(backend.recognize_regions(png) or ())
        text, spans = layout_page_text(found)
        return text, tuple(plr.OcrLine(s, e, tuple(found[i].bbox)) for i, s, e in spans)

    t0 = time.perf_counter()
    status = "ok"
    try:
        plr.redact_pdf(scan, workdir / "scan_out.pdf", jobs, reocr=reocr, redetect=_find)
    except plr.LayoutModeError as exc:
        status = f"откат: {exc.code}"
    rebuild = time.perf_counter() - t0
    return (ocr * 1000 / pages, rebuild * 1000 / pages, info.label), status


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", type=int, nargs="+", default=[1, 10, 50])
    parser.add_argument("--scan-pages", type=int, default=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pdf-layout-bench-") as tmp:
        workdir = Path(tmp)
        print("Текстовый PDF, мс на страницу (без детекции)")
        print(f"{'страниц':>8} | {'текстовый режим':>16} | {'структура PDF':>14}")
        for pages in args.pages:
            flat, layout = bench_text(workdir, pages)
            print(f"{pages:>8} | {flat:>16.1f} | {layout:>14.1f}")
        if args.scan_pages:
            numbers, status = bench_scan(workdir, args.scan_pages)
            print()
            if numbers is None:
                print(f"Скан: {status}")
            else:
                ocr, rebuild, label = numbers
                print(f"Скан ({label}), мс на страницу: OCR {ocr:.0f}; "
                      f"пересборка + контрольный OCR {rebuild:.0f}; результат: {status}")


if __name__ == "__main__":
    main()
