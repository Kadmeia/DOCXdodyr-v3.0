# -*- coding: utf-8 -*-
"""Перевод найденных в тексте реплик сущностей в интервалы запикивания.

Алгоритм — раздел 8.3: слова реплики дают символьные границы, спаны замен
переводятся в слова, к интервалам добавляется запас, затем близкие интервалы
объединяются. Модуль не знает ни о сайдкаре, ни о файлах.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Iterable, NamedTuple, Optional

from placeholders import PLACEHOLDER_TEMPLATES

BLEEP_MARGIN_MS = 150
WORD_TIME_TOLERANCE_MS = 200  # допуск времени слова за границами реплики
MERGE_GAP_MS = 100

REPLACEMENT_CATEGORY = "Замена"
_CATEGORY_SEPARATOR = ", "
# Скобки плейсхолдеров — BRACKET_TYPES: [X_N] и /X_N/.
_TOKEN_RE = re.compile(r"\[[^\[\]]+\]|/[^/\s]+/")


class UnbleepableError(ValueError):
    """Найденная замена не даёт интервала в пределах записи: молча пропускать нельзя."""


class Capture(NamedTuple):
    """Замена в координатах текста реплики; совместима с кортежем движка."""

    start: int
    end: int
    placeholder: str


@dataclass
class Interval:
    from_ms: int
    to_ms: int
    category: str
    exact: bool


@dataclass(frozen=True)
class WordSpan:
    start: int
    end: int
    from_ms: Optional[int]
    to_ms: Optional[int]


def _opt_ms(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def turn_text_and_index(turn) -> tuple[str, list[WordSpan]]:
    """Текст реплики из слов (`' '.join`) и символьные границы каждого слова.

    Реплика без `words` — одно «слово-сегмент» на весь её отрезок."""
    words = [w for w in (turn.get("words") or []) if isinstance(w, dict)]
    if not words:
        text = str(turn.get("text") or "")
        if not text:
            return "", []
        return text, [WordSpan(0, len(text), int(turn["from_ms"]), int(turn["to_ms"]))]
    parts: list[str] = []
    spans: list[WordSpan] = []
    position = 0
    for word in words:
        token = str(word.get("t") or "")
        if parts:
            position += 1  # пробел-разделитель
        spans.append(WordSpan(position, position + len(token), _opt_ms(word.get("from")), _opt_ms(word.get("to"))))
        parts.append(token)
        position += len(token)
    return " ".join(parts), spans


def _unpack(capture) -> tuple[int, int, str]:
    if hasattr(capture, "start") and hasattr(capture, "placeholder"):
        return int(capture.start), int(capture.end), str(capture.placeholder)
    start, end, placeholder = capture
    return int(start), int(end), str(placeholder)


def category_for(placeholder: str, mapping_dict) -> str:
    """Категория замены для отчёта: метка сущности → `PLACEHOLDER_TEMPLATES`;
    пользовательская замена и неизвестный токен → «Замена»."""
    if not isinstance(mapping_dict, dict):
        return REPLACEMENT_CATEGORY
    for token in _TOKEN_RE.findall(str(placeholder or "")):
        record = mapping_dict.get(token)
        if isinstance(record, dict):
            label = record.get("type")
            if isinstance(label, str) and label:
                return PLACEHOLDER_TEMPLATES.get(label, label)
    return REPLACEMENT_CATEGORY


def _times_trusted(turn, hit: list) -> bool:
    low = int(turn["from_ms"]) - WORD_TIME_TOLERANCE_MS
    high = int(turn["to_ms"]) + WORD_TIME_TOLERANCE_MS
    for word in hit:
        if word.from_ms is None or word.to_ms is None or word.to_ms < word.from_ms:
            return False
        if word.from_ms < low or word.to_ms > high:
            return False
    return True


def captures_to_intervals(turn, captures: Iterable, mapping_dict, duration_ms: int) -> list[Interval]:
    """Интервалы (с запасом, обрезанные по `[0, duration_ms]`, без слияния)."""
    _, spans = turn_text_and_index(turn)
    has_words = any(isinstance(w, dict) for w in (turn.get("words") or []))
    result: list[Interval] = []
    for capture in captures:
        start, end, placeholder = _unpack(capture)
        hit = [w for w in spans if w.start < end and start < w.end]
        exact = bool(hit) and has_words
        if hit and _times_trusted(turn, hit):
            from_ms = min(w.from_ms for w in hit)
            to_ms = max(w.to_ms for w in hit)
        else:
            # нет слов под заменой или их времена подозрительны — запикиваем всю реплику
            exact = False
            from_ms, to_ms = int(turn["from_ms"]), int(turn["to_ms"])
        from_ms = max(0, from_ms - BLEEP_MARGIN_MS)
        to_ms = min(int(duration_ms), to_ms + BLEEP_MARGIN_MS)
        if to_ms <= from_ms:
            raise UnbleepableError("интервал замены вне длительности записи")
        result.append(Interval(from_ms, to_ms, category_for(placeholder, mapping_dict), exact))
    return result


def _squash(text: str) -> str:
    return " ".join(str(text or "").split())


def is_mixed_turn(turn) -> bool:
    """Реплика, где часть сегментов без `words`: слова есть, но их текст не покрывает `turn.text`.

    Текст сегментов без слов в `turn_text_and_index` не попадает, поэтому спаны замен не дают
    для него времён — такую реплику нужно проверять по полному `turn.text` и запикивать целиком."""
    words = [w for w in (turn.get("words") or []) if isinstance(w, dict)]
    if not words:
        return False
    joined = _squash(" ".join(str(w.get("t") or "") for w in words))
    return joined != _squash(turn.get("text"))


def whole_turn_interval(turn, captures: Iterable, mapping_dict, duration_ms: int) -> Optional[Interval]:
    """Один интервал на всю реплику (с запасом, с обрезкой) с объединёнными категориями замен,
    `exact=False`; None, если замен нет; UnbleepableError, если после обрезки интервал пуст."""
    categories: list[str] = []
    for capture in captures:
        _, _, placeholder = _unpack(capture)
        name = category_for(placeholder, mapping_dict)
        if name not in categories:
            categories.append(name)
    if not categories:
        return None
    from_ms = max(0, int(turn["from_ms"]) - BLEEP_MARGIN_MS)
    to_ms = min(int(duration_ms), int(turn["to_ms"]) + BLEEP_MARGIN_MS)
    if to_ms <= from_ms:
        raise UnbleepableError("реплика с заменами вне длительности записи")
    return Interval(from_ms, to_ms, _CATEGORY_SEPARATOR.join(categories), False)


def _join_categories(first: str, second: str) -> str:
    seen: list[str] = []
    for name in (first + _CATEGORY_SEPARATOR + second).split(_CATEGORY_SEPARATOR):
        if name and name not in seen:
            seen.append(name)
    return _CATEGORY_SEPARATOR.join(seen)


def merge_intervals(intervals: Iterable[Interval], gap: Optional[int] = None) -> list[Interval]:
    """Объединяет пересекающиеся, касающиеся и отстоящие не дальше `gap` интервалы."""
    gap = MERGE_GAP_MS if gap is None else gap
    merged: list[Interval] = []
    for item in sorted(intervals, key=lambda i: (i.from_ms, i.to_ms)):
        if merged and item.from_ms <= merged[-1].to_ms + gap:
            last = merged[-1]
            last.to_ms = max(last.to_ms, item.to_ms)
            last.category = _join_categories(last.category, item.category)
            last.exact = last.exact and item.exact
        else:
            merged.append(replace(item))
    return merged
