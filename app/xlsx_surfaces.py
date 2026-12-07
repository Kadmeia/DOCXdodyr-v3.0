# -*- coding: utf-8 -*-
"""Текст книги Excel вне ячеек: колонтитулы, проверка данных, комментарии,
подписи диаграмм.

Всё это openpyxl держит в своей модели, поэтому преобразование выполняется над
открытой книгой и действует на любое последующее сохранение. Ссылки на ячейки
(``*.f``, ссылочные ``formula1``) не меняются. Части, которых нет в модели
(threaded comments, persons, фигуры), openpyxl при сохранении отбрасывает.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, Optional, Tuple

# transform(text) -> (новый_текст, число_замен)
TextTransform = Callable[[str], Tuple[str, int]]

_HEADER_ITEMS = ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter")
_HEADER_PARTS = ("left", "center", "right")
# Служебные коды колонтитула: детектору передаётся только текст между ними.
_HEADER_CODE = re.compile(r'(&"[^"]*"|&K[0-9A-Fa-f]{6}|&\[[^\]]*\]|&P[+-]\d+|&\d+\s?|&&|&[A-Za-z]|\n)')

# Пределы Excel (символы): при превышении файл не открывается без «восстановления».
_HEADER_LIMIT = 255
_VALIDATION_LIMITS = (("promptTitle", 32), ("errorTitle", 32), ("prompt", 255), ("error", 255))
_LIST_LIMIT = 255


def _apply(transform: TextTransform, text) -> Tuple[str, int]:
    if not isinstance(text, str) or not text.strip():
        return text, 0
    cleaned, count = transform(text)
    if cleaned is None or cleaned == text:
        return text, 0
    return cleaned, max(int(count or 0), 1)


def _fit(text: str, limit: int, tokens: Iterable[str], code: Optional[re.Pattern] = None) -> str:
    """Обрезает до предела Excel, не разрезая плейсхолдер и служебный код."""
    if len(text) <= limit:
        return text
    spans = [match.span() for match in code.finditer(text)] if code else []
    for token in tokens:
        start = text.find(token)
        while start != -1:
            spans.append((start, start + len(token)))
            start = text.find(token, start + 1)
    cut = max(limit, 0)
    # От правых отрезков к левым: сдвиг границы может попасть в предыдущий.
    for start, end in sorted(spans, reverse=True):
        if start < cut < end:
            cut = start
    return text[:cut]


def _fit_header(item, tokens) -> None:
    """Предел действует на колонтитул целиком, вместе с кодами всех секций."""
    for part_name in reversed(_HEADER_PARTS):
        part = getattr(item, part_name)
        while part.text:
            overflow = len(str(item)) - _HEADER_LIMIT
            if overflow <= 0:
                return
            part.text = _fit(part.text, len(part.text) - overflow, tokens, _HEADER_CODE) or None


def _header_footers(sheet, transform: TextTransform, tokens) -> int:
    total = 0
    for item_name in _HEADER_ITEMS:
        holder = getattr(sheet, "HeaderFooter", None) or sheet
        item = getattr(holder, item_name, None)
        if item is None:
            continue
        item_total = 0
        for part_name in _HEADER_PARTS:
            part = getattr(item, part_name, None)
            text = getattr(part, "text", None)
            if not text:
                continue
            pieces = _HEADER_CODE.split(text)
            changed = 0
            for index in range(0, len(pieces), 2):
                pieces[index], count = _apply(transform, pieces[index])
                changed += count
            if changed:
                part.text = "".join(pieces)
                item_total += changed
        if item_total:
            _fit_header(item, tokens)
            total += item_total
    return total


def _data_validations(sheet, transform: TextTransform, tokens) -> int:
    total = 0
    validations = getattr(getattr(sheet, "data_validations", None), "dataValidation", None) or []
    for validation in validations:
        for attr, limit in _VALIDATION_LIMITS:
            cleaned, count = _apply(transform, getattr(validation, attr, None))
            if count:
                setattr(validation, attr, _fit(cleaned, limit, tokens))
                total += count
        formula = validation.formula1
        # Только список, заданный строкой: «"а,б,в"»; ссылки и формулы не трогаются.
        if validation.type != "list" or not formula or not (formula.startswith('"') and formula.endswith('"')):
            continue
        items, changed = [], 0
        for item in formula[1:-1].split(","):
            cleaned, count = _apply(transform, item)
            items.append(cleaned)
            changed += count
        if changed:
            while len(items) > 1 and len(",".join(items)) + 2 > _LIST_LIMIT:
                items.pop()
            validation.formula1 = '"' + _fit(",".join(items), _LIST_LIMIT - 2, tokens) + '"'
            total += changed
    return total


def _comments(sheet, transform: TextTransform, authors: Optional[dict], remove: bool) -> int:
    total = 0
    cells = getattr(sheet, "_cells", None)
    for cell in list(cells.values()) if cells else []:
        comment = cell.comment
        if comment is None:
            continue
        if remove:
            cell.comment = None
            total += 1
            continue
        cleaned, count = _apply(transform, comment.content)
        if count:
            comment.content = cleaned
            total += count
        if authors is not None and comment.author:
            # Автор — это учётная запись: заменяется всегда, без детектора.
            neutral = authors.setdefault(comment.author, f"Автор {len(authors) + 1}")
            if neutral != comment.author:
                comment.author = neutral
                total += 1
    return total


def _chart_texts(node, transform: TextTransform, seen: set) -> int:
    """Обходит модель диаграммы: абзацы, кэши строк, имена рядов."""
    if id(node) in seen:
        return 0
    seen.add(id(node))
    kind = type(node).__name__
    total = 0
    if kind == "Paragraph":
        runs = [run for run in [*(node.r or []), node.fld] if run is not None and isinstance(run.t, str)]
        if runs:
            cleaned, total = _apply(transform, "".join(run.t for run in runs))
            if total:
                runs[0].t = cleaned
                for extra in runs[1:]:
                    extra.t = ""
        return total
    attr = {"StrVal": "v", "SeriesLabel": "v", "Trendline": "name"}.get(kind)
    if attr:
        cleaned, count = _apply(transform, getattr(node, attr))
        if count:
            setattr(node, attr, cleaned)
            total += count
    for value in list(vars(node).values()):
        for item in value if isinstance(value, (list, tuple)) else (value,):
            if type(item).__module__.startswith("openpyxl.") and hasattr(item, "__dict__"):
                total += _chart_texts(item, transform, seen)
    return total


def transform_workbook_surfaces(
    workbook,
    transform: TextTransform,
    *,
    chart_transform: Optional[TextTransform] = None,
    neutralize_authors: bool = False,
    remove_comments: bool = False,
    tokens: Optional[Callable[[], Iterable[str]]] = None,
) -> int:
    """Применяет ``transform`` ко всему тексту книги вне ячеек.

    ``chart_transform`` задаёт отдельные правила для подписей диаграмм.
    ``tokens`` возвращает плейсхолдеры, которые нельзя разрезать при обрезке
    по пределам Excel. Возвращает число замен.
    """

    class _Tokens:
        # Читается в момент обрезки: словарь пополняется во время обхода.
        def __iter__(self):
            return iter(list(tokens())) if tokens else iter(())

    live_tokens = _Tokens()
    authors: Optional[dict] = {} if neutralize_authors else None
    total = 0
    for sheet in getattr(workbook, "_sheets", workbook.worksheets):
        total += _header_footers(sheet, transform, live_tokens)
        total += _data_validations(sheet, transform, live_tokens)
        total += _comments(sheet, transform, authors, remove_comments)
        for chart in getattr(sheet, "_charts", None) or []:
            total += _chart_texts(chart, chart_transform or transform, set())
    return total
