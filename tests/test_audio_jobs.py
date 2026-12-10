# -*- coding: utf-8 -*-
"""Очередь заданий «Аудио и видео» (раздел 6.6): FIFO, одна задача за раз, лимит, отмена,
ожидание токена операции, троттлинг push, состояние без путей, shutdown, чистка work."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import audio_jobs
import audio_pipeline
import ui_bridge
from audio_jobs import AudioJobQueue
from audio_pipeline import JobResult, PipelineError
from backend_api import UnifiedOperationManager

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="flock/права POSIX")


def wait_for(predicate, timeout=5.0, step=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def make_source(directory: Path, name: str) -> str:
    path = directory / name
    path.write_bytes(b"x")
    return str(path)


class FakeBackend:
    def __init__(self, window=None):
        self.manager = UnifiedOperationManager(self)
        self._window = window
        self.open_output_folder = True

    def _ensure_op_manager(self):
        return self.manager


class Runner:
    """Подставной runner: фиксирует порядок и параллелизм, ждёт разрешения на завершение."""

    def __init__(self):
        self.started = []
        self.order = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.release = {}
        self.behaviour = {}
        self.output_dir = None

    def gate_for(self, name):
        return self.release.setdefault(name, threading.Event())

    def __call__(self, job, cancel, report):
        name = Path(job.input_path).name
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.order.append(name)
            self.started.append(name)
        try:
            report("preparing", 0, "Подготовка звука")
            action = self.behaviour.get(name)
            if action is not None:
                return action(job, cancel, report)
            gate = self.gate_for(name)
            while not gate.wait(0.01):
                if cancel.is_set():
                    raise PipelineError("E_CANCELLED")
            report("recognizing", 40, "Распознавание речи")
            out = self.output_dir or Path(job.input_path).parent
            return JobResult(mode=job.mode, output_dir=Path(out), files=[Path(out) / (name + ".md")],
                             group=name, audio_json=Path(out) / (name + ".audio.json"))
        finally:
            with self.lock:
                self.active -= 1


@pytest.fixture()
def pushes():
    return []


@pytest.fixture()
def env(tmp_path, pushes):
    runner = Runner()
    runner.output_dir = tmp_path
    opened = []
    backend = FakeBackend()
    queue = AudioJobQueue(
        backend, push=lambda state: pushes.append(json.loads(json.dumps(state))), runner=runner,
        open_folder=lambda folder: opened.append(str(folder)), throttle=0.05, gate_poll=0.02)
    yield SimpleNamespace(queue=queue, runner=runner, opened=opened, backend=backend, tmp=tmp_path)
    for gate in list(runner.release.values()):
        gate.set()
    queue.shutdown()


def job_by_id(queue, job_id):
    return next(j for j in queue.state()["jobs"] if j["id"] == job_id)


def status_of(queue, job_id):
    return job_by_id(queue, job_id)["status"]


# --------------------------------------------------------------------- очередь

def test_fifo_and_single_active_job(env):
    paths = [make_source(env.tmp, f"запись {n}.wav") for n in range(4)]
    ids = env.queue.enqueue(paths, {})
    assert len(ids) == 4 and len(set(ids)) == 4
    for n in range(4):
        name = f"запись {n}.wav"
        assert wait_for(lambda: env.runner.started[-1:] == [name])
        assert env.queue.state()["running"] == ids[n]
        assert [j["status"] for j in env.queue.state()["jobs"][n + 1:]] == ["queued"] * (3 - n)
        env.runner.gate_for(name).set()
        assert wait_for(lambda: status_of(env.queue, ids[n]) == "done")
    assert env.runner.order == [f"запись {n}.wav" for n in range(4)]
    assert env.runner.max_active == 1
    assert wait_for(lambda: env.queue.state()["running"] is None)


def test_limit_of_fifty_jobs(env):
    paths = [make_source(env.tmp, f"f{n}.wav") for n in range(55)]
    ids = env.queue.enqueue(paths, {})
    assert len(ids) == 50
    assert len(env.queue.state()["jobs"]) == 50
    assert env.queue.enqueue([make_source(env.tmp, "лишний.wav")], {}) == []
    # освободился слот — снова принимает
    assert env.queue.cancel(ids[-1]) is True
    assert len(env.queue.enqueue([make_source(env.tmp, "новый.wav")], {})) == 1


def test_unsupported_and_missing_paths_are_skipped(env):
    folder = env.tmp / "папка.wav"
    folder.mkdir()
    ids = env.queue.enqueue([make_source(env.tmp, "документ.docx"), str(folder),
                             str(env.tmp / "нет.wav"), make_source(env.tmp, "ЗВУК.MP3")], {})
    assert len(ids) == 1
    assert job_by_id(env.queue, ids[0])["name"] == "ЗВУК.MP3"


def test_extensions_cover_the_documented_set():
    assert set(audio_jobs.AUDIO_EXTENSIONS) == set(
        "wav mp3 m4a aac flac ogg oga opus wma amr 3gp mp4 m4v mov mkv webm avi ts mts m2ts".split())


def test_options_are_snapshotted_at_enqueue(env):
    env.queue.set_options({"mode": "audio", "formats": {"docx": False, "md": True, "txt": True},
                           "decoder": False, "report": {"md": False, "txt": True}})
    seen = []
    env.runner.behaviour["a.wav"] = lambda job, cancel, report: (seen.append(job), JobResult(
        mode=job.mode, output_dir=env.tmp))[1]
    ids = env.queue.enqueue([make_source(env.tmp, "a.wav")], None)
    env.queue.set_options({"mode": "text"})
    assert wait_for(lambda: status_of(env.queue, ids[0]) == "done")
    job = seen[0]
    assert job.mode == "audio" and job.decoder is False
    assert job.formats == {"docx": False, "md": True, "txt": True}
    assert job.report == {"md": False, "txt": True}
    assert job_by_id(env.queue, ids[0])["mode"] == "audio"


def test_enqueue_with_explicit_options_overrides_defaults(env):
    seen = []
    env.runner.behaviour["a.wav"] = lambda job, cancel, report: (seen.append(job), JobResult(
        mode=job.mode, output_dir=env.tmp))[1]
    env.queue.enqueue([make_source(env.tmp, "a.wav")], {"mode": "audio"})
    assert wait_for(lambda: seen)
    assert seen[0].mode == "audio"


def test_set_options_requires_a_format(env):
    with pytest.raises(PipelineError) as err:
        env.queue.set_options({"mode": "text", "formats": {"docx": False, "md": False, "txt": False}})
    assert err.value.code == "E_OPTIONS"
    with pytest.raises(PipelineError):
        env.queue.set_options({"mode": "weird"})


def test_video_warning_only_in_audio_mode(env):
    env.queue.set_options({"mode": "audio"})
    audio_id = env.queue.enqueue([make_source(env.tmp, "видео.mp4")], None)[0]
    env.queue.set_options({"mode": "text"})
    text_id = env.queue.enqueue([make_source(env.tmp, "видео2.mp4")], None)[0]
    assert "Из видео будет сохранена только звуковая дорожка (WAV)." in job_by_id(env.queue, audio_id)["warnings"]
    assert job_by_id(env.queue, text_id)["warnings"] == []


def test_pipeline_warnings_are_added_to_done_job(env):
    def action(job, cancel, report):
        return JobResult(mode="text", output_dir=env.tmp, files=[], warnings=["Предупреждение пайплайна."])
    env.runner.behaviour["w.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "w.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")
    assert "Предупреждение пайплайна." in job_by_id(env.queue, job_id)["warnings"]


# ------------------------------------------------------------------- отмена

def test_cancel_queued_job_is_immediate(env):
    first, second = env.queue.enqueue([make_source(env.tmp, "a.wav"), make_source(env.tmp, "b.wav")], {})
    assert wait_for(lambda: env.runner.started == ["a.wav"])
    assert env.queue.cancel(second) is True
    assert status_of(env.queue, second) == "cancelled"
    assert job_by_id(env.queue, second)["stage_label"] == "Отменено"
    env.runner.gate_for("a.wav").set()
    assert wait_for(lambda: status_of(env.queue, first) == "done")
    assert env.runner.started == ["a.wav"]


def test_cancel_running_job_and_current_default(env):
    first, second = env.queue.enqueue([make_source(env.tmp, "a.wav"), make_source(env.tmp, "b.wav")], {})
    assert wait_for(lambda: status_of(env.queue, first) == "preparing")
    assert env.queue.cancel(None) is True
    assert wait_for(lambda: status_of(env.queue, first) == "cancelled")
    # очередь идёт дальше
    assert wait_for(lambda: env.runner.started == ["a.wav", "b.wav"])
    assert env.queue.cancel("нет-такого") is False
    assert env.queue.cancel(first) is False  # уже завершена
    env.runner.gate_for("b.wav").set()
    assert wait_for(lambda: status_of(env.queue, second) == "done")


def test_cancel_with_nothing_running_returns_false(env):
    assert env.queue.cancel(None) is False


def test_cancelled_job_has_cancelled_status_not_error(env):
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "preparing")
    env.queue.cancel(job_id)
    assert wait_for(lambda: status_of(env.queue, job_id) == "cancelled")
    assert job_by_id(env.queue, job_id)["error"] is None


# ----------------------------------------------------------- ошибки и результат

def test_pipeline_error_becomes_error_card(env):
    def action(job, cancel, report):
        raise PipelineError("E_NO_SPEECH")
    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "error")
    job = job_by_id(env.queue, job_id)
    assert job["error"] == {"code": "E_NO_SPEECH", "message": "Речь в записи не найдена."}
    assert job["stage_label"] == "Речь в записи не найдена."
    assert job["result_id"] is None


def test_unexpected_exception_is_internal_error_without_details(env):
    def action(job, cancel, report):
        raise RuntimeError("секрет " + str(env.tmp))
    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "error")
    dumped = json.dumps(env.queue.state(), ensure_ascii=False)
    assert job_by_id(env.queue, job_id)["error"]["code"] == "E_INTERNAL"
    assert "секрет" not in dumped and str(env.tmp) not in dumped
    # очередь жива
    env.runner.behaviour.pop("a.wav")
    next_id = env.queue.enqueue([make_source(env.tmp, "b.wav")], {})[0]
    env.runner.gate_for("b.wav").set()
    assert wait_for(lambda: status_of(env.queue, next_id) == "done")


def test_done_job_registers_result_and_lists_file_names(env):
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    env.runner.gate_for("a.wav").set()
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")
    job = job_by_id(env.queue, job_id)
    assert job["files"] == ["a.wav.md"]
    assert job["percent"] == 100 and job["stage_label"] == "Готово"
    entry = env.queue.resolve_result(job["result_id"])
    assert entry.audio_json == env.tmp / "a.wav.audio.json"
    assert entry.folder == env.tmp
    assert env.queue.resolve_result("не-существует") is None
    assert env.queue.resolve_result(str(env.tmp / "a.wav.audio.json")) is None


def test_audio_mode_result_has_folder_but_no_protocol(env):
    def action(job, cancel, report):
        return JobResult(mode="audio", output_dir=env.tmp, files=[env.tmp / "x – запикано.wav"])
    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {"mode": "audio"})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")
    entry = env.queue.resolve_result(job_by_id(env.queue, job_id)["result_id"])
    assert entry.audio_json is None and entry.folder == env.tmp


def test_register_protocol_path_is_stable_and_opaque(env):
    path = env.tmp / "p.audio.json"
    first = env.queue.register_protocol(path)
    assert env.queue.register_protocol(path) == first
    assert str(env.tmp) not in first and "p.audio" not in first
    assert env.queue.resolve_result(first).audio_json == path


def test_history_keeps_at_most_fifty_finished_jobs(env):
    env.runner.behaviour = {f"h{n}.wav": (lambda job, cancel, report: JobResult(
        mode="text", output_dir=env.tmp)) for n in range(60)}
    first = None
    for batch in range(6):
        ids = env.queue.enqueue([make_source(env.tmp, f"h{batch * 10 + n}.wav") for n in range(10)], {})
        first = first or ids[0]
        assert wait_for(lambda: env.queue.state()["running"] is None and
                        all(j["status"] == "done" for j in env.queue.state()["jobs"]))
    jobs = env.queue.state()["jobs"]
    assert len(jobs) == 50
    assert first not in [j["id"] for j in jobs]


def test_progress_updates_status_label_percent_and_indeterminate(env):
    release = threading.Event()
    checkpoint = threading.Event()

    def action(job, cancel, report):
        report("recognizing", 30, "Распознавание речи")
        report("recognizing", 5, "Распознавание речи", indeterminate=True)
        report("preparing", 1, "Подготовка звука")
        checkpoint.set()
        release.wait(5)
        return JobResult(mode="text", output_dir=env.tmp)

    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert checkpoint.wait(5)
    job = job_by_id(env.queue, job_id)
    assert job["status"] == "recognizing"
    assert job["stage_label"] == "Распознавание речи"
    assert job["percent"] == 30  # процент не уменьшается
    assert job["indeterminate"] is True
    release.set()
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")


# ------------------------------------------------------ ожидание токена операции

def run_gate_job(env, name="g.wav"):
    entered = threading.Event()
    leave = threading.Event()

    def action(job, cancel, report):
        with job.analysis_gate(cancel, report):
            entered.set()
            report("analyzing", 82, "Поиск персональных данных")
            leave.wait(5)
        return JobResult(mode="text", output_dir=env.tmp)

    env.runner.behaviour[name] = action
    job_id = env.queue.enqueue([make_source(env.tmp, name)], {})[0]
    return job_id, entered, leave


def test_waiting_while_token_is_busy_then_proceeds(env):
    alerts = []
    env.backend._window = object()
    original = ui_bridge.ui_alert
    ui_bridge.ui_alert = lambda window, message: alerts.append(message)
    try:
        foreign = env.backend.manager.start_operation_token("anonymize", "Обезличивание")
        assert foreign
        job_id, entered, leave = run_gate_job(env)
        assert wait_for(lambda: status_of(env.queue, job_id) == "waiting")
        assert job_by_id(env.queue, job_id)["stage_label"] == "Ожидает завершения обезличивания документов"
        assert not entered.is_set()
        env.backend.manager.finish_operation_token(foreign)
        assert entered.wait(5)
        assert env.backend.manager.is_busy()  # токен у аудио
        assert env.backend.manager.start_operation_token("anonymize", notify=False) is None
        leave.set()
        assert wait_for(lambda: status_of(env.queue, job_id) == "done")
        assert not env.backend.manager.is_busy()  # освобождён
    finally:
        ui_bridge.ui_alert = original
    assert alerts == []  # аудио не показывает alert при ожидании


def test_cancel_during_waiting(env):
    foreign = env.backend.manager.start_operation_token("anonymize", "Обезличивание")
    job_id, entered, leave = run_gate_job(env)
    assert wait_for(lambda: status_of(env.queue, job_id) == "waiting")
    assert env.queue.cancel(job_id) is True
    assert wait_for(lambda: status_of(env.queue, job_id) == "cancelled")
    assert not entered.is_set()
    # чужой токен не тронут
    assert env.backend.manager.is_busy()
    env.backend.manager.finish_operation_token(foreign)
    assert not env.backend.manager.is_busy()


def test_gate_releases_token_when_job_fails_inside(env):
    def action(job, cancel, report):
        with job.analysis_gate(cancel, report):
            raise PipelineError("E_PULLENTI")
    env.runner.behaviour["g.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "g.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "error")
    assert not env.backend.manager.is_busy()
    assert env.backend.manager.start_operation_token("anonymize", notify=False)


def test_gate_free_token_does_not_report_waiting(env):
    seen = []
    done = threading.Event()

    def action(job, cancel, report):
        with job.analysis_gate(cancel, lambda *a, **k: (seen.append(a[0]), report(*a, **k))):
            pass
        done.set()
        return JobResult(mode="text", output_dir=env.tmp)

    env.runner.behaviour["g.wav"] = action
    env.queue.enqueue([make_source(env.tmp, "g.wav")], {})
    assert done.wait(5)
    assert "waiting" not in seen


# ------------------------------------------------------------------ push

def test_push_is_throttled_but_delivers_final_state(env, pushes):
    def action(job, cancel, report):
        for percent in range(0, 100):
            report("recognizing", percent, "Распознавание речи")
        return JobResult(mode="text", output_dir=env.tmp)

    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")
    assert wait_for(lambda: pushes and next(j for j in pushes[-1]["jobs"] if j["id"] == job_id)["status"] == "done")
    assert len(pushes) < 15  # сотни обновлений не превращаются в сотни push
    assert pushes[-1]["running"] is None


def test_push_interval_is_respected(tmp_path):
    stamps = []

    def runner(job, cancel, report):
        for n in range(60):
            report("recognizing", n, "Распознавание речи")
            time.sleep(0.005)
        return JobResult(mode="text", output_dir=tmp_path)

    queue = AudioJobQueue(FakeBackend(), push=lambda state: stamps.append(time.monotonic()), runner=runner)
    try:
        job_id = queue.enqueue([make_source(tmp_path, "a.wav")], {})[0]
        assert wait_for(lambda: status_of(queue, job_id) == "done")
        time.sleep(0.4)
    finally:
        queue.shutdown()
    # за ~0,3 с работы при интервале 250 мс push-ов единицы, а не десятки
    assert 1 <= len(stamps) <= 8


def test_push_failures_do_not_break_queue(tmp_path):
    def bad_push(state):
        raise RuntimeError("окно закрыто")
    queue = AudioJobQueue(FakeBackend(), push=bad_push,
                          runner=lambda job, cancel, report: JobResult(mode="text", output_dir=tmp_path),
                          throttle=0.01)
    try:
        job_id = queue.enqueue([make_source(tmp_path, "a.wav")], {})[0]
        assert wait_for(lambda: status_of(queue, job_id) == "done")
    finally:
        queue.shutdown()


# ------------------------------------------------------- состояние без путей

def test_state_has_no_paths_and_has_documented_shape(env):
    folder = env.tmp / "Секретная папка Иванов"
    folder.mkdir()
    source = make_source(folder, "Запись совещания.m4a")
    job_id = env.queue.enqueue([source], {})[0]
    env.runner.output_dir = folder
    env.runner.gate_for("Запись совещания.m4a").set()
    assert wait_for(lambda: status_of(env.queue, job_id) == "done")
    state = env.queue.state()
    dumped = json.dumps(state, ensure_ascii=False)
    assert "Секретная папка" not in dumped and str(env.tmp) not in dumped and "/" not in dumped
    assert set(state) == {"running", "jobs", "folders"}
    job = state["jobs"][0]
    assert set(job) == {"id", "name", "mode", "status", "stage_label", "percent", "indeterminate",
                        "warnings", "error", "result_id", "files", "folder_id", "rel_dir", "skipped"}
    assert job["name"] == "Запись совещания.m4a"


def test_queued_job_shape(env):
    env.runner.behaviour["busy.wav"] = lambda job, cancel, report: (env.runner.gate_for("busy.wav").wait(5),
                                                                    JobResult(mode="text", output_dir=env.tmp))[1]
    env.queue.enqueue([make_source(env.tmp, "busy.wav")], {})
    second = env.queue.enqueue([make_source(env.tmp, "wait.wav")], {})[0]
    job = job_by_id(env.queue, second)
    assert job["status"] == "queued" and job["stage_label"] == "В очереди"
    assert job["percent"] == 0 and job["error"] is None and job["files"] == [] and job["result_id"] is None
    env.runner.gate_for("busy.wav").set()


# ---------------------------------------------------------- папка результата

def test_output_folder_opened_once_after_queue_drains(env):
    ids = env.queue.enqueue([make_source(env.tmp, "a.wav"), make_source(env.tmp, "b.wav")], {})
    sub = env.tmp / "b-out"
    sub.mkdir()
    env.runner.gate_for("a.wav").set()
    assert wait_for(lambda: status_of(env.queue, ids[0]) == "done")
    assert env.opened == []
    env.runner.output_dir = sub
    env.runner.gate_for("b.wav").set()
    assert wait_for(lambda: status_of(env.queue, ids[1]) == "done")
    assert wait_for(lambda: env.opened)
    time.sleep(0.1)
    assert env.opened == [str(sub)]


def test_output_folder_not_opened_without_success(env):
    def action(job, cancel, report):
        raise PipelineError("E_DECODE")
    env.runner.behaviour["a.wav"] = action
    job_id = env.queue.enqueue([make_source(env.tmp, "a.wav")], {})[0]
    assert wait_for(lambda: status_of(env.queue, job_id) == "error")
    time.sleep(0.1)
    assert env.opened == []


def test_open_folder_setting_is_honoured(tmp_path):
    opened = []
    backend = FakeBackend()
    backend.open_output_folder = False
    queue = AudioJobQueue(backend, runner=lambda job, cancel, report: JobResult(mode="text", output_dir=tmp_path),
                          open_folder=lambda folder: opened.append(folder), throttle=0.01)
    try:
        job_id = queue.enqueue([make_source(tmp_path, "a.wav")], {})[0]
        assert wait_for(lambda: status_of(queue, job_id) == "done")
        time.sleep(0.1)
    finally:
        queue.shutdown()
    assert opened == []


# ----------------------------------------------------------------- shutdown

def test_shutdown_cancels_running_clears_queue_and_stops_thread(env):
    first, second = env.queue.enqueue([make_source(env.tmp, "a.wav"), make_source(env.tmp, "b.wav")], {})
    assert wait_for(lambda: status_of(env.queue, first) == "preparing")
    started = time.monotonic()
    env.queue.shutdown()
    assert time.monotonic() - started < 5.5
    assert env.queue.state()["running"] is None
    assert status_of(env.queue, first) == "cancelled"
    assert status_of(env.queue, second) == "cancelled"
    assert env.runner.started == ["a.wav"]
    assert env.queue.enqueue([make_source(env.tmp, "c.wav")], {}) == []
    assert not any(t.name == "audio-job-queue" and t.is_alive() for t in threading.enumerate())
    env.queue.shutdown()  # повторный вызов безопасен


def test_shutdown_without_jobs(env):
    env.queue.shutdown()


# ------------------------------------------------------------ чистка work (D12)

@posix_only
def test_startup_cleanup_removes_orphans_but_not_locked_work(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    orphan = tmp_path / (audio_pipeline.WORK_PREFIX + "orphan")
    orphan.mkdir()
    (orphan / audio_pipeline.LOCK_NAME).write_bytes(b"0")
    (orphan / "run.log").write_text("речь", encoding="utf-8")
    busy = tmp_path / (audio_pipeline.WORK_PREFIX + "busy")
    busy.mkdir()
    handle = open(busy / audio_pipeline.LOCK_NAME, "wb")
    audio_pipeline._lock_file(handle)
    stranger = tmp_path / "other-folder"
    stranger.mkdir()
    queue = AudioJobQueue(FakeBackend(), runner=lambda *a: None)
    try:
        assert queue.startup_cleanup() == 1
    finally:
        queue.shutdown()
        handle.close()
    assert not orphan.exists()
    assert busy.exists() and stranger.exists()


def test_startup_cleanup_never_raises(monkeypatch):
    monkeypatch.setattr(audio_pipeline, "cleanup_orphan_work_dirs",
                        lambda: (_ for _ in ()).throw(OSError("нет доступа")))
    queue = AudioJobQueue(FakeBackend(), runner=lambda *a: None)
    try:
        assert queue.startup_cleanup() == 0
    finally:
        queue.shutdown()
