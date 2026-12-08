# -*- coding: utf-8 -*-
"""Structure-preserving PDF anonymisation ("Сохранять структуру PDF").

The module edits a copy of the source PDF instead of re-typesetting extracted
text.  Text pages keep their vector content: personal data is removed glyph by
glyph (redaction over a narrow band derived from per-character geometry) and a
placeholder is drawn in its place.  Scan pages are rebuilt from a freshly
rendered raster with the personal data painted over.  The result is assembled
into a *new* document so the source catalog (outline, forms, attachments,
JavaScript, structure tree, metadata) never reaches the output.

Everything is fail-closed: any condition the module cannot verify raises
:class:`LayoutModeError` and the caller falls back to the text pipeline.

The module depends only on PyMuPDF, pypdf, Pillow and the standard library.
Detection and OCR are supplied by the caller.
"""

from __future__ import annotations

import io
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

import fitz

from ocr_backend import upright_box

__all__ = [
    "CharBox", "TextPage", "OcrLine", "Replacement", "PageJob", "PageInfo",
    "Eligibility", "LayoutReport", "LayoutModeError", "MESSAGES",
    "check_eligibility", "classify_pages", "extract_text_page", "squash", "redact_pdf",
]

MESSAGES: dict[str, str] = {
    "encrypted": "PDF зашифрован",
    "signed": "PDF подписан электронной подписью",
    "form": "PDF содержит интерактивную форму",
    "layers": "PDF содержит скрываемые слои",
    "offpage_text": "в PDF есть текст за пределами видимой области страницы",
    "hidden_text": "в PDF есть скрытый текст",
    "rotated_text": "в PDF есть повёрнутый текст",
    "empty": "PDF не содержит страниц",
    "unreadable": "PDF не удалось открыть",
    "ocr_unavailable": "для сканов нужен OCR, а он недоступен",
    "ocr_unusable": "не удалось распознать текст скана",
    "ocr_geometry": "OCR не вернул координаты строк",
    "scan_verify": "контрольное распознавание скана нашло персональные данные",
    "leak_check": "проверка результата не пройдена",
    "text_mismatch": "текст страницы изменился между этапами",
    "marked_content": "не удалось очистить служебный текст страницы",
    "internal": "внутренняя ошибка режима",
}

_TEXT_FLAGS = fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_PRESERVE_LIGATURES
_UNCLIPPED_FLAGS = _TEXT_FLAGS & ~fitz.TEXT_MEDIABOX_CLIP
_ZERO_WIDTH = {"​", "‌", "‍", "⁠", "﻿"}
_HYPHENS = {"-", "­", "‐", "‑"}
_SQUASH_DROP = re.compile(r"[\s­​‌‍⁠﻿\-‐‑‒–—−]+")


class LayoutModeError(RuntimeError):
    """The structure mode cannot guarantee a clean result for this file."""

    def __init__(self, code: str):
        self.code = code if code in MESSAGES else "internal"
        super().__init__(MESSAGES[self.code])


@dataclass(frozen=True)
class CharBox:
    bbox: tuple[float, float, float, float] | None
    size: float = 0.0
    color: int = 0
    line: int = -1
    origin: tuple[float, float] | None = None
    horizontal: bool = True


@dataclass(frozen=True)
class TextPage:
    text: str
    chars: tuple[CharBox, ...]


@dataclass(frozen=True)
class OcrLine:
    """One OCR line: offsets into ``PageJob.text`` and a normalised top-left bbox."""

    start: int
    end: int
    bbox: tuple[float, float, float, float]
    # Optional word geometry ``((start, end, bbox), ...)``, offsets into ``PageJob.text``.
    words: tuple = ()
    # Page turn the engine reported; boxes stay in stored-page coordinates.
    rotation: int = 0


def ocr_line_with_words(start: int, end: int, line_text: str, bbox, words, rotation: int = 0) -> OcrLine:
    """Build an :class:`OcrLine`, attaching word boxes when they match the text.

    ``words`` is ``((word, bbox), ...)`` from the OCR engine; ``line_text`` is
    the normalised text placed at ``start``.  Words are matched to the
    whitespace-separated tokens by position; on any mismatch the line keeps
    only its own box (painting then falls back to proportional estimates).
    """
    bbox = tuple(float(v) for v in bbox)
    tokens = list(re.finditer(r"\S+", line_text))
    if not words or len(tokens) != len(words):
        return OcrLine(start, end, bbox, (), rotation)
    placed = tuple(
        (start + token.start(), start + token.end(), tuple(float(v) for v in box))
        for token, (_word, box) in zip(tokens, words)
    )
    return OcrLine(start, end, bbox, placed, rotation)


@dataclass(frozen=True)
class Replacement:
    start: int
    end: int
    placeholder: str
    numeric: bool = False


@dataclass(frozen=True)
class PageJob:
    kind: str  # "text" | "scan"
    text: str
    replacements: tuple[Replacement, ...]
    cleaned: str
    ocr_lines: tuple[OcrLine, ...] = ()


@dataclass(frozen=True)
class PageInfo:
    kind: str  # "text" | "scan" | "empty"
    has_raster_inserts: bool = False
    image_rects: tuple[tuple[float, float, float, float], ...] = ()


@dataclass(frozen=True)
class Eligibility:
    ok: bool
    code: str = "ok"


@dataclass
class LayoutReport:
    pages_text: int = 0
    pages_scan: int = 0
    fragments: int = 0
    extra: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- text
def squash(text: str) -> str:
    """Normalise text for leak comparison: NFKC, casefold, no spaces/hyphens."""
    return _SQUASH_DROP.sub("", unicodedata.normalize("NFKC", text or "").casefold())


def extract_text_page(page) -> TextPage:
    """Page text with one :class:`CharBox` per character of the returned text.

    Lines of a block are joined with a space, blocks with ``"\\n"``.  A hyphen
    at the end of a line followed by a letter is dropped from the text and its
    box merged into the previous character, so a hyphenated word stays whole
    for the detector while its glyphs are still redacted.
    """
    raw = page.get_text("rawdict", flags=_TEXT_FLAGS)
    text: list[str] = []
    boxes: list[CharBox] = []
    line_id = 0

    def sep(ch: str) -> None:
        text.append(ch)
        boxes.append(CharBox(None))

    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        if text and text[-1] != "\n":
            sep("\n")
        first_line = True
        for line in block.get("lines", []):
            direction = tuple(line.get("dir", (1.0, 0.0)))
            horizontal = abs(direction[0] - 1.0) < 1e-3 and abs(direction[1]) < 1e-3
            line_chars: list[tuple[str, CharBox]] = []
            for span in line.get("spans", []):
                size = float(span.get("size", 0.0))
                color = int(span.get("color", 0))
                for ch in span.get("chars", []):
                    c = ch.get("c", "")
                    if not c or c in _ZERO_WIDTH or (ord(c) < 32 and c not in "\t"):
                        continue
                    line_chars.append((c, CharBox(tuple(ch["bbox"]), size, color, line_id,
                                                  tuple(ch.get("origin", (0, 0))), horizontal)))
            if not line_chars:
                continue
            if not first_line:
                prev = text[-1] if text else ""
                nxt = line_chars[0][0]
                if prev in _HYPHENS and nxt.isalpha() and boxes[-1].bbox is not None:
                    hyphen_box = boxes.pop()
                    text.pop()
                    if boxes and boxes[-1].bbox is not None:
                        merged = fitz.Rect(boxes[-1].bbox) | fitz.Rect(hyphen_box.bbox)
                        last = boxes[-1]
                        boxes[-1] = CharBox(tuple(merged), last.size, last.color, last.line,
                                            last.origin, last.horizontal)
                elif prev != " " and nxt != " ":
                    sep(" ")
            for c, box in line_chars:
                if c == "­":
                    # soft hyphen inside a line is invisible: keep its box with the previous char
                    continue
                text.append(c)
                boxes.append(box)
            first_line = False
            line_id += 1
    return TextPage("".join(text), tuple(boxes))


def _fragments(tp: TextPage, rep: Replacement) -> list[tuple[fitz.Rect, list[int]]]:
    """Group the boxes of a replacement by visual line -> (rect, char indices)."""
    groups: dict[int, list[int]] = {}
    for index in range(rep.start, rep.end):
        box = tp.chars[index]
        if box.bbox is None:
            continue
        if not box.horizontal:
            raise LayoutModeError("rotated_text")
        groups.setdefault(box.line, []).append(index)
    result = []
    for indices in groups.values():
        rect = fitz.Rect(tp.chars[indices[0]].bbox)
        for i in indices[1:]:
            rect |= fitz.Rect(tp.chars[i].bbox)
        result.append((rect, indices))
    return result


def _band(rect: fitz.Rect) -> fitz.Rect:
    h = rect.height
    return fitz.Rect(rect.x0 + 0.3, rect.y0 + h * 0.3, rect.x1 - 0.3, rect.y1 - h * 0.3)


def _apply_text_redactions(page) -> None:
    page.apply_redactions(
        images=fitz.PDF_REDACT_IMAGE_NONE,
        graphics=fitz.PDF_REDACT_LINE_ART_NONE,
        text=fitz.PDF_REDACT_TEXT_REMOVE,
    )


def _chars_inside(page, rects: Sequence[fitz.Rect]) -> list[fitz.Rect]:
    left = []
    raw = page.get_text("rawdict", flags=_UNCLIPPED_FLAGS)
    for block in raw.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for ch in span.get("chars", []):
                    if not ch.get("c", "").strip():
                        continue
                    box = fitz.Rect(ch["bbox"])
                    centre = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                    if any(centre in r for r in rects):
                        left.append(box)
    return left


def _redact_text_page(page, tp: TextPage, job: PageJob) -> int:
    """Remove the glyphs of every replacement and draw placeholders. Returns fragment count."""
    plan = []
    all_rects: list[fitz.Rect] = []
    for rep in job.replacements:
        frags = _fragments(tp, rep)
        if not frags:
            continue
        plan.append((rep, frags))
        for rect, _ in frags:
            page.add_redact_annot(_band(rect), fill=False, cross_out=False)
            all_rects.append(rect)
    if not plan:
        return 0
    _apply_text_redactions(page)
    # Check A: no glyph centre may remain inside a fragment.
    left = _chars_inside(page, all_rects)
    if left:
        for box in left:
            page.add_redact_annot(_band(box), fill=False, cross_out=False)
        _apply_text_redactions(page)
        if _chars_inside(page, all_rects):
            raise LayoutModeError("leak_check")
    _draw_placeholders(page, tp, plan)
    return len(all_rects)


_FONT: fitz.Font | None = None


def _font() -> fitz.Font:
    global _FONT
    if _FONT is None:
        _FONT = fitz.Font("helv")  # Nimbus Sans: covers Cyrillic, embedded as Unicode
    return _FONT


def _vertical_rules(page) -> list[tuple[float, float, float]]:
    """Vertical segments of the page's vector graphics as ``(x, y0, y1)`` (cell borders)."""
    rules = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return rules
    for path in drawings:
        for item in path.get("items", ()):
            if item[0] == "l":
                a, b = item[1], item[2]
                if abs(a.x - b.x) < 0.8:
                    rules.append((a.x, min(a.y, b.y), max(a.y, b.y)))
            elif item[0] == "re":
                r = fitz.Rect(item[1])
                rules.append((r.x0, r.y0, r.y1))
                rules.append((r.x1, r.y0, r.y1))
    return rules


def _free_right(page, tp: TextPage, rect: fitz.Rect, replaced: set[int], rules) -> float:
    """Space to the right of ``rect`` up to the next kept glyph, cell border or margin."""
    limit = page.rect.x1 - 36
    mid = (rect.y0 + rect.y1) / 2
    for index, char in enumerate(tp.chars):
        if char.bbox is None or index in replaced or tp.text[index].isspace():
            continue
        x0, y0, x1, y1 = char.bbox
        if x0 >= rect.x1 - 0.5 and y0 <= mid <= y1:
            limit = min(limit, x0 - 1.0)
    for x, y0, y1 in rules:
        if x >= rect.x1 - 0.5 and y0 <= mid <= y1:
            limit = min(limit, x - 1.5)
    return limit - rect.x1


def _layout_labels(font, labels, width, height, original):
    """Split ``labels`` into 1-3 rows and pick the largest font size that fits."""
    best_rows, best_size = [labels], 0.0
    for count in range(1, min(3, len(labels)) + 1):
        per = -(-len(labels) // count)
        rows = [labels[i:i + per] for i in range(0, len(labels), per)]
        widest = max(
            sum(font.text_length(t, fontsize=1.0) for t in row) + font.text_length(" ", fontsize=1.0) * (len(row) - 1)
            for row in rows
        )
        size = min(original, width / max(widest, 1e-6))
        if count > 1:
            size = min(size, height / (1.15 * count))
        if size > best_size + 0.25:
            best_rows, best_size = rows, size
    return best_rows, max(4.0, best_size)


PLAQUE_FILL = (0.88, 0.88, 0.88)
_PLAQUE_GREY = 224  # the same shade on 8-bit scan rasters


def _plaque(rect: fitz.Rect) -> fitz.Rect:
    inset = rect.height * 0.04
    return fitz.Rect(rect.x0 - 0.5, rect.y0 + inset, rect.x1 + 0.5, rect.y1 - inset)


def _draw_placeholders(page, tp: TextPage, plan) -> None:
    """Draw placeholders where the removed text was.

    Replacements separated only by whitespace on one visual line (passport
    series + number) form one group laid out left to right; the group may
    use free space up to the next kept glyph or vertical rule.
    """
    font = _font()
    rules = _vertical_rules(page)
    replaced = {i for _, frags in plan for _, indices in frags for i in indices}
    items = []
    for rep, frags in plan:
        rect, indices = max(frags, key=lambda f: f[0].width)
        items.append((rep, fitz.Rect(rect), indices))
    items.sort(key=lambda item: item[0].start)
    groups: list[list] = []
    for item in items:
        if groups:
            prev_rep, prev_rect, _ = groups[-1][-1]
            between = tp.text[prev_rep.end:item[0].start]
            same_line = abs((prev_rect.y0 + prev_rect.y1) / 2 - (item[1].y0 + item[1].y1) / 2) < prev_rect.height * 0.5
            mid = (prev_rect.y0 + prev_rect.y1) / 2
            ruled = any(prev_rect.x1 - 0.5 <= x <= item[1].x0 + 0.5 and y0 <= mid <= y1 for x, y0, y1 in rules)
            if same_line and not between.strip() and item[1].x0 >= prev_rect.x0 and not ruled:
                groups[-1].append(item)
                continue
        groups.append([item])

    # Plaques: the whole extent of every removed value is shaded, so a short
    # placeholder in place of a long value no longer leaves blank space.
    plaques: list[fitz.Rect] = []
    for _rep, frags in plan:
        for rect, _ in frags:
            plaques.append(_plaque(rect))
    writers: dict[int, fitz.TextWriter] = {}
    for group in groups:
        first_rep, first_rect, first_indices = group[0]
        union = fitz.Rect(first_rect)
        for _, rect, _ in group[1:]:
            union |= rect
        first = tp.chars[first_indices[0]]
        available = max(union.width + max(_free_right(page, tp, union, replaced, rules), 0.0), 1.0)
        original = first.size or union.height * 0.8
        labels = [rep.placeholder for rep, _, _ in group]
        rows, size = _layout_labels(font, labels, available, union.height, original)
        writer = writers.setdefault(first.color, fitz.TextWriter(page.rect))
        if len(rows) == 1:
            baselines = [first.origin[1] if first.origin else union.y1 - union.height * 0.25]
        else:
            top = union.y0 + (union.height - size * 1.15 * len(rows)) / 2
            baselines = [top + size * (0.9 + 1.15 * i) for i in range(len(rows))]
        gap = font.text_length(" ", fontsize=size)
        for row, baseline in zip(rows, baselines):
            x = union.x0
            for label in row:
                writer.append((x, baseline), label, font=font, fontsize=size)
                x += font.text_length(label, fontsize=size) + gap
            label_end = x - gap
            if label_end > union.x1:
                plaques.append(_plaque(fitz.Rect(union.x1 - 0.5, baseline - size * 0.85,
                                                 label_end + 1.0, baseline + size * 0.25)))
    for rect in plaques:
        page.draw_rect(rect, color=None, fill=PLAQUE_FILL, overlay=True)
    for color, writer in writers.items():
        rgb = ((color >> 16) & 255) / 255.0, ((color >> 8) & 255) / 255.0, (color & 255) / 255.0
        writer.write_text(page, color=rgb)


# --------------------------------------------------------------------------- cleanup
_BDC_WITH_TEXT = re.compile(
    rb"/([A-Za-z0-9_.\-]+)\s*<<((?:[^<>()]|\((?:[^()\\]|\\.)*\)|<[0-9A-Fa-f\s]*>)*)>>\s*BDC", re.S
)
_PROPERTY_KEYS = (b"/ActualText", b"/Alt", b"/E ", b"/E(", b"/E<")


def _strip_marked_content(stream: bytes) -> bytes:
    def repl(match: re.Match) -> bytes:
        body = match.group(2)
        if any(key in body for key in _PROPERTY_KEYS):
            return b"/" + match.group(1) + b" BMC"
        return match.group(0)

    cleaned = _BDC_WITH_TEXT.sub(repl, stream)
    if b"/ActualText" in cleaned or b"/Alt" in cleaned:
        raise LayoutModeError("marked_content")
    return cleaned


def _strip_jpeg_metadata(data: bytes) -> bytes:
    """Drop APP1..APP13, APP15 and COM segments of a JPEG without re-encoding."""
    if not data.startswith(b"\xff\xd8"):
        return data
    out = bytearray(b"\xff\xd8")
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return data  # not a clean marker sequence: leave untouched (checked later)
        marker = data[pos + 1]
        if marker == 0xDA:  # start of scan: the rest is entropy-coded data
            out += data[pos:]
            return bytes(out)
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        segment = data[pos:pos + 2 + length]
        if not (0xE1 <= marker <= 0xED or marker == 0xEF or marker == 0xFE):
            out += segment
        pos += 2 + length
    return data


def _clean_output(doc) -> None:
    for page in doc:
        for key in ("Thumb", "PieceInfo", "Metadata", "AA", "StructParents"):
            doc.xref_set_key(page.xref, key, "null")
        page.clean_contents()
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=False)
        except Exception:
            continue
        if not doc.xref_is_stream(xref):
            continue
        if "/Subtype /Image" in obj or "/Subtype/Image" in obj:
            doc.xref_set_key(xref, "Metadata", "null")
            if "DCTDecode" in obj:
                raw = doc.xref_stream_raw(xref)
                stripped = _strip_jpeg_metadata(raw)
                if stripped != raw:
                    doc.update_stream(xref, stripped, compress=False)
                    doc.xref_set_key(xref, "Filter", "/DCTDecode")
            continue
        if "/Subtype /Image" not in obj and ("/Type /XObject" not in obj or "/Form" in obj):
            data = doc.xref_stream(xref)
            if data and b"BDC" in data:
                new = _strip_marked_content(data)
                if new != data:
                    doc.update_stream(xref, new)
    doc.set_metadata({})
    doc.del_xml_metadata()


# --------------------------------------------------------------------------- verification
def _needles(jobs: Mapping[int, PageJob]):
    expected_total: dict[str, int] = {}
    per_page: dict[int, list[tuple[str, str]]] = {}
    for index, job in jobs.items():
        cleaned = squash(job.cleaned)
        items = []
        for rep in job.replacements:
            original = job.text[rep.start:rep.end]
            needle = squash(original)
            if len(needle) < 3:
                continue
            items.append((needle, original))
            expected_total[needle] = expected_total.get(needle, 0) + cleaned.count(needle)
        per_page[index] = items
    return per_page, expected_total


def _raw_bytes(path: Path) -> bytes:
    chunks = []
    with fitz.open(path) as doc:
        for xref in range(1, doc.xref_length()):
            try:
                chunks.append(doc.xref_object(xref, compressed=False).encode("latin-1", "replace"))
                if doc.xref_is_stream(xref):
                    obj = doc.xref_object(xref)
                    if "/Subtype /Image" in obj:
                        continue
                    chunks.append(doc.xref_stream(xref) or b"")
            except Exception:
                continue
    return b"\n".join(chunks)


def _without(text: str, placeholders: Sequence[str]) -> str:
    """Squashed ``text`` with every drawn placeholder cut out.

    A replaced word may be part of a placeholder name ("Паспорт" inside
    "[Серия паспорта_1]"), which is not a leak.
    """
    result = squash(text)
    for placeholder in placeholders:
        result = result.replace(placeholder, "|")
    return result


def _verify(path: Path, jobs: Mapping[int, PageJob], extra_placeholders: Iterable[str] = ()) -> None:
    from pypdf import PdfReader

    per_page, expected_total = _needles(jobs)
    drawn = {squash(rep.placeholder) for job in jobs.values() for rep in job.replacements}
    drawn.update(squash(p) for p in extra_placeholders)
    drawn = sorted((p for p in drawn if p), key=len, reverse=True)
    with fitz.open(path) as doc:
        reader = PdfReader(str(path))
        for index, items in per_page.items():
            if not items:
                continue
            cleaned = _without(jobs[index].cleaned, drawn)
            mu = _without(doc[index].get_text(flags=_UNCLIPPED_FLAGS), drawn)
            py = _without(reader.pages[index].extract_text() or "", drawn)
            for needle, _ in items:
                allowed = cleaned.count(needle)
                if mu.count(needle) > allowed or py.count(needle) > allowed:
                    raise LayoutModeError("leak_check")
    raw = _raw_bytes(path)
    for items in per_page.values():
        for needle, original in items:
            if expected_total.get(needle, 0) or len(needle) < 4:
                continue
            variants = {original.encode("utf-8"), original.encode("utf-16-be")}
            if original.isascii():
                variants.add(original.encode("latin-1"))
            if any(v in raw for v in variants):
                raise LayoutModeError("leak_check")


# --------------------------------------------------------------------------- entry point
_FULL_PAGE = (0.0, 0.0, 1.0, 1.0)


def _scan_dpi(page) -> int:
    best, best_area = 200, 0.0
    for info in page.get_image_info():
        rect = fitz.Rect(info["bbox"])
        if rect.width <= 0 or rect.height <= 0:
            continue
        area = rect.width * rect.height
        if area > best_area:
            best_area = area
            best = int(round(info.get("width", 0) / (rect.width / 72.0))) or 200
    return max(150, min(300, best))


def _word_rect(line: OcrLine, start: int, end: int):
    """Union of the word boxes of ``line`` overlapping ``[start, end)``, padded."""
    hit = [i for i, (ws, we, _box) in enumerate(line.words) if ws < end and we > start]
    if not hit:
        return None
    boxes = [line.words[i][2] for i in hit]
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)
    # Pad sideways for glyph edges the engine trims, but never past the middle
    # of the gap to a neighbouring word that stays readable.
    pad_left = pad_right = (y1 - y0) * 0.35
    if hit[0] > 0:
        pad_left = min(pad_left, max((x0 - line.words[hit[0] - 1][2][2]) / 2, 0.0))
    if hit[-1] + 1 < len(line.words):
        pad_right = min(pad_right, max((line.words[hit[-1] + 1][2][0] - x1) / 2, 0.0))
    return (max(x0 - pad_left, 0.0), y0, min(x1 + pad_right, 1.0), y1)


def _upright_line(line: OcrLine) -> OcrLine:
    if not line.rotation:
        return line
    return OcrLine(
        line.start, line.end, upright_box(line.bbox, line.rotation),
        tuple((s, e, upright_box(box, line.rotation)) for s, e, box in line.words),
    )


def _scan_rects(job: PageJob, widen: bool) -> list[tuple[Replacement, list[tuple[float, float, float, float]]]]:
    """Normalised rectangles to paint for every replacement.

    With word geometry from the engine only the words of the value are painted;
    without it short values inside a long line use a proportional estimate and
    numbers or long values take the whole line.  ``widen`` always paints lines.
    """
    plan = []
    for rep in job.replacements:
        rects = []
        for stored in job.ocr_lines:
            if stored.end <= rep.start or stored.start >= rep.end:
                continue
            # Measure along the line on the upright page, then map back.
            line = _upright_line(stored)
            back = (360 - stored.rotation) % 360
            if not widen and line.words:
                rect = _word_rect(line, rep.start, rep.end)
                if rect is not None:
                    rects.append(upright_box(rect, back))
                    continue
            x0, y0, x1, y1 = line.bbox
            length = max(line.end - line.start, 1)
            a = max(rep.start, line.start) - line.start
            b = min(rep.end, line.end) - line.start
            if widen or rep.numeric or (b - a) / length >= 0.5:
                rects.append(stored.bbox)
            else:
                width = x1 - x0
                rects.append(upright_box((x0 + width * max(a - 1, 0) / length, y0,
                                          x0 + width * min(b + 1, length) / length, y1), back))
        if rects:
            plan.append((rep, rects))
    return plan


def _scan_leaks(job: PageJob, text: str) -> bool:
    found = squash(text)
    cleaned = squash(job.cleaned)
    for rep in job.replacements:
        needle = squash(job.text[rep.start:rep.end])
        if len(needle) >= 3 and found.count(needle) > cleaned.count(needle):
            return True
    return False


_MAX_REOCR_ROUNDS = 4


def _draw_scan_placeholders(page, plan, line_height: float = 0.0) -> None:
    """Draw placeholders; several sharing one painted area go left to right.

    ``line_height`` (normalised, typical OCR line) caps the label size so
    labels keep one size although engines report uneven box heights.
    """
    groups: dict[tuple, list[str]] = {}
    for rep, rects in plan:
        widest = tuple(max(rects, key=lambda r: r[2] - r[0]))
        groups.setdefault(widest, []).append(rep.placeholder)
    font = _font()
    writer = fitz.TextWriter(page.rect)
    w, h = page.rect.width, page.rect.height
    for (x0, y0, x1, y1), labels in groups.items():
        rect = fitz.Rect(x0 * w, y0 * h, x1 * w, y1 * h)
        labels = list(dict.fromkeys(labels))
        height = min(rect.height, line_height * h * 1.15) if line_height else rect.height
        size = max(4.0, height * 0.7)
        gap = font.text_length(" ", fontsize=size)
        needed = sum(font.text_length(t, fontsize=size) for t in labels) + gap * (len(labels) - 1)
        if needed > rect.width > 0:
            size = max(4.0, size * rect.width / needed)
            gap = font.text_length(" ", fontsize=size)
        x = rect.x0
        for label in labels:
            writer.append((x, rect.y0 + rect.height * 0.78), label, font=font, fontsize=size)
            x += font.text_length(label, fontsize=size) + gap
    writer.write_text(page, color=(0, 0, 0))


def _reocr_result(reocr, png: bytes) -> tuple[str, tuple[OcrLine, ...]]:
    """``reocr`` may return plain text or ``(text, OcrLine...)`` with geometry."""
    result = reocr(png)
    if isinstance(result, str):
        return result, ()
    text, lines = result
    return text or "", tuple(lines or ())


def _rule_pixels(base, lines: Sequence[OcrLine]):
    """1-bit mask of the raster's table borders, or ``None`` when unavailable."""
    # The rule detector assumes horizontal text; on a sideways page it would
    # paste strokes of the letters back over the plaques.
    if any(line.rotation % 180 for line in lines):
        return None
    try:
        import numpy as np
        from PIL import Image

        from ocr_backend import rule_mask

        gray = np.asarray(base.convert("L"))
        heights = sorted((l.bbox[3] - l.bbox[1]) * gray.shape[0] for l in lines if l.bbox[3] > l.bbox[1])
        mask = rule_mask(gray, heights[len(heights) // 2] if heights else 0.0)
        if not mask.any():
            return None
        return Image.fromarray((mask * 255).astype(np.uint8), mode="L")
    except Exception:
        return None


def _build_scan_page(out, src_page, job: PageJob, reocr, redetect=None) -> list[str]:
    """Rebuild a scan page from a freshly rendered, painted raster."""
    from PIL import Image, ImageChops, ImageDraw

    if reocr is None:
        raise LayoutModeError("ocr_unavailable")
    if not job.ocr_lines:
        raise LayoutModeError("ocr_unusable")
    if len(job.ocr_lines) > 1 and any(tuple(l.bbox) == _FULL_PAGE for l in job.ocr_lines):
        raise LayoutModeError("ocr_geometry")
    pix = src_page.get_pixmap(dpi=_scan_dpi(src_page), alpha=False)
    base = Image.frombytes("RGB" if pix.n >= 3 else "L", (pix.width, pix.height), pix.samples)
    if base.mode == "RGB":
        grey = base.convert("L")
        if not ImageChops.difference(base, grey.convert("RGB")).getbbox():
            base = grey

    extra: list = []  # (Replacement, rects) found by re-detection on the re-OCR text
    rules = _rule_pixels(base, job.ocr_lines)

    def paint(widen: bool):
        image = base.copy()
        draw = ImageDraw.Draw(image)
        plan = _scan_rects(job, widen) + extra
        for _, rects in plan:
            for x0, y0, x1, y1 in rects:
                draw.rectangle(
                    (x0 * image.width - 2, y0 * image.height - 2, x1 * image.width + 2, y1 * image.height + 2),
                    fill=_PLAQUE_GREY if image.mode == "L" else (_PLAQUE_GREY,) * 3,
                )
        if rules is not None:
            # Table borders and rules under a plaque are put back: they carry no data.
            image.paste(base, (0, 0), rules)
        return image, plan

    def encode(image) -> bytes:
        buffer = io.BytesIO()
        if image.mode == "L":
            image.save(buffer, format="PNG", optimize=True)
        else:
            image.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()

    widen = False
    for _attempt in range(_MAX_REOCR_ROUNDS):
        image, plan = paint(widen)
        data = encode(image)
        png = data if image.mode == "L" else encode(image.convert("L"))
        text, lines = _reocr_result(reocr, png)
        # A check that read the page turned differently saw garbage, not proof.
        if lines and {l.rotation for l in lines} != {l.rotation for l in job.ocr_lines}:
            raise LayoutModeError("scan_verify")
        found = tuple(redetect(text)) if redetect is not None and text.strip() else ()
        if found:
            # Still readable personal data (often lines the first OCR dropped):
            # paint them (word by word when the engine reports words, whole lines
            # once widened), using the geometry the re-OCR reported
            # for the very image being checked, and check again.
            new_plan = _scan_rects(PageJob("scan", text, found, "", lines), widen)
            if not new_plan:
                raise LayoutModeError("scan_verify")
            extra.extend(new_plan)
            continue
        if _scan_leaks(job, text):
            if widen:
                raise LayoutModeError("scan_verify")
            widen = True
            continue
        break
    else:
        raise LayoutModeError("scan_verify")

    page = out.new_page(width=src_page.rect.width, height=src_page.rect.height)
    page.insert_image(page.rect, stream=data)
    heights = sorted(l.bbox[3] - l.bbox[1] for l in job.ocr_lines if l.bbox[3] > l.bbox[1])
    _draw_scan_placeholders(page, plan, heights[len(heights) // 2] if heights else 0.0)
    return [rep.placeholder for rep, _ in extra]


def redact_pdf(
    source: os.PathLike | str,
    destination: os.PathLike | str,
    jobs: Mapping[int, PageJob],
    *,
    reocr: Callable[[bytes], object] | None = None,
    redetect: Callable[[str], Iterable[Replacement]] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> LayoutReport:
    """Produce the structure-preserving result at ``destination`` or raise.

    ``jobs`` maps zero-based page indices to their replacements; pages without
    a job are copied unchanged.  The output is written to a temporary sibling
    and moved into place only after every check passed.
    """
    source = Path(source)
    destination = Path(destination)
    temporary = destination.with_name(f".{destination.stem}.layout-tmp{destination.suffix}")
    report = LayoutReport()
    extra_placeholders: list[str] = []
    work = fitz.open(source)
    out = fitz.open()
    try:
        for index in range(work.page_count):
            if cancel_check and cancel_check():
                raise InterruptedError("cancelled")
            job = jobs.get(index)
            if job is not None and job.kind == "text":
                tp = extract_text_page(work[index])
                if tp.text != job.text:
                    raise LayoutModeError("text_mismatch")
                report.fragments += _redact_text_page(work[index], tp, job)
                report.pages_text += 1
        for index in range(work.page_count):
            job = jobs.get(index)
            if job is not None and job.kind == "scan":
                extra_placeholders += _build_scan_page(out, work[index], job, reocr, redetect)
                report.pages_scan += 1
            else:
                out.insert_pdf(work, from_page=index, to_page=index, links=False, annots=False)
        _clean_output(out)
        out.subset_fonts()
        out.save(temporary, garbage=4, deflate=True, clean=True)
        out.close()
        out = None
        _verify(temporary, jobs, extra_placeholders)
        os.replace(temporary, destination)
        return report
    finally:
        if out is not None:
            out.close()
        work.close()
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def text_fragments_as_ocr_lines(tp: TextPage, replacements: Iterable[Replacement],
                                page_rect) -> tuple[OcrLine, ...]:
    """Normalised per-line fragments of text-layer replacements.

    Used when a text page must be rebuilt as a raster (personal data found in
    an embedded image): every fragment becomes a fully painted "OCR line".
    """
    rect = fitz.Rect(page_rect)
    lines = []
    for rep in replacements:
        for frag, indices in _fragments(tp, rep):
            lines.append(OcrLine(
                min(indices), max(indices) + 1,
                ((frag.x0 - rect.x0) / rect.width, (frag.y0 - rect.y0) / rect.height,
                 (frag.x1 - rect.x0) / rect.width, (frag.y1 - rect.y0) / rect.height),
            ))
    return tuple(lines)


# --------------------------------------------------------------------------- eligibility
_INSERT_MIN_SHARE = 0.03
_SCAN_MIN_COVERAGE = 0.5


def _alnum(text: str) -> int:
    return sum(1 for ch in text if ch.isalnum())


def _has_signature(doc) -> bool:
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=True)
        except Exception:
            return True
        if "/ByteRange" in obj or re.search(r"/FT\s*/Sig\b", obj):
            return True
    return False


def _has_form(doc) -> bool:
    catalog = doc.pdf_catalog()
    kind, value = doc.xref_get_key(catalog, "AcroForm")
    if kind != "null":
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]))
        if "/XFA" in value:
            return True
        fields = re.search(r"/Fields\s*\[([^\]]*)\]", value)
        if fields and fields.group(1).strip():
            return True
    return any(page.first_widget is not None for page in doc)


def _visible_rect(page) -> fitz.Rect:
    """Visible area in the unrotated coordinates used by text extraction."""
    box = page.cropbox
    return fitz.Rect(0, 0, box.width, box.height)


def _text_lines(page, flags=_UNCLIPPED_FLAGS):
    for block in page.get_text("rawdict", flags=flags).get("blocks", []):
        for line in block.get("lines", []):
            yield line


def _image_coverage(page) -> tuple[float, list[fitz.Rect]]:
    area = page.rect
    rects = []
    for info in page.get_image_info():
        rect = fitz.Rect(info["bbox"]) & area
        if not rect.is_empty:
            rects.append(rect)
    if not rects or area.is_empty:
        return 0.0, rects
    grid = 100
    covered = 0
    sx, sy = area.width / grid, area.height / grid
    for gy in range(grid):
        y = area.y0 + (gy + 0.5) * sy
        for gx in range(grid):
            x = area.x0 + (gx + 0.5) * sx
            if any(r.x0 <= x <= r.x1 and r.y0 <= y <= r.y1 for r in rects):
                covered += 1
    return covered / (grid * grid), rects


def check_eligibility(path) -> Eligibility:
    """Decide before any detection whether the structure mode may run."""
    try:
        doc = fitz.open(path)
    except Exception:
        return Eligibility(False, "unreadable")
    try:
        if doc.needs_pass or doc.is_encrypted:
            return Eligibility(False, "encrypted")
        if _has_signature(doc):
            return Eligibility(False, "signed")
        if _has_form(doc):
            return Eligibility(False, "form")
        if doc.get_ocgs():
            return Eligibility(False, "layers")
        if doc.page_count == 0:
            return Eligibility(False, "empty")
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        for index, page in enumerate(doc):
            visible = _visible_rect(page)
            coverage, _ = _image_coverage(page)
            mu_alnum = 0
            for line in _text_lines(page):
                text = "".join(ch.get("c", "") for span in line.get("spans", []) for ch in span.get("chars", []))
                if not _alnum(text):
                    continue
                mu_alnum += _alnum(text)
                for span in line.get("spans", []):
                    for ch in span.get("chars", []):
                        if not ch.get("c", "").isalnum():
                            continue
                        box = fitz.Rect(ch["bbox"])
                        centre = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                        if not (visible + (-2, -2, 2, 2)).contains(centre):
                            return Eligibility(False, "offpage_text")
                direction = line.get("dir", (1.0, 0.0))
                if coverage < _SCAN_MIN_COVERAGE and (abs(direction[0] - 1.0) > 1e-3 or abs(direction[1]) > 1e-3):
                    return Eligibility(False, "rotated_text")
            py_alnum = _alnum(reader.pages[index].extract_text() or "")
            if py_alnum - mu_alnum > max(5, 0.02 * max(mu_alnum, 1)):
                return Eligibility(False, "hidden_text")
        return Eligibility(True, "ok")
    except Exception:
        return Eligibility(False, "unreadable")
    finally:
        doc.close()


def _bad_text_layer(text: str) -> bool:
    if not text:
        return False
    bad = sum(1 for ch in text if ch == "�" or 0xE000 <= ord(ch) <= 0xF8FF)
    return bad / max(len(text), 1) > 0.02


def _has_invisible_text(page) -> bool:
    try:
        return any(span.get("type") == 3 for span in page.get_texttrace())
    except Exception:
        return True


def classify_pages(doc, quality_ok: Callable[[str], bool] | None = None) -> list[PageInfo]:
    """Classify every page as ``text``, ``scan`` or ``empty``."""
    infos = []
    for page in doc:
        coverage, rects = _image_coverage(page)
        page_area = max(page.rect.width * page.rect.height, 1.0)
        big = tuple(tuple(r) for r in rects if r.width * r.height / page_area >= _INSERT_MIN_SHARE)
        text = page.get_text(flags=_TEXT_FLAGS)
        has_text = _alnum(text) > 0
        if coverage >= _SCAN_MIN_COVERAGE or (rects and _has_invisible_text(page)):
            infos.append(PageInfo("scan", False, big))
        elif has_text and (_bad_text_layer(text) or (quality_ok is not None and not quality_ok(text))):
            infos.append(PageInfo("scan", False, big))
        elif has_text:
            infos.append(PageInfo("text", bool(big), big))
        elif big:
            infos.append(PageInfo("scan", False, big))
        else:
            infos.append(PageInfo("empty"))
    return infos
