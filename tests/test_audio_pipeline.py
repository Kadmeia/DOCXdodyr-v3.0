# -*- coding: utf-8 -*-
"""Конвейер аудио (раздел 6.5): подставной сайдкар + синтетический детектор.

Режимы «Текст» и «Аудио», дешифратор и восстановление, не-перезапись и группы,
владелец work (owner.lock), удаление work, отмена с откатом, журнал без текста."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from docx import Document

import audio_pipeline
import audio_protocol
import audio_sidecar
from audio_pipeline import AudioJob, PipelineError, run_job
from document_restorer import META_KEY, find_decoder_near_document, restore_document

from tests.test_pptx_and_text_anonymization import _build_test_backend

FAKE = Path(__file__).parent / "fixtures" / "audio" / "fake_sidecar.py"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="flock/права POSIX")

PERSON = "Иванов Иван Иванович"
SPEECH_WORDS = ["Здравствуйте", "ООО «Вектор»"]


def make_turn(speaker, text, from_ms, step=400, words=True):
    tokens = text.split()
    turn = {"speaker": speaker, "from_ms": from_ms, "to_ms": from_ms + step * len(tokens), "text": text,
            "segment_ids": [0]}
    turn["words"] = [{"t": t, "from": from_ms + i * step, "to": from_ms + (i + 1) * step}
                     for i, t in enumerate(tokens)] if words else []
    return turn


def default_turns():
    turns = [
        make_turn(0, f"Здравствуйте, меня зовут {PERSON}.", 1000),
        make_turn(1, "Это ООО «Вектор», слушаю вас.", 5000),
        make_turn(0, f"{PERSON} подтверждает.", 8000),
        make_turn(None, "Шум.", 12000),
    ]
    return {"version": 1, "duration_ms": 60000, "turns": turns, "speakers": []}


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.fake_dir = tmp_path / "fake"
        self.fake_dir.mkdir()
        shutil.copy(FAKE, self.fake_dir / "fake_sidecar.py")
        self.mode_file = self.fake_dir / "mode.json"
        command = [sys.executable, str(self.fake_dir / "fake_sidecar.py"), "--mode-file", str(self.mode_file)]
        monkeypatch.setattr(audio_sidecar, "_base_command", lambda: list(command))
        assets = tmp_path / "assets"
        assets.mkdir()
        (assets / "models").mkdir()
        (assets / "models" / "m.bin").write_bytes(b"model")
        entry = {"sha256": hashlib.sha256(b"model").hexdigest(), "size": 5, "exec": False}
        (assets / "manifest.json").write_text(
            json.dumps({"version": 1, "files": {"models/m.bin": entry}, "crispasr": "0", "ffmpeg": "0",
                        "sidecar": "1"}), encoding="utf-8")
        monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(assets))
        self.temp_root = tmp_path / "system tmp"
        self.temp_root.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(self.temp_root))
        self.inbox = tmp_path / "Входящие записи"
        self.inbox.mkdir()
        self.source = self.inbox / "Запись совещания.m4a"
        self.source.write_bytes(b"not-really-audio")
        self.backend = _build_test_backend(monkeypatch)
        self.init_calls = []
        self.backend.init_pullenti = lambda: (self.init_calls.append(1), True)[1]
        self.scenario(turns=default_turns())

    def scenario(self, **pipeline):
        self.mode_file.write_text(json.dumps({"pipeline": pipeline}, ensure_ascii=False), encoding="utf-8")

    def calls(self):
        path = self.mode_file.with_suffix(".calls.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def job(self, **kwargs):
        kwargs.setdefault("input_path", self.source)
        return AudioJob(backend=self.backend, **kwargs)

    def run(self, cancel=None, **kwargs):
        reports = []
        result = run_job(self.job(**kwargs), cancel or threading.Event(),
                         lambda status, percent=None, label=None, **extra: reports.append((status, percent, label, extra)))
        return result, reports

    def leftovers(self):
        return sorted(p.name for p in self.temp_root.iterdir())

    def outputs(self):
        return sorted(p.name for p in self.inbox.iterdir() if p != self.source)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def docx_text(path: Path) -> str:
    document = Document(path)
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


GROUP = "Запись совещания – протокол"


# ------------------------------------------------------------------ режим «Текст»

def test_text_mode_end_to_end(env):
    result, reports = env.run()
    names = env.outputs()
    assert names == sorted([GROUP + ".docx", GROUP + ".md", GROUP + ".audio.json", GROUP + "_Дешифратор.json"])
    assert sorted(p.name for p in result.files) == names
    assert result.audio_json == env.inbox / (GROUP + ".audio.json")
    assert result.group == GROUP and result.mode == "text"
    assert result.entities_replaced == 3
    md = (env.inbox / (GROUP + ".md")).read_text(encoding="utf-8")
    assert PERSON not in md and "Вектор" not in md and "Иванов" not in md
    assert "[ФИО_1]" in md and "Запись совещания" in md
    assert PERSON not in docx_text(env.inbox / (GROUP + ".docx"))
    assert env.leftovers() == []
    assert env.init_calls


def test_text_mode_audio_json(env):
    env.run()
    path = env.inbox / (GROUP + ".audio.json")
    data = audio_protocol.read_audio_json(path)
    assert data["mode"] == "text" and data["language"] == "ru" and data["group"] == GROUP
    assert data["documents"] == [GROUP + ".docx", GROUP + ".md"]
    assert data["decoder"] == GROUP + "_Дешифратор.json"
    assert data["isolation"] == "sandbox-exec"
    assert data["duration_ms"] == 60000
    assert data["entities_replaced"] == 3
    assert [s["index"] for s in data["speakers"]] == [0, 1, None]
    assert [s["turns"] for s in data["speakers"]] == [2, 1, 1]
    assert len(data["turns"]) == 4 and "words" not in data["turns"][0]
    raw = path.read_text(encoding="utf-8")
    assert "Иванов" not in raw and "Вектор" not in raw and str(env.inbox) not in raw
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_text_mode_restore_via_document_restorer(env):
    env.run()
    docx = env.inbox / (GROUP + ".docx")
    md = env.inbox / (GROUP + ".md")
    decoder = env.inbox / (GROUP + "_Дешифратор.json")
    assert find_decoder_near_document(md) == decoder
    assert find_decoder_near_document(docx) == decoder
    restored_md = restore_document(md, output_path=env.inbox / "restored.md")
    assert PERSON in Path(restored_md).read_text(encoding="utf-8")
    restored_docx = restore_document(docx, output_path=env.inbox / "restored.docx")
    assert PERSON in docx_text(Path(restored_docx))
    meta = json.loads(decoder.read_text(encoding="utf-8"))[META_KEY]
    records = {d["filename"]: d for d in meta["documents"]}
    assert set(records) == {GROUP + ".docx", GROUP + ".md"}
    assert records[GROUP + ".md"]["sha256"] == sha(md)
    assert records[GROUP + ".docx"]["sha256"] == sha(docx)
    assert all(d.get("forms") for d in records.values())


def test_find_decoder_ignores_audio_json(env):
    env.run(decoder=False)
    assert not list(env.inbox.glob("*Дешифратор*"))
    data = audio_protocol.read_audio_json(env.inbox / (GROUP + ".audio.json"))
    assert data["decoder"] is None
    assert find_decoder_near_document(env.inbox / (GROUP + ".md")) is None


def test_zero_replacements_creates_no_decoder(env):
    turns = {"version": 1, "duration_ms": 9000, "turns": [make_turn(0, "Просто разговор о погоде.", 100)], "speakers": []}
    env.scenario(turns=turns, duration_ms=9000)
    result, _ = env.run()
    assert result.entities_replaced == 0
    assert not list(env.inbox.glob("*Дешифратор*"))
    assert audio_protocol.read_audio_json(env.inbox / (GROUP + ".audio.json"))["decoder"] is None


def test_formats_selection(env):
    env.run(formats={"docx": False, "md": False, "txt": True})
    assert env.outputs() == sorted([GROUP + ".txt", GROUP + ".audio.json", GROUP + "_Дешифратор.json"])


def test_no_formats_is_options_error_and_nothing_started(env):
    with pytest.raises(PipelineError) as info:
        env.run(formats={"docx": False, "md": False, "txt": False})
    assert info.value.code == "E_OPTIONS"
    assert env.calls() == [] and env.leftovers() == []


def test_missing_input_is_reported(env):
    env.source.unlink()
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_INPUT_MISSING"
    assert env.leftovers() == []


def test_cyrillic_and_spaces_in_paths(env):
    nested = env.tmp / "Папка с пробелами" / "Ещё одна"
    nested.mkdir(parents=True)
    source = nested / "Моя запись 1.m4a"
    source.write_bytes(b"x")
    result, _ = env.run(input_path=source)
    assert result.output_dir == nested.resolve()
    assert (nested / "Моя запись 1 – протокол.md").is_file()
    call = [c for c in env.calls() if c["sub"] == "prepare"][0]
    assert str(source) in call["argv"]


def test_filename_with_personal_data_is_masked_and_not_reviewed(env):
    source = env.inbox / "Иванов Иван Иванович_встреча.m4a"
    source.write_bytes(b"x")
    result, _ = env.run(input_path=source)
    assert all("Иванов" not in p.name for p in result.files)
    assert "Иванов" not in (result.group or "")
    assert not getattr(env.backend, "_review_private", {})
    queue = getattr(env.backend, "review_queue", None)
    assert not (queue.items() if queue is not None else [])


def test_review_queue_stays_empty_after_job(env):
    env.run()
    assert not getattr(env.backend, "_review_private", {})
    queue = getattr(env.backend, "review_queue", None)
    assert not (queue.items() if queue is not None else [])


# ---------------------------------------------------------- не-перезапись и группы

def test_second_run_makes_group_two_and_keeps_first_decoder(env):
    env.run()
    first_decoder = env.inbox / (GROUP + "_Дешифратор.json")
    before = sha(first_decoder)
    first_docs = {p: sha(p) for p in (env.inbox / (GROUP + ".docx"), env.inbox / (GROUP + ".md"))}
    result, _ = env.run()
    group2 = GROUP + " 2"
    assert result.group == group2
    assert sha(first_decoder) == before
    assert {p: sha(p) for p in first_docs} == first_docs
    assert (env.inbox / (group2 + "_Дешифратор.json")).is_file()
    for name in (GROUP, group2):
        md = env.inbox / (name + ".md")
        restored = restore_document(md, output_path=env.inbox / (name + ".restored.md"))
        assert PERSON in Path(restored).read_text(encoding="utf-8")
    assert find_decoder_near_document(env.inbox / (group2 + ".md")) == env.inbox / (group2 + "_Дешифратор.json")


def test_existing_decoder_alone_occupies_group(env):
    occupied = env.inbox / (GROUP + "_Дешифратор.json")
    occupied.write_text("{}", encoding="utf-8")
    result, _ = env.run()
    assert result.group == GROUP + " 2"
    assert occupied.read_text(encoding="utf-8") == "{}"


def test_existing_files_never_replaced_on_publish_race(env, monkeypatch):
    real = audio_protocol.publish_no_overwrite
    state = {"raced": False}

    def racing(tmp, final):
        if not state["raced"] and str(final).endswith(".md"):
            state["raced"] = True
            Path(final).write_text("чужой файл", encoding="utf-8")
        return real(tmp, final)

    monkeypatch.setattr(audio_protocol, "publish_no_overwrite", racing)
    result, _ = env.run()
    assert (env.inbox / (GROUP + ".md")).read_text(encoding="utf-8") == "чужой файл"
    assert result.group == GROUP + " 2"
    assert not (env.inbox / (GROUP + ".docx")).exists()  # частичная группа первой попытки откатана
    assert not (env.inbox / (GROUP + ".audio.json")).exists()


# ---------------------------------------------------------------- режим «Аудио»

def test_audio_mode_intervals_bleep_and_report(env):
    env.scenario(turns=default_turns(), decoder="ffmpeg")
    result, _ = env.run(mode="audio")
    wav = env.inbox / "Запись совещания – запикано.wav"
    report = env.inbox / "Запись совещания – отчёт.md"
    assert wav.read_bytes() == b"RIFFfake-bleeped-wav"
    assert report.is_file()
    assert sorted(p.name for p in result.files) == sorted([wav.name, report.name])
    assert not list(env.inbox.glob("*.audio.json")) and not list(env.inbox.glob("*Дешифратор*"))
    bleep = [c for c in env.calls() if c["sub"] == "bleep"][0]
    assert bleep["argv"][bleep["argv"].index("--force-decoder") + 1] == "ffmpeg"
    intervals = bleep["intervals"]
    assert intervals and all(set(i) == {"from_ms", "to_ms"} for i in intervals)
    starts = [i["from_ms"] for i in intervals]
    assert starts == sorted(starts)
    assert all(a["to_ms"] < b["from_ms"] for a, b in zip(intervals, intervals[1:]))
    assert all(i["from_ms"] >= 0 and i["to_ms"] <= 60000 for i in intervals)
    assert result.intervals == len(intervals)
    assert env.leftovers() == []


def test_audio_mode_exact_interval_values(env):
    turns = {"version": 1, "duration_ms": 60000, "speakers": [], "turns": [
        make_turn(0, "Меня зовут Иванов Иван Иванович сегодня.", 1000),
    ]}
    env.scenario(turns=turns)
    env.run(mode="audio")
    bleep = [c for c in env.calls() if c["sub"] == "bleep"][0]
    # слова: Меня 1000, зовут 1400, Иванов 1800, Иван 2200, Иванович 2600 (до 3000) -> запас 150
    assert bleep["intervals"] == [{"from_ms": 1650, "to_ms": 3150}]


def test_audio_mode_report_has_no_personal_data(env):
    env.run(mode="audio", report={"md": True, "txt": True})
    md = (env.inbox / "Запись совещания – отчёт.md").read_text(encoding="utf-8")
    txt = (env.inbox / "Запись совещания – отчёт.txt").read_text(encoding="utf-8")
    for text in (md, txt):
        for secret in ("Иванов", "Вектор", "Здравствуйте", "слушаю"):
            assert secret not in text
        assert "ФИО" in text and "Наименование" in text
        assert "sandbox-exec" in text
    assert "00:02.050" in md  # ФИО из первой реплики: слова 2200-3400 мс, запас 150 мс
    assert "Интервалов" in md


def test_audio_mode_group_numbers_shared_and_never_overwrite(env):
    env.run(mode="audio")
    first = (env.inbox / "Запись совещания – запикано.wav").read_bytes()
    env.run(mode="audio")
    assert (env.inbox / "Запись совещания – запикано 2.wav").is_file()
    assert (env.inbox / "Запись совещания – отчёт 2.md").is_file()
    assert (env.inbox / "Запись совещания – запикано.wav").read_bytes() == first
    (env.inbox / "Запись совещания – отчёт 3.md").write_text("занято", encoding="utf-8")
    env.run(mode="audio")
    assert (env.inbox / "Запись совещания – запикано 4.wav").is_file()


def test_audio_mode_without_findings_still_produces_wav_and_empty_report(env):
    turns = {"version": 1, "duration_ms": 5000, "speakers": [], "turns": [make_turn(0, "Погода хорошая.", 100)]}
    env.scenario(turns=turns, duration_ms=5000)
    result, _ = env.run(mode="audio")
    assert result.intervals == 0
    assert [c for c in env.calls() if c["sub"] == "bleep"][0]["intervals"] == []
    assert "Интервалов: 0" in (env.inbox / "Запись совещания – отчёт.md").read_text(encoding="utf-8")


def test_audio_mode_mixed_turn_is_bleeped_whole(env):
    mixed = make_turn(0, "Начало.", 2000, step=500)
    mixed["text"] = f"Начало. {PERSON} в безсловном хвосте."
    mixed["segment_ids"] = [0, 1]
    mixed["to_ms"] = 9000
    clean = make_turn(1, "Ничего особенного.", 20000)
    env.scenario(turns={"version": 1, "duration_ms": 60000, "speakers": [], "turns": [mixed, clean]})
    result, _ = env.run(mode="audio")
    intervals = [c for c in env.calls() if c["sub"] == "bleep"][0]["intervals"]
    assert intervals == [{"from_ms": 1850, "to_ms": 9150}]
    report = (env.inbox / "Запись совещания – отчёт.md").read_text(encoding="utf-8")
    assert "весь отрезок" in report


def test_audio_mode_wordless_turn_is_bleeped_whole(env):
    turn = make_turn(0, f"Это {PERSON}.", 3000, words=False)
    turn["to_ms"] = 8000
    env.scenario(turns={"version": 1, "duration_ms": 60000, "speakers": [], "turns": [turn]})
    env.run(mode="audio")
    intervals = [c for c in env.calls() if c["sub"] == "bleep"][0]["intervals"]
    assert intervals == [{"from_ms": 2850, "to_ms": 8150}]


def test_audio_mode_zero_duration_is_internal_error(env):
    env.scenario(duration_ms=0, turns={"version": 1, "duration_ms": 0, "speakers": [],
                                       "turns": [make_turn(0, f"Это {PERSON}.", 3000)]})
    with pytest.raises(PipelineError) as info:
        env.run(mode="audio")
    assert info.value.code == "E_INTERNAL"
    assert not any(c["sub"] == "bleep" for c in env.calls())
    assert env.outputs() == []


def test_audio_mode_partially_unbleepable_replacements_is_internal_error(env):
    ok = make_turn(0, f"Это {PERSON}.", 3000)
    late = make_turn(1, f"Это {PERSON}.", 70000)
    env.scenario(turns={"version": 1, "duration_ms": 60000, "speakers": [], "turns": [ok, late]})
    with pytest.raises(PipelineError) as info:
        env.run(mode="audio")
    assert info.value.code == "E_INTERNAL"
    assert not any(c["sub"] == "bleep" for c in env.calls())
    assert env.outputs() == []


def test_audio_mode_replacements_without_intervals_is_internal_error(env):
    late = make_turn(0, f"Это {PERSON}.", 70000)
    env.scenario(turns={"version": 1, "duration_ms": 60000, "speakers": [], "turns": [late]})
    with pytest.raises(PipelineError) as info:
        env.run(mode="audio")
    assert info.value.code == "E_INTERNAL"
    assert not any(c["sub"] == "bleep" for c in env.calls())
    assert env.outputs() == []


def test_text_mode_unaffected_by_mixed_turn(env):
    mixed = make_turn(0, "Начало.", 2000, step=500)
    mixed["text"] = f"Начало. {PERSON} в хвосте."
    env.scenario(turns={"version": 1, "duration_ms": 60000, "speakers": [], "turns": [mixed]})
    env.run()
    md = (env.inbox / (GROUP + ".md")).read_text(encoding="utf-8")
    assert "Иванов" not in md and "[ФИО_1]" in md


# ------------------------------------------------------- work, блокировка, права

@posix_only
def test_work_is_private_locked_and_removed(env):
    env.run()
    calls = env.calls()
    assert [c["sub"] for c in calls] == ["prepare", "transcribe", "turns"]
    for call in calls:
        assert call["work_mode"] == "0o700"
        assert call["lock_exists"] is True and call["lock_held"] is True
        work = Path(call["argv"][call["argv"].index("--work") + 1])
        assert work.name.startswith("docxdodyr-audio-") and work.parent == env.temp_root
        assert not work.exists()
    assert env.leftovers() == []


def test_work_removed_on_sidecar_error(env):
    env.scenario(turns=default_turns(), fail={"transcribe": {"code": "E_ASR_FAILED", "exit": 7}})
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_ASR_FAILED"
    assert info.value.user_message == "Не удалось распознать речь. Подробности в журнале."
    assert env.leftovers() == [] and env.outputs() == []


def test_error_reason_is_kept(env):
    env.scenario(turns=default_turns(), fail={"prepare": {"code": "E_ASSETS", "exit": 9, "reason": "non_ascii_path"}})
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_ASSETS" and info.value.reason == "non_ascii_path"
    assert "латинскими" in info.value.user_message


def test_usage_error_is_shown_as_internal(env):
    env.scenario(turns=default_turns(), fail={"prepare": {"code": "E_USAGE", "exit": 2}})
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_INTERNAL"


def test_work_removed_on_cancel_during_recognition(env):
    env.scenario(turns=default_turns(), hang="transcribe")
    cancel = threading.Event()

    def report(status, percent=None, label=None, **extra):
        if status == "recognizing":
            cancel.set()

    with pytest.raises(PipelineError) as info:
        run_job(env.job(), cancel, report)
    assert info.value.code == "E_CANCELLED"
    assert env.leftovers() == [] and env.outputs() == []


def test_cancel_before_start_makes_nothing(env):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(PipelineError) as info:
        env.run(cancel=cancel)
    assert info.value.code == "E_CANCELLED"
    assert env.leftovers() == [] and env.outputs() == []


def test_cancel_during_analysis(env):
    cancel = threading.Event()

    def report(status, percent=None, label=None, **extra):
        if status == "analyzing" and percent and percent > 82:
            cancel.set()

    with pytest.raises(PipelineError) as info:
        run_job(env.job(), cancel, report)
    assert info.value.code == "E_CANCELLED"
    assert env.leftovers() == [] and env.outputs() == []


def test_cancel_during_publication_rolls_back_whole_group(env, monkeypatch):
    cancel = threading.Event()
    real = audio_protocol.publish_no_overwrite
    published = []

    def spying(tmp, final):
        result = real(tmp, final)
        published.append(result)
        cancel.set()  # после первого опубликованного файла
        return result

    monkeypatch.setattr(audio_protocol, "publish_no_overwrite", spying)
    with pytest.raises(PipelineError) as info:
        env.run(cancel=cancel)
    assert info.value.code == "E_CANCELLED"
    assert published
    assert env.outputs() == []
    assert env.leftovers() == []


def test_cancel_after_decoder_saved_removes_decoder_and_audio_json(env, monkeypatch):
    cancel = threading.Event()
    real = audio_pipeline.publish_binding

    def after_binding(*args, **kwargs):
        result = real(*args, **kwargs)
        cancel.set()
        return result

    monkeypatch.setattr(audio_pipeline, "publish_binding", after_binding)
    with pytest.raises(PipelineError) as info:
        env.run(cancel=cancel)
    assert info.value.code == "E_CANCELLED"
    assert env.outputs() == []


def test_failure_during_publication_rolls_back(env, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("диск")

    monkeypatch.setattr(audio_pipeline, "publish_binding", broken)
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_OUT_WRITE"
    assert env.outputs() == [] and env.leftovers() == []


def test_work_removal_retries(env, monkeypatch):
    real = shutil.rmtree
    attempts = []

    def flaky(path, *args, **kwargs):
        if Path(path).name.startswith("docxdodyr-audio-"):
            attempts.append(1)
            if len(attempts) < 3:
                raise PermissionError("handle ещё занят")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", flaky)
    monkeypatch.setattr(audio_pipeline.time, "sleep", lambda s: None)
    env.run()
    assert len(attempts) == 3
    assert env.leftovers() == []


@posix_only
def test_cleanup_orphan_work_dirs_respects_lock(env):
    import fcntl
    orphan = env.temp_root / "docxdodyr-audio-orphan"
    orphan.mkdir()
    (orphan / "owner.lock").write_bytes(b"0")
    (orphan / "result.json").write_text("{}", encoding="utf-8")
    busy = env.temp_root / "docxdodyr-audio-busy"
    busy.mkdir()
    handle = open(busy / "owner.lock", "wb")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    other = env.temp_root / "unrelated"
    other.mkdir()
    try:
        removed = audio_pipeline.cleanup_orphan_work_dirs()
    finally:
        handle.close()
    assert removed == 1
    assert not orphan.exists() and busy.exists() and other.exists()


# -------------------------------------------------------------------- Pullenti

def test_pullenti_failure_is_reported(env):
    env.backend.init_pullenti = lambda: False
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_PULLENTI"
    assert info.value.user_message == "Не удалось обезличить текст."
    assert env.leftovers() == [] and env.outputs() == []


def test_pullenti_exception_is_reported(env):
    def boom():
        raise RuntimeError("не загрузилось")

    env.backend.init_pullenti = boom
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_PULLENTI"


def test_engine_failure_during_turns_is_pullenti_error(env):
    def broken(text, state):
        raise RuntimeError("сбой движка " + text)

    env.backend.anonymize_transcript_text = broken
    with pytest.raises(PipelineError) as info:
        env.run()
    assert info.value.code == "E_PULLENTI"
    assert "Здравствуйте" not in str(info.value)
    assert env.leftovers() == [] and env.outputs() == []


# ----------------------------------------------------- прогресс, журнал, гейт

def test_progress_is_monotonic_and_ordered(env):
    _, reports = env.run()
    statuses = []
    for status, *_ in reports:
        if not statuses or statuses[-1] != status:
            statuses.append(status)
    assert statuses == ["preparing", "recognizing", "analyzing", "writing", "done"]
    percents = [p for _, p, _, _ in reports if p is not None]
    assert percents == sorted(percents) and percents[0] == 0 and percents[-1] == 100
    labels = {label for _, _, label, _ in reports if label}
    assert {"Распознавание речи", "Разделение по говорящим"} <= labels
    assert any(extra.get("indeterminate") for _, _, _, extra in reports)


def test_analysis_gate_wraps_analysis_only(env):
    order = []

    class Gate:
        def __enter__(self):
            order.append(("enter", [c["sub"] for c in env.calls()]))

        def __exit__(self, *exc):
            order.append(("exit", len(env.init_calls)))
            return False

    result, _ = env.run(analysis_gate=lambda cancel, report: Gate())
    assert order[0] == ("enter", ["prepare", "transcribe", "turns"])
    assert order[1][0] == "exit"


def test_gate_cancel_while_waiting(env):
    class Gate:
        def __enter__(self):
            raise PipelineError("E_CANCELLED")

        def __exit__(self, *exc):
            return False

    with pytest.raises(PipelineError) as info:
        env.run(analysis_gate=lambda cancel, report: Gate())
    assert info.value.code == "E_CANCELLED"
    assert env.leftovers() == [] and env.init_calls == []


def test_log_has_no_speech_or_replacement_values(env, caplog):
    env.backend.custom_replacements = {"секретный проект => [Проект]"}
    turns = default_turns()
    turns["turns"].append(make_turn(1, "Обсудим секретный проект завтра.", 15000))
    env.scenario(turns=turns)
    with caplog.at_level(logging.DEBUG):
        env.run()
        env.run(mode="audio")
    text = caplog.text
    for secret in ("секретный", "Иванов", "Иван Иванович", "Вектор", "Здравствуйте", "Обсудим", "слушаю"):
        assert secret not in text
    assert str(env.inbox) not in text


def test_warnings_for_many_speakers(env):
    turns = {"version": 1, "duration_ms": 60000, "speakers": [],
             "turns": [make_turn(i, "Реплика номер.", 1000 * i) for i in range(9)]}
    env.scenario(turns=turns)
    result, _ = env.run()
    assert any("больше 8 говорящих" in w for w in result.warnings)
