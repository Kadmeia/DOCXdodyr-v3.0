# -*- coding: utf-8 -*-
"""Интервалы запикивания из найденных сущностей (раздел 8.3): запас, слияние,
обрезка, запасной путь «весь отрезок», категории."""

from __future__ import annotations

import pytest

from audio_redaction import (
    BLEEP_MARGIN_MS, MERGE_GAP_MS, Capture, Interval, UnbleepableError, captures_to_intervals,
    category_for, is_mixed_turn, merge_intervals, turn_text_and_index, whole_turn_interval,
)

MAPPING = {
    "[ФИО_1]": {"type": "PER", "original": "Иван Петров"},
    "[Телефон_1]": {"type": "PHONE_NUMBER", "original": "8 916 123-45-67"},
    "[Наименование_2]": {"type": "ORG", "original": "Вектор"},
    "/ФИО_2/": {"type": "PER", "original": "Пётр"},
    "[ЗАМЕНА_1]": "секрет",
}

WORDS = [
    ("Меня", 1000, 1300), ("зовут", 1300, 1700), ("Иван", 1700, 2100),
    ("Петров,", 2100, 2700), ("телефон", 3000, 3500), ("8", 3500, 3600),
    ("916", 3600, 4000), ("123-45-67.", 4000, 5200),
]


def _turn(words=WORDS, **extra):
    turn = {
        "speaker": 0, "from_ms": words[0][1], "to_ms": words[-1][2],
        "text": " ".join(w[0] for w in words),
        "words": [{"t": t, "from": a, "to": b} for t, a, b in words],
        "segment_ids": [0],
    }
    turn.update(extra)
    return turn


def test_constants():
    assert BLEEP_MARGIN_MS == 150
    assert MERGE_GAP_MS == 100


def test_turn_text_and_index_char_bounds():
    text, spans = turn_text_and_index(_turn())
    assert text == "Меня зовут Иван Петров, телефон 8 916 123-45-67."
    assert [(s.start, s.end) for s in spans] == [
        (0, 4), (5, 10), (11, 15), (16, 23), (24, 31), (32, 33), (34, 37), (38, 48),
    ]
    assert (spans[2].from_ms, spans[2].to_ms) == (1700, 2100)


def test_turn_text_uses_words_not_segment_text():
    turn = _turn(text="Меня  зовут   Иван Петров, телефон 8 916 123-45-67.")
    text, _ = turn_text_and_index(turn)
    assert text == "Меня зовут Иван Петров, телефон 8 916 123-45-67."


def test_turn_without_words_is_single_segment_word():
    turn = {"speaker": 1, "from_ms": 500, "to_ms": 4000, "text": "Иван Петров", "words": [], "segment_ids": [3]}
    text, spans = turn_text_and_index(turn)
    assert text == "Иван Петров"
    assert len(spans) == 1
    assert (spans[0].start, spans[0].end, spans[0].from_ms, spans[0].to_ms) == (0, 11, 500, 4000)
    turn.pop("words")
    assert turn_text_and_index(turn)[1][0].to_ms == 4000


def test_worked_example():
    turn = _turn()
    captures = [(11, 22, "[ФИО_1]"), (32, 47, "[Телефон_1]")]
    raw = captures_to_intervals(turn, captures, MAPPING, 60000)
    assert [(i.from_ms, i.to_ms, i.category, i.exact) for i in raw] == [
        (1550, 2850, "ФИО", True), (3350, 5350, "Телефон", True),
    ]
    merged = merge_intervals(raw)
    assert [(i.from_ms, i.to_ms) for i in merged] == [(1550, 2850), (3350, 5350)]
    assert [{"from_ms": i.from_ms, "to_ms": i.to_ms} for i in merged] == [
        {"from_ms": 1550, "to_ms": 2850}, {"from_ms": 3350, "to_ms": 5350},
    ]


def test_worked_example_merged_variant():
    words = list(WORDS)
    words[4] = ("телефон", 2900, 3500)
    turn = _turn(words)
    captures = [Capture(11, 22, "[ФИО_1]"), Capture(24, 47, "[Телефон_1]")]
    merged = merge_intervals(captures_to_intervals(turn, captures, MAPPING, 60000))
    assert [(i.from_ms, i.to_ms, i.category, i.exact) for i in merged] == [
        (1550, 5350, "ФИО, Телефон", True),
    ]


def test_margin_clamped_to_duration():
    turn = _turn(words=[("Иван", 50, 400), ("ушёл", 400, 900)])
    out = captures_to_intervals(turn, [(0, 4, "[ФИО_1]")], MAPPING, 60000)
    assert (out[0].from_ms, out[0].to_ms) == (0, 550)
    turn = _turn(words=[("а", 100, 200), ("Иван", 59000, 59900)])
    out = captures_to_intervals(turn, [(2, 6, "[ФИО_1]")], MAPPING, 60000)
    assert (out[0].from_ms, out[0].to_ms) == (58850, 60000)


def test_overlap_rule_boundaries():
    turn = _turn(words=[("аа", 0, 100), ("бб", 200, 300), ("вв", 400, 500)])
    # спан [2, 3) касается конца «аа» (we=2) и пробела: слов нет -> весь отрезок
    out = captures_to_intervals(turn, [(2, 3, "[ФИО_1]")], MAPPING, 60000)
    assert out[0].exact is False
    # спан [3, 4) -> «бб» (3..5)
    out = captures_to_intervals(turn, [(3, 4, "[ФИО_1]")], MAPPING, 60000)
    assert (out[0].from_ms, out[0].to_ms, out[0].exact) == (50, 450, True)
    # спан до начала слова: e == ws не пересекает
    out = captures_to_intervals(turn, [(2, 3, "[ФИО_1]")], MAPPING, 60000)
    assert out[0].exact is False


def test_fallback_whole_segment_when_no_words():
    turn = {"speaker": 0, "from_ms": 1000, "to_ms": 4000, "text": "Иван Петров", "words": [], "segment_ids": [0]}
    out = captures_to_intervals(turn, [(0, 4, "[ФИО_1]")], MAPPING, 60000)
    assert [(i.from_ms, i.to_ms, i.category, i.exact) for i in out] == [(850, 4150, "ФИО", False)]


def test_fallback_when_span_on_spaces_only():
    turn = _turn(words=[("аа", 1000, 1100), ("бб", 1500, 1600)])
    # текст «аа бб»: пробел на позиции 2..3
    out = captures_to_intervals(turn, [(2, 3, "[ФИО_1]")], MAPPING, 60000)
    assert [(i.from_ms, i.to_ms, i.exact) for i in out] == [(850, 1750, False)]


def test_merge_touching_gap_and_separate():
    items = [
        Interval(0, 100, "ФИО", True),
        Interval(100, 200, "ФИО", True),       # касание
        Interval(300, 400, "Телефон", True),   # зазор ровно 100
        Interval(501, 600, "Адрес", True),     # зазор 101
    ]
    out = merge_intervals(items)
    assert [(i.from_ms, i.to_ms, i.category) for i in out] == [(0, 400, "ФИО, Телефон"), (501, 600, "Адрес")]


def test_merge_sorts_dedups_categories_and_ands_exact():
    items = [
        Interval(500, 700, "Телефон", False),
        Interval(0, 600, "ФИО", True),
        Interval(650, 800, "ФИО", True),
    ]
    out = merge_intervals(items)
    assert len(out) == 1
    assert (out[0].from_ms, out[0].to_ms) == (0, 800)
    assert out[0].category == "ФИО, Телефон"
    assert out[0].exact is False


def test_merge_empty_and_custom_gap():
    assert merge_intervals([]) == []
    items = [Interval(0, 100, "ФИО", True), Interval(150, 200, "ФИО", True)]
    assert len(merge_intervals(items, gap=0)) == 2
    assert len(merge_intervals(items, gap=50)) == 1


@pytest.mark.parametrize("placeholder,expected", [
    ("[ФИО_1]", "ФИО"),
    ("/ФИО_2/", "ФИО"),
    ("ООО «[Наименование_2]»", "Наименование"),
    ("банк [Наименование_2]", "Наименование"),
    ("[ЗАМЕНА_1]", "Замена"),
    ("[Неизвестно_9]", "Замена"),
    ("просто текст", "Замена"),
    ("", "Замена"),
])
def test_category_for(placeholder, expected):
    assert category_for(placeholder, MAPPING) == expected


def test_category_for_unknown_label_and_missing_mapping():
    mapping = {"[X_1]": {"type": "UNKNOWN_LABEL"}}
    assert category_for("[X_1]", mapping) == "UNKNOWN_LABEL"
    assert category_for("[ФИО_1]", None) == "Замена"
    assert category_for("[ФИО_1]", {"[ФИО_1]": {"original": "x"}}) == "Замена"


def test_user_replacement_text_with_brackets_is_replacement():
    assert category_for("[секретно]", MAPPING) == "Замена"


# ----------------------------------------------- реплика, где часть сегментов без words

def _mixed_turn():
    turn = _turn([("Начало.", 1000, 1500), ("Конец.", 1500, 2000)])
    turn["text"] = "Начало. Иван Петров в безсловном хвосте. Конец."
    turn["segment_ids"] = [0, 1, 2]
    return turn


def test_is_mixed_turn():
    assert is_mixed_turn(_mixed_turn())
    assert not is_mixed_turn(_turn())
    # без words реплика целиком «слово-сегмент»: смешанной не считается
    assert not is_mixed_turn({"speaker": 0, "from_ms": 0, "to_ms": 10, "text": "а б", "words": []})
    # отличия только в пробелах — не смешанная
    spaced = _turn()
    spaced["text"] = "  " + spaced["text"].replace(" ", "  ") + " "
    assert not is_mixed_turn(spaced)


def test_whole_turn_interval_covers_turn_with_margin_and_categories():
    turn = _mixed_turn()
    caps = [Capture(8, 19, "[ФИО_1]"), Capture(30, 31, "[Телефон_1]")]
    item = whole_turn_interval(turn, caps, MAPPING, 60000)
    assert item == Interval(850, 2150, "ФИО, Телефон", False)


def test_capture_beyond_duration_is_not_dropped_silently():
    turn = _turn(words=[("Иван", 70000, 70500)])
    with pytest.raises(UnbleepableError):
        captures_to_intervals(turn, [(0, 4, "[ФИО_1]")], MAPPING, 60000)
    with pytest.raises(UnbleepableError):
        whole_turn_interval(_mixed_turn(), [Capture(0, 1, "[ФИО_1]")], MAPPING, 100)


def test_whole_turn_interval_clipped_and_empty():
    turn = _mixed_turn()
    assert whole_turn_interval(turn, [], MAPPING, 60000) is None
    item = whole_turn_interval(turn, [Capture(0, 1, "[ФИО_1]")], MAPPING, 1800)
    assert (item.from_ms, item.to_ms) == (850, 1800)


def _suspicious_turn(words):
    turn = {
        "speaker": 0, "from_ms": 1000, "to_ms": 3000,
        "text": " ".join(w[0] for w in words),
        "words": [{"t": t, "from": a, "to": b} for t, a, b in words],
        "segment_ids": [0],
    }
    return turn


@pytest.mark.parametrize("bad", [
    (None, None),
    (1500, None),
    (None, 1800),
    (1800, 1500),
    (100, 700),
    (2900, 3500),
])
def test_suspicious_word_time_bleeps_whole_turn(bad):
    turn = _suspicious_turn([("Меня", 1000, 1300), ("Иван", *bad), ("тут", 2500, 3000)])
    text, _ = turn_text_and_index(turn)
    start = text.index("Иван")
    got = captures_to_intervals(turn, [Capture(start, start + 4, "[ФИО_1]")], MAPPING, 60000)
    assert got == [Interval(850, 3150, "ФИО", False)]


def test_word_time_within_tolerance_stays_exact():
    turn = _suspicious_turn([("Меня", 1000, 1300), ("Иван", 800, 1700), ("тут", 2500, 3200)])
    text, _ = turn_text_and_index(turn)
    start = text.index("Иван")
    got = captures_to_intervals(turn, [Capture(start, start + 4, "[ФИО_1]")], MAPPING, 60000)
    assert got == [Interval(650, 1850, "ФИО", True)]


def test_null_time_of_unrelated_word_does_not_widen():
    turn = _suspicious_turn([("Меня", None, None), ("Иван", 1300, 1700), ("тут", 2500, 3000)])
    text, _ = turn_text_and_index(turn)
    start = text.index("Иван")
    got = captures_to_intervals(turn, [Capture(start, start + 4, "[ФИО_1]")], MAPPING, 60000)
    assert got == [Interval(1150, 1850, "ФИО", True)]
