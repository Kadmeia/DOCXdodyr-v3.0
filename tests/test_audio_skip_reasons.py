# -*- coding: utf-8 -*-
"""Причины пропуска аудио-тестов должны проходить релизный гейт (check_test_results)."""

import re
from pathlib import Path

from scripts.check_test_results import RUNNER_INAPPLICABLE_SKIPS

TESTS = Path(__file__).parent
# Эти тесты в CI не пропускаются: переменная задаётся шагом сборки, живые проверки — отдельный тест.
CI_PROVIDED = ("нет DOCXDODYR_AUDIO_SIDECAR",)
SKIPIF = re.compile(r'skipif\(.*?\breason\s*=\s*"([^"]+)"', re.S)
SKIP_CALL = re.compile(r'pytest\.skip\(\s*"([^"]+)"')


def _files():
    names = sorted(TESTS.glob("test_audio_*.py")) + [TESTS / "test_build_ffmpeg_script.py"]
    return [p for p in names if p.name not in ("test_audio_live.py", Path(__file__).name)]


def test_all_skip_reasons_pass_the_release_gate():
    found = []
    for path in _files():
        text = path.read_text(encoding="utf-8")
        found += [(path.name, m) for m in SKIPIF.findall(text) + SKIP_CALL.findall(text)]
    assert found, "ни одной причины пропуска не найдено — регулярное выражение сломано"
    bad = [(name, reason) for name, reason in found
           if reason not in CI_PROVIDED and not any(re.search(p, reason) for p in RUNNER_INAPPLICABLE_SKIPS)]
    assert not bad
