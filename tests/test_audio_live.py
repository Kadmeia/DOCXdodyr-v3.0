# -*- coding: utf-8 -*-
"""Живые проверки вкладки «Аудио и видео» на машине разработчика (раздел 13.3 ТЗ).

Идут тем же путём, что и интерфейс: `AudioJobQueue` → `run_job` с настоящим сайдкаром,
настоящими моделями и настоящим Pullenti. Нужны:

* `DOCXDODYR_AUDIO_TESTDATA` — каталог с `*.wav` и `*.truth.json`;
* `DOCXDODYR_AUDIO_ASSETS` (и `DOCXDODYR_AUDIO_SIDECAR`) — раскладка ассетов аудио;
* для записей с персональными данными — голос Milena и команда `say` (macOS).

На виртуальных машинах CI и без этих переменных тесты пропускаются.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import pytest

import app_paths
import audio_pipeline
import audio_protocol
from audio_jobs import AudioJobQueue
from audio_pipeline import PipelineError

CI_SKIP_REASON = "распознавание не запускается на виртуальных машинах CI"
NO_TESTDATA_REASON = "нет DOCXDODYR_AUDIO_TESTDATA"
NO_ASSETS_REASON = "нет ассетов аудио (DOCXDODYR_AUDIO_ASSETS)"
EXPECTED_SPEAKERS = {"d1_man_woman": 2, "d2_two_women": 2, "d3_three": 3, "d4_phone": 2}
CONTROL_PHRASES = ("погода сегодня хорошая", "встреча в среду")
PII_TEXT = (
    "Добрый день. Меня зовут Иванов Пётр Сергеевич, мой телефон плюс семь девятьсот шестнадцать "
    "сто двадцать три сорок пять шестьдесят семь. Номер паспорта сорок пять ноль один триста "
    "двадцать один шестьсот пятьдесят четыре. Погода сегодня хорошая. Встреча в среду."
)

live = pytest.mark.audio_live


def live_skip_reason(environ=None) -> str | None:
    """Причина пропуска живых тестов или None, если их можно запускать."""
    environ = os.environ if environ is None else environ
    if environ.get("GITHUB_ACTIONS") == "true":
        return CI_SKIP_REASON
    if not environ.get("DOCXDODYR_AUDIO_TESTDATA"):
        return NO_TESTDATA_REASON
    if not environ.get("DOCXDODYR_AUDIO_ASSETS") and not environ.get("DOCXDODYR_AUDIO_SIDECAR"):
        return NO_ASSETS_REASON
    return None


def test_live_skip_reasons_match_the_release_gate():
    from scripts.check_test_results import RUNNER_INAPPLICABLE_SKIPS

    assert live_skip_reason({"GITHUB_ACTIONS": "true", "DOCXDODYR_AUDIO_TESTDATA": "x"}) == CI_SKIP_REASON
    assert any(re.search(pattern, CI_SKIP_REASON) for pattern in RUNNER_INAPPLICABLE_SKIPS)
    assert live_skip_reason({}) == NO_TESTDATA_REASON
    assert live_skip_reason({"DOCXDODYR_AUDIO_TESTDATA": "x"}) == NO_ASSETS_REASON
    assert live_skip_reason({"DOCXDODYR_AUDIO_TESTDATA": "x", "DOCXDODYR_AUDIO_ASSETS": "y"}) is None


def test_measure_script_rejects_missing_input(tmp_path, capsys):
    from scripts import measure_audio_pipeline

    assert measure_audio_pipeline.main([str(tmp_path / "нет такого.wav")]) == 2
    assert measure_audio_pipeline.SPLIT_THRESHOLD_BYTES == 3 * 1024 ** 3


@pytest.fixture(scope="module")
def testdata() -> Path:
    reason = live_skip_reason()
    if reason:
        pytest.skip(reason)
    folder = Path(os.environ["DOCXDODYR_AUDIO_TESTDATA"])
    if not folder.is_dir():
        pytest.skip(NO_TESTDATA_REASON)
    return folder


@pytest.fixture(scope="module")
def backend(testdata):
    """Настоящий BackendApi с настоящим Pullenti (тем же, что использует интерфейс)."""
    from backend_api import BackendApi

    api = BackendApi(lazy_pullenti=True, background_mode=True)
    api.open_output_folder = False
    assert api.init_pullenti(), "Pullenti не инициализировался"
    return api


@pytest.fixture(scope="module")
def pii_recording(testdata, tmp_path_factory) -> Path:
    if shutil.which("say") is None:
        pytest.skip("нет команды say")
    voices = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=False).stdout
    if "Milena" not in voices:
        pytest.skip("нет голоса Milena")
    path = tmp_path_factory.mktemp("pii") / "запись с данными.wav"
    subprocess.run(["say", "-v", "Milena", "-o", str(path), "--data-format=LEI16@22050", PII_TEXT], check=True)
    return path


# ------------------------------------------------------------------ помощники

def run_via_queue(backend, source: Path, options: dict, timeout: float = 600.0):
    """Ставит файл в очередь (как drop на вкладку) и ждёт завершения. Возвращает (карточка, запись результата)."""
    queue = AudioJobQueue(backend, push=None, open_folder=lambda _folder: None)
    try:
        ids = queue.enqueue([str(source)], options)
        assert len(ids) == 1
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            card = next(j for j in queue.state()["jobs"] if j["id"] == ids[0])
            if card["status"] in ("done", "error", "cancelled"):
                return card, queue.resolve_result(card["result_id"])
            time.sleep(0.2)
        raise AssertionError("задача не завершилась за отведённое время")
    finally:
        queue.shutdown()


def text_options(**formats):
    chosen = {"docx": True, "md": True, "txt": False}
    chosen.update(formats)
    return {"mode": "text", "formats": chosen, "decoder": True, "report": {"md": True, "txt": False}}


def audio_options():
    return {"mode": "audio", "formats": {"docx": True, "md": True, "txt": False}, "decoder": True,
            "report": {"md": True, "txt": False}}


def copy_into(tmp_path: Path, source: Path, folder: str = "in", name: str | None = None) -> Path:
    target_dir = tmp_path / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / (name or source.name)
    shutil.copy(source, target)
    return target


def docx_text(path: Path) -> str:
    from docx import Document

    document = Document(path)
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


def speaker_count(audio_json: Path) -> int:
    data = audio_protocol.read_audio_json(audio_json)
    return len([s for s in data["speakers"] if s["index"] is not None])


def truth_count(testdata: Path, stem: str) -> int:
    truth = json.loads((testdata / f"{stem}.truth.json").read_text(encoding="utf-8"))
    return len({item["speaker"] for item in truth})


def normalized(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold().replace("ё", "е")).split())


def sidecar_recognizers() -> list[str]:
    """Процессы crispasr из раскладки ассетов этого запуска (чужие не считаются)."""
    marker = str(app_paths.get_audio_dir() / "bin" / "crispasr")
    listing = subprocess.run(["ps", "-A", "-o", "pid=,command="], capture_output=True, text=True, check=False).stdout
    return [line for line in listing.splitlines() if marker in line and "ps -A" not in line]


def work_folders() -> list[str]:
    return [p.name for p in Path(tempfile.gettempdir()).iterdir() if p.name.startswith(audio_pipeline.WORK_PREFIX)]


def recording_of_minutes(testdata: Path, target: Path, minutes: float) -> Path:
    """Склейка d3 до нужной длительности (для проверки отмены в середине распознавания)."""
    source = testdata / "d3_three.wav"
    with wave.open(str(source), "rb") as reader:
        params, frames = reader.getparams(), reader.readframes(reader.getnframes())
    seconds = params.nframes / params.framerate
    with wave.open(str(target), "wb") as writer:
        writer.setparams(params)
        for _ in range(max(1, int(minutes * 60 / seconds) + 1)):
            writer.writeframes(frames)
    return target


# --------------------------------------------------------------------- проверки

@live
@pytest.mark.parametrize("stem", sorted(EXPECTED_SPEAKERS))
def test_text_mode_speaker_count_matches_truth(backend, testdata, tmp_path, stem):
    assert EXPECTED_SPEAKERS[stem] == truth_count(testdata, stem)
    source = copy_into(tmp_path, testdata / f"{stem}.wav")
    card, entry = run_via_queue(backend, source, text_options(txt=True))
    assert card["status"] == "done", card
    assert speaker_count(entry.audio_json) == EXPECTED_SPEAKERS[stem]
    assert {".docx", ".md", ".txt"} <= {Path(n).suffix for n in card["files"]}


@live
def test_cyrillic_path_with_spaces_and_readable_documents(backend, testdata, tmp_path):
    source = copy_into(tmp_path, testdata / "d1_man_woman.wav", folder="Тест записи", name="Запись совещания.wav")
    card, entry = run_via_queue(backend, source, text_options())
    assert card["status"] == "done", card
    folder = source.parent
    docx = next(folder.glob("*.docx"))
    md = next(folder.glob("*.md"))
    assert "Запись совещания" in docx.name and "Запись совещания" in md.name
    assert "Расшифровка" in docx_text(docx)
    text = md.read_bytes().decode("utf-8")  # строгий UTF-8
    assert "Говорящий 1" in text
    assert speaker_count(entry.audio_json) == 2


@live
def test_text_mode_restores_original_values(backend, pii_recording, tmp_path):
    from document_restorer import find_decoder_near_document, restore_document

    source = copy_into(tmp_path, pii_recording)
    card, entry = run_via_queue(backend, source, text_options())
    assert card["status"] == "done", card
    folder = source.parent
    md = next(folder.glob("*протокол.md"))
    docx = next(folder.glob("*протокол.docx"))
    decoder = find_decoder_near_document(md)
    assert decoder is not None and decoder.name.endswith("_Дешифратор.json")
    mapping = json.loads(decoder.read_text(encoding="utf-8"))
    originals = [v["original"] for k, v in mapping.items() if isinstance(v, dict) and v.get("original")]
    assert originals, "в записи не найдено ни одного значения для замены"
    shared = md.read_text(encoding="utf-8") + docx_text(docx)
    assert all(value not in shared for value in originals)
    restored_md = restore_document(md, output_path=folder / "восстановлено.md")
    restored_docx = restore_document(docx, output_path=folder / "восстановлено.docx")
    for restored in (restored_md.read_text(encoding="utf-8"), docx_text(restored_docx)):
        assert all(value in restored for value in originals)


@live
def test_audio_mode_bleeps_personal_data(backend, pii_recording, tmp_path):
    source = copy_into(tmp_path, pii_recording)
    # Исходные значения берём из распознавания в режиме «Текст».
    first, entry = run_via_queue(backend, source, text_options())
    assert first["status"] == "done", first
    decoder = next(source.parent.glob("*_Дешифратор.json"))
    mapping = json.loads(decoder.read_text(encoding="utf-8"))
    originals = [v["original"] for v in mapping.values() if isinstance(v, dict) and v.get("original")]
    assert originals

    card, _entry = run_via_queue(backend, source, audio_options())
    assert card["status"] == "done", card
    bleeped = next(source.parent.glob("*запикано.wav"))
    report = next(source.parent.glob("*отчёт.md")).read_text(encoding="utf-8")
    assert "Интервалов:" in report
    assert "Сетевая изоляция: sandbox-exec" in report or sys.platform != "darwin"
    for value in originals:
        assert value not in report

    recheck_dir = tmp_path / "повторная проверка"
    recheck_dir.mkdir()
    again = recheck_dir / bleeped.name
    shutil.copy(bleeped, again)
    second, second_entry = run_via_queue(backend, again, text_options(docx=False))
    assert second["status"] == "done", second
    transcript = " ".join(t["text"] for t in audio_protocol.read_audio_json(second_entry.audio_json)["turns"])
    heard = normalized(transcript)
    for value in originals:
        for token in re.findall(r"\w{4,}", value.casefold()):
            assert token not in heard, "значение слышно после запикивания"
    for phrase in CONTROL_PHRASES:
        assert phrase in heard, "контрольная фраза потеряна"


@live
def test_logs_audio_json_and_report_hold_no_personal_data(backend, pii_recording, tmp_path, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    source = copy_into(tmp_path, pii_recording)
    card, entry = run_via_queue(backend, source, text_options())
    assert card["status"] == "done", card
    folder = source.parent
    originals = [v["original"] for v in
                 json.loads(next(folder.glob("*_Дешифратор.json")).read_text(encoding="utf-8")).values()
                 if isinstance(v, dict) and v.get("original")]
    assert originals
    audio_json_text = entry.audio_json.read_text(encoding="utf-8")
    run_via_queue(backend, source, audio_options())
    report = next(folder.glob("*отчёт.md")).read_text(encoding="utf-8")
    logged = caplog.text
    for value in originals:
        assert value not in audio_json_text
        assert value not in report
        assert value not in logged
    for phrase in CONTROL_PHRASES:
        assert phrase not in normalized(logged + report)


@live
def test_rename_participants_updates_all_documents(backend, testdata, tmp_path):
    from document_restorer import find_decoder_near_document

    source = copy_into(tmp_path, testdata / "d1_man_woman.wav")
    card, entry = run_via_queue(backend, source, text_options(txt=True))
    assert card["status"] == "done", card
    audio_json = entry.audio_json
    before = audio_protocol.read_audio_json(audio_json)
    assert len([s for s in before["speakers"] if s["index"] is not None]) == 2
    audio_protocol.apply_speaker_names(audio_json, {"0": "Анна Петрова", "1": "Борис"})
    after = audio_protocol.read_audio_json(audio_json)
    assert [s["name"] for s in after["speakers"] if s["index"] is not None] == ["Анна Петрова", "Борис"]
    folder = audio_json.parent
    for path in (next(folder.glob("*.md")), next(folder.glob("*.txt"))):
        text = path.read_text(encoding="utf-8")
        assert "Анна Петрова" in text and "Борис" in text and "Говорящий 1" not in text
    assert "Анна Петрова" in docx_text(next(folder.glob("*.docx")))
    assert find_decoder_near_document(next(folder.glob("*.md"))) is None  # в записи нет данных для замены


@live
def test_rename_participants_keeps_decoder_working(backend, pii_recording, tmp_path):
    from document_restorer import find_decoder_near_document, restore_document

    source = copy_into(tmp_path, pii_recording)
    card, entry = run_via_queue(backend, source, text_options())
    assert card["status"] == "done", card
    folder = source.parent
    decoder_before = next(folder.glob("*_Дешифратор.json"))
    originals = [v["original"] for v in json.loads(decoder_before.read_text(encoding="utf-8")).values()
                 if isinstance(v, dict) and v.get("original")]
    assert originals
    audio_protocol.apply_speaker_names(entry.audio_json, {"0": "Мария Смирнова"})
    md = next(folder.glob("*протокол.md"))
    docx = next(folder.glob("*протокол.docx"))
    assert "Мария Смирнова" in md.read_text(encoding="utf-8")
    assert find_decoder_near_document(md) == decoder_before
    restored = restore_document(md, output_path=folder / "восстановлено.md").read_text(encoding="utf-8")
    assert all(value in restored for value in originals)
    restored_docx = docx_text(restore_document(docx, output_path=folder / "восстановлено.docx"))
    assert all(value in restored_docx for value in originals)


@live
def test_cancel_in_the_middle_leaves_no_processes_and_no_work(backend, testdata, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    (tmp_path / "in").mkdir()
    long_source = recording_of_minutes(testdata, tmp_path / "in" / "длинная запись.wav", 8)
    assert not sidecar_recognizers()
    queue = AudioJobQueue(backend, push=None, open_folder=lambda _folder: None)
    try:
        job_id = queue.enqueue([str(long_source)], text_options())[0]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not sidecar_recognizers():
            time.sleep(0.05)
        assert sidecar_recognizers(), "распознавание не запустилось"
        started = time.monotonic()
        assert queue.cancel(job_id)
        while time.monotonic() < deadline:
            card = next(j for j in queue.state()["jobs"] if j["id"] == job_id)
            if card["status"] in ("done", "error", "cancelled"):
                break
            time.sleep(0.05)
        assert card["status"] == "cancelled", card
        assert time.monotonic() - started < 15
        time.sleep(0.5)
        assert sidecar_recognizers() == []
        assert work_folders() == []
        assert sorted(p.name for p in long_source.parent.iterdir()) == [long_source.name]
    finally:
        queue.shutdown()


@live
def test_run_job_cancelled_before_start_raises(backend, testdata, tmp_path):
    source = copy_into(tmp_path, testdata / "d1_man_woman.wav")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(PipelineError) as raised:
        audio_pipeline.run_job(audio_pipeline.AudioJob(input_path=source, backend=backend), cancel, None)
    assert raised.value.code == "E_CANCELLED"
