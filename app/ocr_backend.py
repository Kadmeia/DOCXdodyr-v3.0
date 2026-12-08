# -*- coding: utf-8 -*-
"""Cross-platform OCR adapters used by :mod:`pdf_convert`.

The module deliberately imports OCR engines lazily.  Importing DOCXdodyr must
not download a model or require a command line OCR executable.  On macOS Apple
Vision is first, followed by Indra OCR. On Windows and Linux Indra OCR
is the primary local neural offline engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from io import BytesIO
import importlib.util
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path
from numbers import Real
from typing import Any, Callable, Iterable, Sequence
import app_paths

_LOG = logging.getLogger(__name__)


class OCRBackendUnavailable(RuntimeError):
    """Raised when no supported OCR engine is installed for this OS."""


class OCRBackendError(RuntimeError):
    """Raised when an installed OCR engine cannot recognize an image."""


class OCRCancelled(RuntimeError):
    """OCR was stopped by the caller before a complete result was produced."""


@dataclass(frozen=True)
class OCRBackendInfo:
    name: str
    label: str
    platform: str


@dataclass(frozen=True)
class OCRTextRegion:
    """One OCR observation in the application's canonical coordinate system.

    ``bbox`` is always ``(x1, y1, x2, y2)`` in normalized page coordinates,
    with the origin in the top-left corner and all values clamped to 0..1.
    Adapters may leave ``page`` at zero; the PDF orchestrator assigns the
    one-based page number after recognition.
    """

    text: str
    page: int = 0
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    confidence: float = 0.0
    # Optional word geometry: ``((word_text, bbox), ...)`` in the same
    # normalized coordinates as ``bbox``.  Empty when the engine has none.
    words: tuple = ()
    # Degrees counter-clockwise the page content is turned on the stored image
    # (0, 90, 180, 270).  ``bbox`` stays in stored-image coordinates.
    rotation: int = 0

    def with_page(self, page: int) -> "OCRTextRegion":
        return replace(self, page=int(page))


# Предкомпилированные регулярные выражения для коррекции типичных ошибок OCR
_OCR_LEGAL_CORRECTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # 2.1. Исправление триплетов нулей в числах и денежных суммах
    (re.compile(r"(\b\d+)\s+(?![0-9]{3}\b)[OО0]{3}\b(?!\s*[«\"“])"), r"\1 000"),
    (re.compile(r"(\b\d+)\s+(?![0-9]{3}\b)[OО0]{3}\b(?!\s*[«\"“])"), r"\1 000"),
    (re.compile(r"(\b\d+)\s*(?![0-9]{3}\b)[OО0]{3}(?=\s*[\.,]\d{2}\b|\s*(?:руб|коп|₽|USD|EUR|\([А-Яа-яЁё]))"), r"\1 000"),
    # 2.2. Компания ООО / АО / ЗАО / ПАО и юридические шаблоны
    (re.compile(r"(?<!\d)(?<!\d\s)\b(?:[OО0Uu]{3}|[OО0][OО0Uu][OО0Uu]|OOO|OOU|OUO|UOO|OUU|0ОО|О00|00О|0O0|O0O|000|00U|O0U)\s*([«\"“„])", re.I), r"ООО \1"),
    (re.compile(r"(?<!\d)(?<!\d\s)\b(?:AO|АО|A0|А0)\s*([«\"“„])", re.I), r"АО \1"),
    (re.compile(r"(?<!\d)(?<!\d\s)\b(?:3AO|3A0|ЗAO|ЗA0|ЗАО)\s*([«\"“„])", re.I), r"ЗАО \1"),
    (re.compile(r"(?<!\d)(?<!\d\s)\b(?:ПAO|ПA0|ПАО)\s*([«\"“„])", re.I), r"ПАО \1"),
    (re.compile(r"(?<!\d)(?<!\d\s)\b(?:OOO|OOU)\b(?!\s*[\d\(\.,])", re.I), "ООО"),
    (re.compile(r"\b(?:11риложение|IpnJI0KeHM1|Ipnложение)\b"), "Приложение"),
    (re.compile(r"\b0тделени[ея]\b", re.I), "отделение"),
    (re.compile(r"\b(?:0бществ[оа]|O6uecTBO|O6mecTBo|OFIHIECTBO)\b", re.I), "Общество"),
    (re.compile(r"\b(?:OTPH|OГPH)\b"), "ОГРН"),
    (re.compile(r"\b(?:HHH|HНH|WHH|ИHН|IНН)\b"), "ИНН"),
    (re.compile(r"\b(?:KIIII|KПП)\b"), "КПП"),
    (re.compile(r"\b(?:Cч|Cu|C4)\s*\.\s*№", re.I), "Сч. №"),
    (re.compile(r"\b(?:TY|ГУ)\s+Банка\s+России\b", re.I), "ГУ Банка России"),
    (re.compile(r"\b(?:NO|NО)\s+ЦФО\b"), "ПО ЦФО"),
    (re.compile(r"\bБИ[кК]\b"), "БИК"),
    (re.compile(r"\bФорма\s+no\s+ОКУД\b", re.I), "Форма по ОКУД"),
    (re.compile(r"\bбанховские\s+рехвизиты\b", re.I), "банковские реквизиты"),
    (re.compile(r"\b(?:IpaKIaHHH|TpaxIaHNH|ГpaKIaHHH)\b"), "Гражданин"),
    (re.compile(r"\b(?:OTBeTYHK|OTBeTyHK)\b"), "Ответчик"),
    (re.compile(r"\b(?:HpeICTaBHTeIb|IIpeICTaBHTeIb)\b"), "Представитель"),
    (re.compile(r"\b(?:3aKa3uHK|3aKa3чик)\b"), "Заказчик"),
    (re.compile(r"\b(?:HcnonHHTeJb|Hcnолнитель)\b"), "Исполнитель"),
    (re.compile(r"\b(?:BHIIMCKA|BbIUCKH|BbINCKA)\b"), "ВЫПИСКА"),
    (re.compile(r"\b(?:JOTOBOP|IOTOВОР)\b"), "ДОГОВОР"),
    (re.compile(r"\b(?:PE3OJIIOTHBHAA|PE3OЛЮТИВНАЯ)\b"), "РЕЗОЛЮТИВНАЯ"),
    (re.compile(r"\b(?:HACTb|HAСТЬ)\b"), "ЧАСТЬ"),
    (re.compile(r"\b(?:PEILEHHA|PEWEHHA)\b"), "РЕШЕНИЯ"),
    (re.compile(r"\b(?:APEMTPAKHBIM|APEUIPAKHBIM)\b"), "АРБИТРАЖНЫЙ"),
    (re.compile(r"\bCYITOPOIA\b"), "СУД ГОРОДА"),
    (re.compile(r"\b(?:cyI|CyI)\b"), "суд"),
    (re.compile(r"\b(?:DeIepauHn|ΦeIepaINN|ФeIepauNN)\b"), "Федерации"),
    (re.compile(r"\b(?:JeJIo|IeJIo)\b"), "Дело"),
)

# Таблицы гомоглифов для разрешения межъязыковой путаницы символов (script confusion)
_CYR_TO_LAT_HOMOGLYPHS = str.maketrans({
    "а": "a", "А": "A",
    "в": "b", "В": "B",
    "е": "e", "Е": "E",
    "к": "k", "К": "K",
    "м": "m", "М": "M",
    "н": "h", "Н": "H",
    "о": "o", "О": "O",
    "р": "p", "Р": "P",
    "с": "c", "С": "C",
    "т": "t", "Т": "T",
    "у": "y", "У": "Y",
    "х": "x", "Х": "X",
    "п": "n", "П": "N",
    "г": "r", "Г": "R",
    "ц": "u", "Ц": "U",
})

_LAT_TO_CYR_HOMOGLYPHS = str.maketrans({
    "a": "а", "A": "А",
    "B": "В",
    "e": "е", "E": "Е",
    "k": "к", "K": "К",
    "M": "М",
    "H": "Н",
    "o": "о", "O": "О",
    "p": "р", "P": "Р",
    "c": "с", "C": "С",
    "T": "Т",
    "y": "у", "Y": "У",
    "x": "х", "X": "Х",
})


def normalize_ocr_line(text: str) -> str:
    """Clean common OCR artifacts in a single recognized line."""
    if not text:
        return ""

    s = str(text)
    # 0. Исправление межъязыковых артефактов в email и веб-адресах
    def _fix_email_homoglyphs(m: re.Match) -> str:
        return m.group(0).translate(_CYR_TO_LAT_HOMOGLYPHS)

    s = re.sub(
        r"\b[A-Za-zА-Яа-я0-9._%+-]+@[A-Za-zА-Яа-я0-9.-]+\.[A-Za-zА-Яа-я]{2,}\b",
        _fix_email_homoglyphs,
        s,
    )

    def _fix_url_homoglyphs(m: re.Match) -> str:
        return m.group(0).translate(_CYR_TO_LAT_HOMOGLYPHS)

    s = re.sub(r"\bhttps?://[A-Za-zА-Яа-я0-9.-]+(?:/[^\s]*)?", _fix_url_homoglyphs, s)

    # 0.1. SWIFT и BIC коды (строго латиница)
    def _fix_swift(m: re.Match) -> str:
        return m.group(1) + m.group(2) + m.group(3).translate(_CYR_TO_LAT_HOMOGLYPHS)

    s = re.sub(r"(?i)\b(SWIFT|BIC|БИК|СВИФТ)([:\s]+)([A-Za-zА-Яа-я0-9]{8,11})\b", _fix_swift, s)

    # 0.2. VIN коды (17 символов, строго латиница)
    def _fix_vin(m: re.Match) -> str:
        return m.group(1) + m.group(2) + m.group(3).translate(_CYR_TO_LAT_HOMOGLYPHS)

    s = re.sub(r"(?i)\b(VIN|ВИН|кузов[а-я]*|шасси)([:\s№#]+)([A-Za-zА-Яа-я0-9]{17})\b", _fix_vin, s)

    # 0.3. Паспортный код подразделения (исправление буквы O/О на ноль, формат NNN-NNN)
    def _fix_division_code(m: re.Match) -> str:
        part1 = m.group(1).replace("O", "0").replace("О", "0")
        part2 = m.group(2).replace("O", "0").replace("О", "0")
        return f"{part1}-{part2}"

    s = re.sub(r"\b([0-9OО]{3})[-—]([0-9OО]{3})\b", _fix_division_code, s)

    # 1. Standard punctuation and quotes
    # Single angle brackets are meaningful in contracts, code and formulas.
    # Only dedicated Unicode quote variants are safe to normalize.
    s = s.replace("《", "«").replace("》", "»")
    s = re.sub(r"\bN[º°o]\.?\s*", "№ ", s)
    # Normalize double/triple @ signs in email: @@ -> @
    s = re.sub(r"\s*@{2,}\s*", "@", s)
    # Fix accidental space inside email local-part before @: e.g. "user 01@example.invalid" -> "user01@example.invalid"
    s = re.sub(r"\b([A-Za-z0-9._%+-]+)\s+([A-Za-z0-9._%+-]+)\s*@\s*([A-Za-z0-9.-]+)\s*\.\s*([A-Za-z]{2,})", r"\1\2@\3.\4", s)
    s = re.sub(r"([A-Za-z0-9._%+-]+)\s*@\s*([A-Za-z0-9.-]+)\s*\.\s*([A-Za-z]{2,})", r"\1@\2.\3", s)

    # 2. Russian legal boilerplate and entities OCR fixes
    for pattern, replacement in _OCR_LEGAL_CORRECTIONS:
        s = pattern.sub(replacement, s)

    # 2.3. Коррекция слов с преобладающим русским или латинским алфавитом (устранение смешивания символов)
    def _fix_word_scripts(m: re.Match) -> str:
        w = m.group(0)
        cyr = sum(1 for ch in w if "\u0400" <= ch <= "\u04FF")
        lat = sum(1 for ch in w if ("A" <= ch <= "Z" or "a" <= ch <= "z"))
        if cyr >= 2 and 1 <= lat <= 2:
            return w.translate(_LAT_TO_CYR_HOMOGLYPHS)
        if lat >= 2 and 1 <= cyr <= 2:
            return w.translate(_CYR_TO_LAT_HOMOGLYPHS)
        return w

    s = re.sub(r"\b[A-Za-zА-Яа-яЁё0-9_-]+\b", _fix_word_scripts, s)

    # 3. Cyrillic digram & character substitutions
    s = re.sub(r"(?<=[А-Яа-яA-Za-z])bI(?=[А-Яа-яA-Za-z]|\b)", "ы", s)
    s = re.sub(r"(?<=[А-Яа-яA-Za-z])BI(?=[А-Яа-яA-Za-z]|\b)", "Ы", s)
    s = s.replace("中", "Ф").replace("Φ", "Ф")

    # 4. Spacing cleanup
    s = re.sub(r"«\s+(\d+)\s+»", r"«\1»", s)
    s = re.sub(r"«\s+", "«", s)
    s = re.sub(r"\s+»", "»", s)
    s = re.sub(r"[\s\t]+", " ", s)
    return s.strip()


def upright_box(box, rotation: int) -> tuple[float, float, float, float]:
    """A normalised stored-image box as it lies on the page turned upright.

    The inverse is ``upright_box(box, (360 - rotation) % 360)``.
    """
    x0, y0, x1, y1 = box
    if rotation == 90:
        return (1.0 - y1, x0, 1.0 - y0, x1)
    if rotation == 180:
        return (1.0 - x1, 1.0 - y1, 1.0 - x0, 1.0 - y0)
    if rotation == 270:
        return (y0, 1.0 - x1, y1, 1.0 - x0)
    return (x0, y0, x1, y1)


def _layout_box(region: "OCRTextRegion") -> tuple[float, float, float, float]:
    return upright_box(region.bbox, region.rotation)


def sort_and_group_page_regions(regions: Sequence[OCRTextRegion], line_height_tol: float = 0.015) -> list[str]:
    """Sort OCR regions in natural 2D reading order (top-to-bottom, left-to-right)."""
    if not regions:
        return []

    valid_regions = [r for r in regions if r.text and r.text.strip()]
    if not valid_regions:
        return []

    # If regions have no spatial coordinates (mock / legacy adapters), preserve lines as-is
    if all(r.bbox == (0.0, 0.0, 1.0, 1.0) for r in valid_regions):
        return [normalize_ocr_line(r.text) for r in valid_regions if r.text.strip()]

    def y_mid(r: OCRTextRegion) -> float:
        box = _layout_box(r)
        return (box[1] + box[3]) / 2.0

    sorted_by_y = sorted(valid_regions, key=lambda r: (_layout_box(r)[1], _layout_box(r)[0]))

    lines: list[list[OCRTextRegion]] = []
    current_line = [sorted_by_y[0]]

    for r in sorted_by_y[1:]:
        curr_y_mid = sum(y_mid(item) for item in current_line) / len(current_line)
        curr_h = max(_layout_box(item)[3] - _layout_box(item)[1] for item in current_line)
        r_y = y_mid(r)

        tol = max(line_height_tol, curr_h * 0.45)
        if abs(r_y - curr_y_mid) <= tol:
            current_line.append(r)
        else:
            current_line.sort(key=lambda item: _layout_box(item)[0])
            lines.append(current_line)
            current_line = [r]

    if current_line:
        current_line.sort(key=lambda item: _layout_box(item)[0])
        lines.append(current_line)

    normalized_lines: list[str] = []
    for line in lines:
        line_text = " ".join(normalize_ocr_line(r.text) for r in line if r.text.strip())
        if line_text:
            normalized_lines.append(line_text)

    return normalized_lines


def layout_page_text(
    regions: Sequence[OCRTextRegion], line_height_tol: float = 0.015
) -> tuple[str, list[tuple[int, int, int]]]:
    """Same layout as :func:`sort_and_group_page_regions` plus region offsets.

    Returns ``(text, spans)`` where ``text == "\\n".join(sort_and_group_page_regions(regions))``
    and each span is ``(region_index, start, end)`` locating that region's
    normalised text inside ``text``.  Identical lines are therefore mapped to
    their own geometry instead of the first textual match.
    """
    indexed = [(i, r) for i, r in enumerate(regions) if r.text and r.text.strip()]
    if not indexed:
        return "", []
    if all(r.bbox == (0.0, 0.0, 1.0, 1.0) for _, r in indexed):
        lines = [[item] for item in indexed]
    else:
        def y_mid(r: OCRTextRegion) -> float:
            box = _layout_box(r)
            return (box[1] + box[3]) / 2.0

        ordered = sorted(indexed, key=lambda item: (_layout_box(item[1])[1], _layout_box(item[1])[0]))
        lines = []
        current = [ordered[0]]
        for item in ordered[1:]:
            curr_y_mid = sum(y_mid(r) for _, r in current) / len(current)
            curr_h = max(_layout_box(r)[3] - _layout_box(r)[1] for _, r in current)
            tol = max(line_height_tol, curr_h * 0.45)
            if abs(y_mid(item[1]) - curr_y_mid) <= tol:
                current.append(item)
            else:
                current.sort(key=lambda it: _layout_box(it[1])[0])
                lines.append(current)
                current = [item]
        current.sort(key=lambda it: _layout_box(it[1])[0])
        lines.append(current)

    out: list[str] = []
    spans: list[tuple[int, int, int]] = []
    cursor = 0
    for line in lines:
        parts = [(i, normalize_ocr_line(r.text)) for i, r in line]
        line_text = " ".join(text for _, text in parts)
        if not line_text:
            continue
        if out:
            cursor += 1  # "\n"
        offset = cursor
        for position, (i, text) in enumerate(parts):
            if position:
                offset += 1
            spans.append((i, offset, offset + len(text)))
            offset += len(text)
        out.append(line_text)
        cursor += len(line_text)
    return "\n".join(out), spans


@dataclass(frozen=True)
class OCRPageResult:
    """OCR results for one page, including the rendered pixel dimensions."""

    page: int
    width: int
    height: int
    regions: tuple[OCRTextRegion, ...] = ()
    native_text: str = ""
    source: str = "ocr"
    # Разметка страницы (scan_structure.PageLayout) или None; в сравнении не участвует.
    layout: Any = field(default=None, compare=False, repr=False)

    @property
    def text(self) -> str:
        if self.source == "text":
            return self.native_text
        lines = sort_and_group_page_regions(self.regions)
        if lines:
            return "\n".join(lines)
        return "\n".join(region.text for region in self.regions if region.text)



@dataclass(frozen=True)
class OCRDocumentResult:
    """Stable OCR contract shared by Apple Vision and ONNX/Paddle adapters."""

    text: str
    pages: tuple[OCRPageResult, ...]
    backend: str = ""

    @property
    def regions(self) -> tuple[OCRTextRegion, ...]:
        return tuple(region for page in self.pages for region in page.regions)


def _normalise_confidence(value: Any) -> float:
    """Convert engine confidence values (including percentages) to 0..1."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    if number > 1.0 and number <= 100.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def normalize_confidence(value: Any) -> float:
    """Public spelling of the canonical 0..1 confidence normalization."""

    return _normalise_confidence(value)


def _points_to_xyxy(box: Any) -> tuple[float, float, float, float] | None:
    """Accept xyxy, xywh, or a quadrilateral and return raw xyxy values."""

    if box is None:
        return None
    try:
        values = list(box)
    except TypeError:
        return None
    if len(values) == 4 and all(isinstance(item, Real) for item in values):
        x1, y1, x2, y2 = (float(item) for item in values)
        return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    points: list[tuple[float, float]] = []
    for point in values:
        try:
            coords = list(point)
            if len(coords) >= 2:
                points.append((float(coords[0]), float(coords[1])))
        except (TypeError, ValueError):
            continue
    if not points:
        return None
    xs, ys = zip(*points)
    return (min(xs), min(ys), max(xs), max(ys))


def normalize_bbox(
    box: Any,
    width: int | float,
    height: int | float,
    *,
    origin: str = "top-left",
    already_normalized: bool = False,
) -> tuple[float, float, float, float]:
    """Normalize an engine bbox to canonical top-left normalized xyxy."""

    raw = _points_to_xyxy(box)
    if raw is None:
        return (0.0, 0.0, 1.0, 1.0)
    if already_normalized:
        x1, y1, x2, y2 = raw
    else:
        w = max(float(width or 1), 1.0)
        h = max(float(height or 1), 1.0)
        x1, y1, x2, y2 = (raw[0] / w, raw[1] / h, raw[2] / w, raw[3] / h)
    if origin.lower() in {"bottom-left", "bottom_left", "vision"}:
        y1, y2 = 1.0 - y2, 1.0 - y1
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    return tuple(max(0.0, min(1.0, value)) for value in (x1, y1, x2, y2))


def _region(text: Any, box: Any, confidence: Any, width: int, height: int, *, origin: str = "top-left", normalized: bool = False) -> OCRTextRegion | None:
    value = str(text or "").strip()
    if not value:
        return None
    return OCRTextRegion(value, bbox=normalize_bbox(box, width, height, origin=origin, already_normalized=normalized), confidence=_normalise_confidence(confidence))


_GAP_INK_LEVEL = 128
_GAP_MAX_CROPS = 60


def _ink_mask_without_rules(gray, text_height: float = 0.0):
    """Dark pixels minus long horizontal/vertical runs (table borders)."""
    ink = gray < _GAP_INK_LEVEL
    return ink & ~rule_mask(gray, text_height)


def _long_runs(mask, axis: int, length: int):
    """Pixels of ``mask`` lying in a run of at least ``length`` along ``axis``."""
    import numpy as np

    length = max(int(length), 2)
    if mask.shape[axis] < length:
        return np.zeros_like(mask)
    values = mask.astype(np.int32)
    csum = np.cumsum(values, axis=axis)
    pad = [(0, 0), (0, 0)]
    pad[axis] = (1, 0)
    csum = np.pad(csum, pad)
    take = lambda a, b: np.take(csum, range(a, b), axis=axis)
    n = mask.shape[axis]
    full = (take(length, n + 1) - take(0, n + 1 - length)) == length
    hits = np.cumsum(np.pad(full.astype(np.int32), pad), axis=axis)
    # A pixel lies in a long run when one of the windows covering it is full.
    upper = np.take(hits, [min(i + 1, n - length + 1) for i in range(n)], axis=axis)
    lower = np.take(hits, [max(i - length + 1, 0) for i in range(n)], axis=axis)
    return (upper - lower) > 0


def rule_mask(gray, text_height: float = 0.0):
    """Pixels of long straight horizontal/vertical runs: table borders, rules."""
    import numpy as np

    ink = gray < _GAP_INK_LEVEL
    height, width = ink.shape

    # Glyph strokes are never taller than a text line; cell borders usually are.
    vertical = max(height * 0.012, text_height * 1.5) if text_height else height * 0.03
    return _long_runs(ink, 0, vertical) | _long_runs(ink, 1, width * 0.25)


def _uncovered_crops(gray, regions) -> list[tuple[int, int, int, int]]:
    """Pixel boxes of ink that no OCR region covers, one per text band segment."""
    import numpy as np

    height, width = gray.shape
    heights = sorted((r.bbox[3] - r.bbox[1]) * height for r in regions if r.bbox[3] > r.bbox[1])
    ink = _ink_mask_without_rules(gray, heights[len(heights) // 2] if heights else 0.0)
    covered = np.zeros_like(ink)
    for region in regions:
        x0, y0, x1, y1 = region.bbox
        if (x0, y0, x1, y1) == (0.0, 0.0, 1.0, 1.0):
            return []
        pad_y = (y1 - y0) * 0.25
        covered[
            max(int((y0 - pad_y) * height), 0):min(int((y1 + pad_y) * height) + 1, height),
            max(int(x0 * width) - 2, 0):min(int(x1 * width) + 3, width),
        ] = True
    left = ink & ~covered
    min_row_ink = max(3, width // 500)
    rows = np.flatnonzero(left.sum(axis=1) >= min_row_ink)
    if rows.size == 0:
        return []
    bands: list[list[int]] = [[int(rows[0]), int(rows[0])]]
    for row in rows[1:]:
        if row - bands[-1][1] <= 2:
            bands[-1][1] = int(row)
        else:
            bands.append([int(row), int(row)])
    crops: list[tuple[int, int, int, int]] = []
    for top, bottom in bands:
        band_h = bottom - top + 1
        if band_h < 6 or band_h > height * 0.3:
            continue
        cols = np.flatnonzero(left[top:bottom + 1].any(axis=0))
        if cols.size == 0:
            continue
        segments: list[list[int]] = [[int(cols[0]), int(cols[0])]]
        for col in cols[1:]:
            if col - segments[-1][1] <= band_h * 2:
                segments[-1][1] = int(col)
            else:
                segments.append([int(col), int(col)])
        for x0, x1 in segments:
            if x1 - x0 + 1 < band_h or int(left[top:bottom + 1, x0:x1 + 1].sum()) < band_h * 4:
                continue
            pad = max(4, band_h // 2)
            crops.append((max(x0 - pad, 0), max(top - pad, 0), min(x1 + pad + 1, width), min(bottom + pad + 1, height)))
    return crops[:_GAP_MAX_CROPS]


def _mostly_covered(box, regions, share: float = 0.5) -> bool:
    x0, y0, x1, y1 = box
    area = max((x1 - x0) * (y1 - y0), 1e-12)
    for region in regions:
        rx0, ry0, rx1, ry1 = region.bbox
        overlap = max(min(x1, rx1) - max(x0, rx0), 0.0) * max(min(y1, ry1) - max(y0, ry0), 0.0)
        if overlap / area >= share:
            return True
    return False


def recover_missed_lines(
    image_bytes: bytes,
    regions: Sequence[OCRTextRegion],
    recognize: Callable[[bytes], Sequence[OCRTextRegion]],
) -> list[OCRTextRegion]:
    """Re-read text lines the engine skipped on the full page.

    Apple Vision sometimes drops whole lines of a dense paragraph (observed on
    synthetic contracts rendered at 300 dpi).  Ink that no region covers is
    cropped band by band and recognized on its own; the found regions are
    mapped back to page coordinates and appended.  Any failure returns the
    original regions unchanged.
    """
    result = list(regions)
    if not result:
        return result
    try:
        import numpy as np
        from PIL import Image

        with Image.open(BytesIO(image_bytes)) as image:
            gray_image = image.convert("L")
        gray = np.asarray(gray_image)
        height, width = gray.shape
        for x0, y0, x1, y1 in _uncovered_crops(gray, result):
            buffer = BytesIO()
            gray_image.crop((x0, y0, x1, y1)).save(buffer, format="PNG")
            cw, ch = x1 - x0, y1 - y0
            for region in recognize(buffer.getvalue()) or ():
                if not str(region.text or "").strip():
                    continue

                def to_page(box):
                    bx0, by0, bx1, by1 = box
                    return (
                        (x0 + bx0 * cw) / width, (y0 + by0 * ch) / height,
                        (x0 + bx1 * cw) / width, (y0 + by1 * ch) / height,
                    )

                page_box = to_page(region.bbox)
                if _mostly_covered(page_box, result):
                    continue
                result.append(replace(
                    region,
                    bbox=page_box,
                    words=tuple((text, to_page(box)) for text, box in region.words),
                ))
    except Exception:
        return list(regions)
    return result


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def available_backend_names(platform_name: str | None = None) -> tuple[str, ...]:
    """Return lightweight availability information without loading models."""

    platform_name = platform_name or sys.platform
    result: list[str] = []
    if _module_available("indra_ocr"):
        result.append("indra")
    if platform_name == "darwin" and _module_available("Vision") and _module_available("Quartz"):
        result.append("applevision")
    if _module_available("paddleocr"):
        result.append("paddleocr")
    return tuple(result)


def pdf_ocr_dependencies_available(platform_name: str | None = None) -> bool:
    """Whether PDF rendering and at least one OCR adapter are importable."""

    return _module_available("fitz") and bool(available_backend_names(platform_name))


def _language_list(language: str | None) -> list[str]:
    values = [part.strip() for part in (language or "rus+eng").replace(",", "+").split("+")]
    return [value for value in values if value]


class _AppleVisionBackend:
    name = "applevision"
    label = "Apple Vision"

    def __init__(self, language: str = "rus+eng") -> None:
        try:
            import Quartz  # type: ignore
            import Vision  # type: ignore
            from Cocoa import NSURL  # type: ignore
            from Foundation import NSDictionary, NSData  # type: ignore
        except Exception as exc:  # pragma: no cover - platform dependent
            raise OCRBackendUnavailable(
                "Apple Vision недоступен: требуются системные фреймворки macOS "
                "и pyobjc-framework-Vision."
            ) from exc
        self._Quartz = Quartz
        self._Vision = Vision
        self._NSURL = NSURL
        self._NSDictionary = NSDictionary
        self._NSData = NSData
        self._languages = _language_list(language)

    def recognize_regions(self, image_bytes: bytes) -> list[OCRTextRegion]:  # pragma: no cover - platform dependent
        regions = self._recognize_once(image_bytes)
        return recover_missed_lines(image_bytes, regions, self._recognize_once)

    @staticmethod
    def _word_boxes(candidate: Any, text: str) -> tuple:  # pragma: no cover - platform dependent
        words = []
        for match in re.finditer(r"\S+", text):
            try:
                found = candidate.boundingBoxForRange_error_((match.start(), match.end() - match.start()), None)
                observation = found[0] if isinstance(found, tuple) else found
                if observation is None:
                    return ()
                box = observation.boundingBox()
                x1 = float(box.origin.x)
                y1 = 1.0 - float(box.origin.y + box.size.height)
                x2 = float(box.origin.x + box.size.width)
                y2 = 1.0 - float(box.origin.y)
            except Exception:
                return ()
            words.append((match.group(), normalize_bbox((x1, y1, x2, y2), 1, 1, already_normalized=True)))
        return tuple(words)

    def _recognize_once(self, image_bytes: bytes) -> list[OCRTextRegion]:  # pragma: no cover - platform dependent
        # Feed encoded PNG bytes directly to Vision.  The former CIImage/URL
        # bridge can return ``success=False, error=None`` in sandboxed macOS
        # processes even for a valid image.
        image_data = self._NSData.dataWithBytes_length_(image_bytes, len(image_bytes))
        handler = self._Vision.VNImageRequestHandler.alloc().initWithData_options_(
            image_data, self._NSDictionary.dictionaryWithDictionary_({})
        )
        if handler is None:
            raise OCRBackendError("Apple Vision не смог открыть изображение страницы.")
        try:
            results: list[OCRTextRegion] = []

            def completion(request: Any, error: Any) -> None:
                if error:
                    return
                for observation in request.results() or []:
                    candidates = observation.topCandidates_(1)
                    if candidates:
                        candidate = candidates[0]
                        box = observation.boundingBox()
                        try:
                            if hasattr(box, "origin") and hasattr(box, "size"):
                                x1 = float(box.origin.x)
                                y1 = 1.0 - float(box.origin.y + box.size.height)
                                x2 = float(box.origin.x + box.size.width)
                                y2 = 1.0 - float(box.origin.y)
                            elif len(box) == 2 and hasattr(box[0], "__iter__"):
                                x1 = float(box[0][0])
                                y1 = 1.0 - float(box[0][1] + box[1][1])
                                x2 = float(box[0][0] + box[1][0])
                                y2 = 1.0 - float(box[0][1])
                            else:
                                vx, vy, vw, vh = (float(v) for v in box)
                                x1, y1, x2, y2 = vx, 1.0 - (vy + vh), vx + vw, 1.0 - vy
                            vision_box = (x1, y1, x2, y2)
                        except Exception:
                            vision_box = (0.0, 0.0, 1.0, 1.0)
                        region = _region(
                            candidate.string(),
                            vision_box,
                            candidate.confidence(),
                            1,
                            1,
                            origin="top-left",
                            normalized=True,
                        )
                        if region:
                            words = self._word_boxes(candidate, str(candidate.string() or ""))
                            if words:
                                region = replace(region, words=words)
                            results.append(region)

            request = self._Vision.VNRecognizeTextRequest.alloc().initWithCompletionHandler_(completion)
            request.setRecognitionLevel_(self._Vision.VNRequestTextRecognitionLevelAccurate)
            try:
                request.setUsesLanguageCorrection_(True)
            except Exception:
                pass
            # Vision expects BCP-47 language tags rather than short OCR codes.
            mapping = {"rus": "ru-RU", "eng": "en-US"}
            languages = [mapping.get(value, value) for value in self._languages]
            if languages:
                try:
                    request.setRecognitionLanguages_(languages)
                except Exception:
                    pass
            success, error = handler.performRequests_error_([request], None)
            if not success:
                raise OCRBackendError(f"Apple Vision не выполнил запрос: {error}")
            return results
        except OCRBackendError:
            raise
        except Exception as exc:
            raise OCRBackendError(f"Apple Vision завершился с ошибкой: {exc}") from exc

    def recognize(self, image_bytes: bytes) -> list[str]:  # pragma: no cover - compatibility
        return [region.text for region in self.recognize_regions(image_bytes)]


class _PaddleOCRBackend:
    name = "paddleocr"
    label = "PaddleOCR"

    def __init__(self, language: str = "rus+eng") -> None:
        try:
            from paddleocr import PaddleOCR  # type: ignore

            # Explicitly avoid network/model management flags here.  Paddle's
            # normal local cache is used; an absent model yields a clear error.
            # PaddleOCR accepts short language names (``ru``/``en``), while
            # the public OCR API uses ISO 639-2 ``rus``/``eng``.
            languages = _language_list(language)
            if any(value in {"ru", "rus"} for value in languages):
                paddle_language = "ru"
            elif any(value in {"en", "eng"} for value in languages):
                paddle_language = "en"
            else:
                paddle_language = "ru"
            self._ocr = PaddleOCR(lang=paddle_language)
        except Exception as exc:
            raise OCRBackendUnavailable(
                "PaddleOCR недоступен. Установите paddleocr и подготовьте локальные модели."
            ) from exc

    def recognize_regions(self, image_bytes: bytes) -> list[OCRTextRegion]:
        try:
            import numpy as np  # type: ignore
            from PIL import Image  # type: ignore

            image_obj = Image.open(BytesIO(image_bytes)).convert("RGB")
            width, height = image_obj.size
            image = np.asarray(image_obj)
            result = self._ocr.ocr(image)
            return _paddle_regions(result, width, height)
        except Exception as exc:
            raise OCRBackendError(f"PaddleOCR не смог распознать страницу: {exc}") from exc

    def recognize(self, image_bytes: bytes) -> list[str]:
        return [region.text for region in self.recognize_regions(image_bytes)]


def _find_indra_model_dir() -> str | None:
    """Find local directory containing offline Indra ONNX models."""
    env_dir = os.environ.get("INDRA_OCR_MODEL_DIR")
    if env_dir:
        p = Path(env_dir)
        if (p / "det.onnx").is_file() and (p / "rec.onnx").is_file():
            return str(p)

    candidates = [
        Path(getattr(sys, "_MEIPASS", "")) / "resources" / "indra_models" if getattr(sys, "_MEIPASS", None) else None,
        Path(sys.executable).parent / "resources" / "indra_models",
        Path(sys.executable).parent / "_internal" / "resources" / "indra_models",
        app_paths.get_bundle_dir() / "resources" / "indra_models",
        app_paths.get_bundle_dir() / "indra_models",
        app_paths.get_user_models_dir() / "indra",
        Path.home() / ".docxdodyr" / "models" / "indra",
    ]
    for candidate in candidates:
        if candidate and (candidate / "det.onnx").is_file() and (candidate / "rec.onnx").is_file():
            return str(candidate)
    return None


def _line_word_boxes(gray: Any, line_box: Sequence[float], count: int) -> list[list[float]]:
    """Pixel boxes of the ``count`` words of a line, split at its blank columns.

    Indra's own word boxes drift along the line by up to two line heights, so
    the borders are taken from the image.  Unless exactly ``count - 1`` gaps
    stand out as spaces, every word gets the whole line.
    """
    whole = [list(line_box)] * count
    if count < 2:
        return whole
    x0, y0 = max(int(line_box[0]), 0), max(int(line_box[1]), 0)
    crop = gray[y0:int(line_box[3]) + 1, x0:int(line_box[2]) + 1]
    if not crop.size:
        return whole
    import numpy as np

    level = (int(crop.min()) + float(np.percentile(crop, 90))) / 2
    columns = (crop < level).any(axis=0)
    gaps: list[tuple[int, int]] = []  # (width, middle) of blank runs between ink
    last = None
    for column, inked in enumerate(columns.tolist()):
        if inked:
            if last is not None and column - last > 1:
                gaps.append((column - last - 1, x0 + (column + last + 1) // 2))
            last = column
    gaps.sort(reverse=True)
    if len(gaps) < count - 1:
        return whole
    spaces, rest = gaps[:count - 1], gaps[count - 1:]
    letter_gap = rest[0][0] if rest else 0
    if spaces[-1][0] < max(0.18 * (line_box[3] - line_box[1]), 1.8 * letter_gap):
        return whole
    edges = [line_box[0], *sorted(middle for _width, middle in spaces), line_box[2]]
    return [[left, line_box[1], right, line_box[3]] for left, right in zip(edges, edges[1:])]


class _IndraOCRBackend:
    name = "indra"
    label = "Indra OCR (ONNX Neural 1M)"

    def __init__(self, language: str = "rus+eng") -> None:
        # Without an explicit folder the engine downloads its models; the
        # application never goes to the network for them.
        model_dir = _find_indra_model_dir()
        if not model_dir:
            raise OCRBackendUnavailable(
                "Indra OCR недоступен: не найдены локальные модели (resources/indra_models)."
            )
        try:
            import indra_ocr

            self._converter = indra_ocr.load(
                path=model_dir,
                threads=min(4, os.cpu_count() or 1),
                math=False,  # LaTeX markup would corrupt contract text
            )
        except Exception as exc:
            raise OCRBackendUnavailable(
                f"Indra OCR недоступен: {exc}"
            ) from exc
        # One engine keeps per-page state, while PDF pages arrive from threads.
        self._lock = threading.Lock()

    def recognize_regions(self, image_bytes: bytes) -> list[OCRTextRegion]:
        return self.recognize_page(image_bytes, with_layout=False)[0]

    def recognize_page(self, image_bytes: bytes, with_layout: bool = True) -> tuple[list[OCRTextRegion], Any]:
        """One engine run: regions plus, on request, the page layout (or ``None``)."""
        try:
            import numpy as np
            from PIL import Image

            image_obj = Image.open(BytesIO(image_bytes))
            width, height = image_obj.size
            gray = np.array(image_obj.convert("L"))
            with self._lock:
                page = self._converter.ocr(gray)

            # The engine turns a sideways page upright and reports boxes there.
            rotation = int(getattr(page, "rotation", 0) or 0) % 360
            if rotation % 180:
                width, height = height, width
            upright = np.rot90(gray, -(rotation // 90))

            def stored(box):
                return upright_box(normalize_bbox(box, width, height), (360 - rotation) % 360)

            results: list[OCRTextRegion] = []
            line_to_region: list[int | None] = []
            for line in page.lines:
                text = normalize_ocr_line(line.text)
                if not text:
                    line_to_region.append(None)
                    continue
                tokens = text.split()
                line_to_region.append(len(results))
                results.append(OCRTextRegion(
                    text,
                    bbox=stored(line.box),
                    confidence=_normalise_confidence(line.conf),
                    words=tuple(
                        (token, stored(box))
                        for token, box in zip(tokens, _line_word_boxes(upright, line.box, len(tokens)))
                    ),
                    rotation=rotation,
                ))
        except Exception as exc:
            raise OCRBackendError(f"Indra OCR не смог распознать страницу: {exc}") from exc
        layout = None
        if with_layout and results:
            # Сбой разметки не должен исключать движок: регионы остаются.
            try:
                import scan_structure

                layout = scan_structure.layout_from_indra(
                    page, results, line_to_region, (width, height), gray=gray
                )
                if layout is None or not getattr(layout, "blocks", None):
                    layout = scan_structure.analyze_page_layout(results, gray)
            except Exception as exc:
                _LOG.warning("Indra layout: %s", type(exc).__name__)
                layout = None
        return results, layout

    def recognize(self, image_bytes: bytes) -> list[str]:
        return [region.text for region in self.recognize_regions(image_bytes)]


def _paddle_regions(output: Any, width: int, height: int) -> list[OCRTextRegion]:
    """Normalize PaddleOCR v2/v3 dictionaries and classic nested results."""

    if isinstance(output, (list, tuple)) and output and all(isinstance(item, dict) for item in output):
        result = []
        for item in output:
            result.extend(_paddle_regions(item, width, height))
        if result:
            return result
    if isinstance(output, dict):
        boxes = output.get("dt_polys") or output.get("rec_polys") or output.get("boxes") or []
        texts = output.get("rec_texts") or output.get("texts") or output.get("text") or []
        scores = output.get("rec_scores") or output.get("scores") or []
        if isinstance(texts, str):
            texts = [texts]
        result = []
        for index, text in enumerate(texts):
            box = boxes[index] if index < len(boxes) else None
            score = scores[index] if index < len(scores) else 0.0
            region = _region(text, box, score, width, height)
            if region:
                result.append(region)
        if result:
            return result
    result = []
    queue = list(output) if isinstance(output, (list, tuple)) else [output]
    while queue:
        item = queue.pop(0)
        if isinstance(item, dict):
            queue.extend(item.values())
            continue
        if isinstance(item, (list, tuple)):
            if len(item) >= 2:
                box, text_score = item[0], item[1]
                if isinstance(text_score, (list, tuple)):
                    text = text_score[0] if text_score else ""
                    score = text_score[1] if len(text_score) > 1 else 0.0
                    region = _region(text, box, score, width, height)
                    if region:
                        result.append(region)
                        continue
            queue.extend(item)
    return result


def create_ocr_backend(
    preferred: str | None = None,
    language: str = "rus+eng",
    platform_name: str | None = None,
    excluded: Iterable[str] = (),
) -> tuple[OCRBackendInfo, Any]:
    """Create the first usable backend for the current OS.

    ``preferred`` is treated as a hint.  A failed optional engine is skipped
    and the next local backend is tried; no model download or network call is
    performed by this selector.
    """

    platform_name = platform_name or sys.platform
    excluded = set(excluded or ())
    factories: dict[str, Callable[[], Any]] = {
        "applevision": lambda: _AppleVisionBackend(language),
        "indra": lambda: _IndraOCRBackend(language),
        "paddleocr": lambda: _PaddleOCRBackend(language),
    }
    if platform_name == "darwin":
        defaults = ["applevision", "indra"]
    else:
        defaults = ["indra"]
    candidates = []
    # Apple Vision is a macOS system framework; never honor that preference
    # on Windows/Linux even if a similarly named Python package is installed.
    if (
        preferred in factories
        and preferred not in excluded
        and not (preferred == "applevision" and platform_name != "darwin")
    ):
        candidates.append(preferred)
    candidates.extend(name for name in defaults if name not in candidates and name not in excluded)
    failures: list[str] = []
    for name in candidates:
        try:
            backend = factories[name]()
            return OCRBackendInfo(name, backend.label, platform_name), backend
        except OCRBackendUnavailable as exc:
            failures.append(f"{name}: {exc}")
    supported = ", ".join(available_backend_names(platform_name)) or "нет"
    details = "; ".join(failures) if failures else "поддерживаемые библиотеки не установлены"
    raise OCRBackendUnavailable(
        f"OCR для {platform_name} недоступен. Доступные адаптеры: {supported}. {details}"
    )


def _geometry_layout(regions: Sequence[OCRTextRegion], image_bytes: bytes):
    """Разметка по геометрии регионов и растру; любой сбой даёт ``None``."""
    try:
        import scan_structure

        if not regions or all(tuple(region.bbox) == (0.0, 0.0, 1.0, 1.0) for region in regions):
            return None  # заглушки и старые адаптеры без геометрии
        gray = None
        try:
            import numpy as np
            from PIL import Image

            with Image.open(BytesIO(image_bytes)) as image:
                gray = np.array(image.convert("L"))
        except Exception:
            gray = None  # без растра работает анализ по регионам
        return scan_structure.analyze_page_layout(regions, gray)
    except Exception as exc:
        _LOG.warning("geometry layout: %s", type(exc).__name__)
        return None


def _plain_regions(backend: Any, image_bytes: bytes) -> list[OCRTextRegion]:
    recognize_regions = getattr(backend, "recognize_regions", None)
    if callable(recognize_regions):
        return recognize_regions(image_bytes)
    lines = backend.recognize(image_bytes)
    return [OCRTextRegion(str(line).strip()) for line in lines if str(line).strip()]


def recognize_page_with_layout(backend: Any, image_bytes: bytes, with_layout: bool):
    """Регионы страницы и (по запросу) её разметка: ``(regions, PageLayout | None)``."""
    if not with_layout:
        return _plain_regions(backend, image_bytes), None
    recognize_page = getattr(type(backend), "recognize_page", None)
    if callable(recognize_page):
        regions, layout = backend.recognize_page(image_bytes, with_layout=True)
        return regions, layout
    regions = _plain_regions(backend, image_bytes)
    return regions, _geometry_layout(regions, image_bytes)


def ocr_image_to_result(
    image_path: Any,
    *,
    ocr_lang: str = "rus+eng",
    preferred_backend: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    with_layout: bool = False,
) -> OCRDocumentResult:
    """Распознает изображение (JPG, PNG, TIFF, BMP, WEBP) через доступный OCR движок."""
    from pathlib import Path
    path_obj = Path(image_path)
    if cancel_check and cancel_check():
        raise OCRCancelled("Распознавание изображения отменено пользователем")
    if not path_obj.exists():
        raise FileNotFoundError(f"Файл изображения не найден: {image_path}")

    image_bytes = path_obj.read_bytes()
    excluded = set()
    last_err = None
    backend_info = None
    raw_regions = []
    layout = None

    while True:
        try:
            backend_info, backend = create_ocr_backend(
                preferred=preferred_backend,
                language="rus+eng" if ocr_lang in ("rus+eng", "all") else ocr_lang,
                excluded=excluded,
            )
        except OCRBackendUnavailable:
            if last_err:
                raise last_err
            raise

        try:
            raw_regions, layout = recognize_page_with_layout(backend, image_bytes, with_layout)
            if cancel_check and cancel_check():
                raise OCRCancelled("Распознавание изображения отменено пользователем")
            if not any(normalize_ocr_line(region.text).strip() for region in raw_regions):
                last_err = OCRBackendError("OCR не извлёк читаемый текст из изображения")
                excluded.add(backend_info.name)
                continue
            break
        except OCRCancelled:
            raise
        except Exception as exc:
            last_err = exc
            excluded.add(backend_info.name)
            continue

    normalized_regions = []
    for r in raw_regions:
        txt = normalize_ocr_line(r.text).strip()
        if txt:
            normalized_regions.append(replace(r, text=txt, page=1))

    full_text = "\n".join(r.text for r in normalized_regions)
    # Keep the result geometry truthful for image callers.  OCR backends use
    # normalized boxes, but consumers also rely on page dimensions when
    # rendering highlights or exporting review artifacts.
    image_width = image_height = 1000
    try:
        from PIL import Image

        with Image.open(BytesIO(image_bytes)) as image:
            image_width, image_height = (int(image.width), int(image.height))
            try:
                if int(image.getexif().get(0x0112, 1) or 1) != 1:
                    layout = None  # растр PIL и боксы движка могут быть в разных ориентациях
            except Exception:
                pass
    except Exception:
        # Apple Vision can decode formats without Pillow installed.  Preserve
        # the historical fallback dimensions in that unusual environment.
        pass
    page_res = OCRPageResult(
        page=1,
        width=image_width,
        height=image_height,
        regions=tuple(normalized_regions),
        layout=layout,
    )
    return OCRDocumentResult(
        text=full_text,
        pages=(page_res,),
        backend=backend_info.name,
    )


__all__ = [
    "OCRBackendError",
    "OCRCancelled",
    "OCRBackendInfo",
    "OCRBackendUnavailable",
    "OCRDocumentResult",
    "OCRPageResult",
    "OCRTextRegion",
    "available_backend_names",
    "create_ocr_backend",
    "normalize_bbox",
    "normalize_confidence",
    "ocr_image_to_result",
    "pdf_ocr_dependencies_available",
    "recognize_page_with_layout",
]
