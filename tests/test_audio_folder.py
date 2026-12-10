# -*- coding: utf-8 -*-
"""Папка целиком на вкладке «Аудио»: подпапка результатов, вложенные папки, общий дешифратор,
продолжение комплекта, отмена, ошибка одной записи и имена говорящих по нескольким записям."""

from __future__ import annotations

import hashlib
import json
import struct
import threading
import time
import wave
from pathlib import Path

import pytest

import audio_folder
import audio_jobs
import audio_protocol
import audio_sidecar
from audio_jobs import AudioJobQueue
from audio_pipeline import JobResult, PipelineError
from document_restorer import META_KEY, find_decoder_near_document, restore_document

from tests.test_audio_pipeline import Env, PERSON, default_turns, make_turn

OUT = audio_folder.OUTPUT_DIR_NAME


@pytest.fixture(autouse=True)
def _stop_queues(monkeypatch):
    """Очереди, созданные тестом, останавливаются в конце: рабочая нить не переживает тест."""
    created = []
    original = AudioJobQueue.__init__

    def tracked(self, *args, **kwargs):
        original(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(AudioJobQueue, "__init__", tracked)
    yield
    for queue in created:
        queue.shutdown()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def wait_for(predicate, timeout=20.0, step=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def make_tree(base: Path) -> Path:
    root = base / "Папка записей"
    (root / "Встречи" / "Июнь").mkdir(parents=True)
    (root / OUT / "Старое").mkdir(parents=True)
    (root / "первая.m4a").write_bytes(b"one")
    (root / "вторая.mp3").write_bytes(b"two")
    (root / "Встречи" / "Июнь" / "третья.wav").write_bytes(b"three")
    (root / "заметка.txt").write_text("не запись", encoding="utf-8")
    (root / OUT / "Старое" / "готовая.m4a").write_bytes(b"skip-me")
    return root


def run_folder(env, root, **kwargs):
    queue = AudioJobQueue(env.backend, options={"mode": "text", "decoder": True}, throttle=0.0)
    result = queue.enqueue_folder(root, **kwargs)
    assert result["ok"], result
    folder_id = result["folder_id"]

    def finished():
        folder = next(f for f in queue.state()["folders"] if f["id"] == folder_id)
        return folder["finished"]

    assert wait_for(finished)
    return queue, result


def sha_tree(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_collect_skips_output_hidden_and_links(tmp_path):
    root = make_tree(tmp_path)
    (root / ".скрытая.m4a").write_bytes(b"x")
    (root / "Обезличенные документы").mkdir()
    (root / "Обезличенные документы" / "в документах.m4a").write_bytes(b"x")
    found = audio_folder.collect_media_files(root, audio_jobs.AUDIO_EXTENSIONS)
    assert [p.name for p in found] == ["первая.m4a", "вторая.mp3", "третья.wav"] or \
        sorted(p.name for p in found) == sorted(["первая.m4a", "вторая.mp3", "третья.wav"])


def test_folder_run_results_in_subfolder_sources_untouched(env):
    root = make_tree(env.tmp)
    before = {k: v for k, v in sha_tree(root).items() if not k.startswith(OUT)}
    queue, started = run_folder(env, root)
    assert started["count"] == 3 and started["output_name"] == OUT
    state = queue.state()
    folder = state["folders"][0]
    assert folder["done"] == 3 and folder["errors"] == 0 and folder["skipped"] == 0
    after = {k: v for k, v in sha_tree(root).items() if not k.startswith(OUT) and "ешифратор" not in k}
    assert after == before
    out = root / OUT
    # структура вложенных папок повторяется; прежние файлы результата не тронуты
    assert (out / "Старое" / "готовая.m4a").read_bytes() == b"skip-me"
    protocols = sorted(p.relative_to(out) for p in out.rglob("*.audio.json"))
    assert len(protocols) == 3
    assert any(len(p.parts) == 3 for p in protocols), protocols   # Встречи/Июнь/…
    names = [j["name"] for j in state["jobs"]]
    assert sorted(names) == sorted(["первая.m4a", "вторая.mp3", "третья.wav"])
    assert any(j["rel_dir"] == "Встречи/Июнь" for j in state["jobs"])
    dumped = json.dumps(state, ensure_ascii=False)
    assert str(env.tmp) not in dumped


def test_shared_decoder_in_chosen_folder_binds_all_documents(env):
    root = make_tree(env.tmp)
    queue, _ = run_folder(env, root)
    decoders = sorted(root.glob("*ешифратор*.json"))
    assert [d.name for d in decoders] == ["Дешифратор.json"]
    assert not list((root / OUT).rglob("*_Дешифратор.json"))
    meta = json.loads(decoders[0].read_text(encoding="utf-8"))[META_KEY]
    documents = {d["path"] for d in meta["documents"]}
    on_disk = {str(p.relative_to(root)) for p in (root / OUT).rglob("*") if p.suffix in (".docx", ".md")}
    assert documents == on_disk and len(documents) == 6
    # одно и то же ФИО во всех записях получает одну метку
    mds = sorted((root / OUT).rglob("*.md"))
    assert all("[ФИО_1]" in p.read_text(encoding="utf-8") for p in mds)
    for md in mds:
        assert find_decoder_near_document(md) == decoders[0].resolve()
    restored = restore_document(mds[0], output_path=env.tmp / "restored.md")
    assert PERSON in Path(restored).read_text(encoding="utf-8")
    for p in (root / OUT).rglob("*.audio.json"):
        data = audio_protocol.read_audio_json(p)
        assert data["decoder"] is None and data["shared_decoder"]["name"] == "Дешифратор.json"


def test_continue_skips_ready_recordings_and_keeps_numbering(env):
    root = make_tree(env.tmp)
    run_folder(env, root)
    count_before = len(list((root / OUT).rglob("*.audio.json")))
    queue, _ = run_folder(env, root, continue_existing=True)
    folder = queue.state()["folders"][0]
    assert folder["skipped"] == 3 and folder["done"] == 0
    assert len(list((root / OUT).rglob("*.audio.json"))) == count_before
    # новая запись с другим человеком: метки продолжают нумерацию, дешифратор общий
    other = {"version": 1, "duration_ms": 60000, "speakers": [], "turns": [
        make_turn(0, "Здравствуйте, меня зовут Петров Пётр Петрович.", 1000)]}
    env.scenario(turns=other)
    (root / "четвёртая.m4a").write_bytes(b"four")
    queue, _ = run_folder(env, root, continue_existing=True)
    folder = queue.state()["folders"][0]
    assert folder["skipped"] == 3 and folder["done"] == 1
    assert [p.name for p in root.glob("*ешифратор*.json")] == ["Дешифратор.json"]
    decoder = json.loads((root / "Дешифратор.json").read_text(encoding="utf-8"))
    assert len(decoder[META_KEY]["documents"]) == 8
    new_md = next(p for p in (root / OUT).glob("четвёртая*.md"))
    assert "[ФИО_2]" in new_md.read_text(encoding="utf-8")


def test_continue_without_previous_decoder_after_audio_free_run(env):
    root = make_tree(env.tmp)
    queue = AudioJobQueue(env.backend, throttle=0.0)
    result = queue.enqueue_folder(root, continue_existing=True)
    assert result["ok"]   # прежних результатов нет — начинаем с нуля, ничего не ломается
    assert wait_for(lambda: queue.state()["folders"][0]["finished"])


def test_continue_with_broken_decoder_is_refused(env):
    root = make_tree(env.tmp)
    (root / "Дешифратор.json").write_text("{не json", encoding="utf-8")
    queue = AudioJobQueue(env.backend, throttle=0.0)
    result = queue.enqueue_folder(root, continue_existing=True)
    assert result["ok"] is False and "продолжить" in result["message"].lower()
    assert queue.state()["jobs"] == []


def test_empty_and_missing_folder(env, tmp_path):
    queue = AudioJobQueue(env.backend)
    empty = tmp_path / "пусто"
    empty.mkdir()
    assert queue.enqueue_folder(empty)["ok"] is False
    assert queue.enqueue_folder(tmp_path / "нет такой")["ok"] is False


class BlockingRunner:
    def __init__(self, failing=()):
        self.failing = set(failing)
        self.started = []
        self.gate = threading.Event()

    def __call__(self, job, cancel, report):
        name = Path(job.input_path).name
        self.started.append(name)
        report("preparing", 0, "Подготовка звука")
        if name in self.failing:
            raise PipelineError("E_DECODE")
        while not self.gate.wait(0.01):
            if cancel.is_set():
                raise PipelineError("E_CANCELLED")
        return JobResult(mode=job.mode, output_dir=Path(job.input_path).parent, files=[], skipped=False)


def test_one_failed_file_does_not_stop_the_rest(tmp_path):
    root = make_tree(tmp_path)
    runner = BlockingRunner(failing={"вторая.mp3"})
    runner.gate.set()
    queue = AudioJobQueue(type("B", (), {"open_output_folder": False})(), runner=runner, throttle=0.0)
    assert queue.enqueue_folder(root)["ok"]
    assert wait_for(lambda: queue.state()["folders"][0]["finished"])
    folder = queue.state()["folders"][0]
    assert (folder["done"], folder["errors"]) == (2, 1)
    assert sorted(runner.started) == ["вторая.mp3", "первая.m4a", "третья.wav"]


def test_cancel_one_and_cancel_whole_folder(tmp_path):
    root = make_tree(tmp_path)
    runner = BlockingRunner()
    queue = AudioJobQueue(type("B", (), {"open_output_folder": False})(), runner=runner, throttle=0.0)
    started = queue.enqueue_folder(root)
    assert wait_for(lambda: runner.started)
    jobs = queue.state()["jobs"]
    queued = next(j for j in jobs if j["status"] == "queued")
    assert queue.cancel(queued["id"])                      # одна запись из очереди
    assert queue.cancel_folder(started["folder_id"])       # вся папка: идущая и оставшиеся
    assert wait_for(lambda: queue.state()["folders"][0]["finished"])
    folder = queue.state()["folders"][0]
    assert folder["cancelled"] == 3 and folder["done"] == 0
    assert queue.cancel_folder("нет") is False


def test_roster_names_for_several_recordings_and_decoder_stays_valid(env):
    root = make_tree(env.tmp)
    queue, _ = run_folder(env, root)
    roster = queue.roster()
    assert len(roster["groups"]) == 1
    group = roster["groups"][0]
    assert group["title"] == "Папка записей" and len(group["records"]) == 3
    record = group["records"][0]
    assert record["can_listen"] is True
    first = record["speakers"][0]
    assert first["default"] == "Говорящий 1" and first["named"] is False
    assert first["turns"] == 2 and first["snippets"]
    assert all("Иванов" not in s for r in group["records"] for sp in r["speakers"] for s in sp["snippets"])
    for number, rec in enumerate(group["records"]):
        entry = queue.resolve_result(rec["result_id"])
        audio_protocol.apply_speaker_names(entry.audio_json, {"0": f"Докладчик {number + 1}", "1": "Клиент"})
    after = queue.roster()["groups"][0]["records"]
    assert all(r["speakers"][0]["named"] for r in after)
    assert sorted(r["speakers"][0]["name"] for r in after) == ["Докладчик 1", "Докладчик 2", "Докладчик 3"]
    # привязка общего дешифратора обновилась: восстановление по-прежнему работает
    decoder = root / "Дешифратор.json"
    meta = json.loads(decoder.read_text(encoding="utf-8"))[META_KEY]
    for record in meta["documents"]:
        actual = hashlib.sha256((root / record["path"]).read_bytes()).hexdigest()
        assert record["sha256"] == actual
    md = next((root / OUT).rglob("*.md"))
    assert "Докладчик" in md.read_text(encoding="utf-8")
    restored = restore_document(md, output_path=env.tmp / "r.md")
    assert PERSON in Path(restored).read_text(encoding="utf-8")


def test_voice_sample_cut_from_local_source(env, monkeypatch):
    root = make_tree(env.tmp)
    queue, _ = run_folder(env, root)

    def fake_prepare(source, work, on_event=None, cancel=None, force_decoder=None):
        with wave.open(str(Path(work) / "audio16k.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(struct.pack("<h", 100) * 16000 * 70)
        return {}

    monkeypatch.setattr(audio_sidecar, "prepare", fake_prepare)
    rid = queue.roster()["groups"][0]["records"][0]["result_id"]
    sample = queue.voice_sample(rid, 0)
    assert sample.startswith("data:audio/wav;base64,")
    assert queue.voice_sample("нет", 0) is None
    queue.shutdown()


def test_names_in_audio_mode_not_in_roster(env):
    root = make_tree(env.tmp)
    queue = AudioJobQueue(env.backend, options={"mode": "audio"}, throttle=0.0, runner=lambda job, cancel, report: JobResult(
        mode="audio", output_dir=root, files=[]))
    assert queue.enqueue_folder(root)["ok"]
    assert wait_for(lambda: queue.state()["folders"][0]["finished"])
    assert queue.roster() == {"groups": []}
