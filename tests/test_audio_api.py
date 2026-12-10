# -*- coding: utf-8 -*-
"""API вкладки «Аудио» в `ApiWrapper` (6.8, 6.10), `capabilities['audio_protocol']` (6.9),
нативные диалог и drop, `--self-test`, shutdown."""

from __future__ import annotations

import hashlib
import inspect
import json
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app_paths
import audio_jobs
import audio_pipeline
import audio_protocol
import audio_sidecar
import capabilities
import main
from audio_jobs import AudioJobQueue
from audio_pipeline import JobResult, PipelineError
from main import ApiWrapper

FAKE = Path(__file__).parent / "fixtures" / "audio" / "fake_sidecar.py"

API_METHODS = ("audio_get_capabilities", "audio_get_state", "audio_set_options", "audio_cancel",
               "audio_open_protocol", "audio_get_speakers", "audio_apply_names", "audio_reveal",
               "audio_get_options", "audio_choose_folder", "audio_cancel_folder", "audio_reveal_folder",
               "audio_get_roster", "audio_get_voice_sample", "audio_open_results_folder")


def wait_for(predicate, timeout=5.0, step=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


class FakeWindow:
    def __init__(self, dialog_result=None):
        self.dialog_result = dialog_result
        self.js = []
        self.dialog_calls = []
        self.events = SimpleNamespace()

    def evaluate_js(self, script):
        self.js.append(script)

    def create_file_dialog(self, *args, **kwargs):
        self.dialog_calls.append((args, kwargs))
        return self.dialog_result


class Runner:
    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.jobs = []
        self.release = threading.Event()

    def __call__(self, job, cancel, report):
        self.jobs.append(job)
        report("recognizing", 30, "Распознавание речи")
        while not self.release.wait(0.01):
            if cancel.is_set():
                raise PipelineError("E_CANCELLED")
        return JobResult(mode=job.mode, output_dir=self.out_dir, files=[self.out_dir / "x – протокол.md"],
                         audio_json=self.out_dir / "x – протокол.audio.json" if job.mode == "text" else None)


@pytest.fixture(autouse=True)
def no_real_tk_dialog(monkeypatch):
    """Запасной диалог Tkinter в тестах никогда не открывается; вызовы записываются."""
    calls = []
    monkeypatch.setattr(main, "_choose_folder_native_fallback", lambda *a, **kw: calls.append(1))
    return calls


@pytest.fixture()
def env(tmp_path):
    api = MagicMock()
    api.open_output_folder = False
    api.open_output_folder_in_explorer.return_value = {"success": True, "path": str(tmp_path)}
    wrapper = ApiWrapper(api=api)
    window = FakeWindow()
    wrapper._window = window
    runner = Runner(tmp_path)
    wrapper._audio_queue = AudioJobQueue(
        api, push=lambda state: main.ui_bridge.safe_call_js(window, "audioOnState", state),
        runner=runner, throttle=0.02, gate_poll=0.02)
    yield SimpleNamespace(wrapper=wrapper, api=api, window=window, runner=runner, tmp=tmp_path,
                          queue=wrapper._audio_queue)
    runner.release.set()
    wrapper._audio_queue.shutdown()


def sample(tmp_path: Path, *, decoder=False, name="x – протокол") -> Path:
    data = {
        "schema": audio_protocol.SCHEMA, "app_version": "3.2.0", "source_label": "запись",
        "transcribed_on": "2026-12-08", "duration_ms": 9000, "language": "ru", "mode": "text",
        "group": name,
        "speakers": [{"index": 0, "name": "Говорящий 1", "spoke_ms": 4000, "turns": 2},
                     {"index": 1, "name": "Говорящий 2", "spoke_ms": 3000, "turns": 1},
                     {"index": None, "name": "Не определён", "spoke_ms": 0, "turns": 0}],
        "turns": [{"speaker": 0, "from_ms": 0, "to_ms": 4000, "text": "Здравствуйте."},
                  {"speaker": 1, "from_ms": 4000, "to_ms": 7000, "text": "Добрый день."},
                  {"speaker": 0, "from_ms": 7000, "to_ms": 9000, "text": "Продолжим."}],
        "documents": [name + ".md"], "decoder": None, "isolation": "none", "entities_replaced": 0,
    }
    path = tmp_path / (name + ".audio.json")
    audio_protocol.write_audio_json(path, data)
    return path


def open_protocol(env, path):
    env.window.dialog_result = [str(path)]
    result = env.wrapper.audio_open_protocol()
    assert result["ok"] is True, result
    return result["result_id"]


# --------------------------------------------------------------- форма API

def test_audio_methods_exist_and_take_no_paths():
    for name in API_METHODS:
        method = getattr(ApiWrapper, name)
        assert callable(method), name
        params = [p for p in inspect.signature(method).parameters if p != "self"]
        assert not any(word in p.lower() for p in params for word in ("path", "file", "dir")), (name, params)
        assert all(p in ("folder_id", "continue_existing") or "folder" not in p for p in params), (name, params)
    assert [p for p in inspect.signature(ApiWrapper.audio_get_speakers).parameters if p != "self"] == ["result_id"]
    assert [p for p in inspect.signature(ApiWrapper.audio_apply_names).parameters if p != "self"] == [
        "result_id", "names"]
    assert [p for p in inspect.signature(ApiWrapper.audio_cancel).parameters if p != "self"] == ["job_id"]
    assert [p for p in inspect.signature(ApiWrapper.audio_open_protocol).parameters if p != "self"] == []


def test_state_and_cancel_shapes(env):
    assert env.wrapper.audio_get_state() == {"running": None, "jobs": [], "folders": []}
    assert env.wrapper.audio_cancel(None) == {"ok": False}
    assert env.wrapper.audio_cancel("нет-такого") == {"ok": False}


def test_set_options_shapes(env):
    good = {"mode": "audio", "formats": {"docx": True, "md": False, "txt": False}, "decoder": False,
            "report": {"md": True, "txt": True}}
    assert env.wrapper.audio_set_options(good) == {"ok": True}
    assert env.queue.get_options()["mode"] == "audio"
    bad = env.wrapper.audio_set_options({"mode": "text", "formats": {"docx": False, "md": False, "txt": False}})
    assert bad == {"ok": False, "code": "E_OPTIONS", "message": "Выберите хотя бы один формат."}
    assert env.queue.get_options()["mode"] == "audio"  # неверные опции не применяются
    assert env.wrapper.audio_set_options("текст")["code"] == "E_OPTIONS"
    assert env.wrapper.audio_set_options({"mode": "x"})["ok"] is False


def test_set_options_ignores_unknown_keys_like_paths(env):
    result = env.wrapper.audio_set_options({"mode": "text", "output_dir": "/tmp/evil", "path": "/etc"})
    assert result == {"ok": True}
    assert "output_dir" not in env.queue.get_options() and "path" not in env.queue.get_options()


def test_exceptions_never_escape(env, monkeypatch):
    monkeypatch.setattr(env.queue, "state", lambda: (_ for _ in ()).throw(RuntimeError("секрет " + str(env.tmp))))
    result = env.wrapper.audio_get_state()
    assert result["ok"] is False and result["code"] == "E_INTERNAL"
    assert "секрет" not in json.dumps(result, ensure_ascii=False) and str(env.tmp) not in json.dumps(result)
    monkeypatch.setattr(env.queue, "cancel", lambda job_id: (_ for _ in ()).throw(RuntimeError("x")))
    assert env.wrapper.audio_cancel("j1")["ok"] is False


# ------------------------------------------------------------ возможности

@pytest.fixture()
def sidecar(tmp_path, monkeypatch):
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    shutil.copy(FAKE, fake_dir / "fake_sidecar.py")
    mode_file = fake_dir / "mode.json"
    mode_file.write_text(json.dumps({"version": {"name": "docxdodyr-audio", "version": "1.4.2", "protocol": 1}}),
                         encoding="utf-8")
    command = [sys.executable, str(fake_dir / "fake_sidecar.py"), "--mode-file", str(mode_file)]
    monkeypatch.setattr(audio_sidecar, "_base_command", lambda: list(command))
    assets = tmp_path / "assets"
    assets.mkdir()
    payload = b"licence text"
    (assets / "licenses").mkdir()
    (assets / "licenses" / "NOTICE.txt").write_bytes(payload)
    entry = {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload), "exec": False}
    (assets / "manifest.json").write_text(
        json.dumps({"version": 1, "files": {"licenses/NOTICE.txt": entry}}), encoding="utf-8")
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(assets))
    monkeypatch.setattr(capabilities, "_AUDIO_VERSION_CACHE", {}, raising=False)
    return SimpleNamespace(mode_file=mode_file, assets=assets)


def test_audio_capability_available(sidecar):
    record = capabilities.get_audio_capability()
    assert set(record) == {"available", "sidecar_version", "protocol", "isolation", "reason"}
    assert record["available"] is True and record["reason"] is None
    assert record["sidecar_version"] == "1.4.2" and record["protocol"] == 1
    assert record["isolation"] in ("sandbox-exec", "appcontainer", "none")


def test_audio_capability_version_is_cached(sidecar, monkeypatch):
    calls = []
    real_run = capabilities.subprocess.run

    def counting(*args, **kwargs):
        calls.append(1)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(capabilities.subprocess, "run", counting)
    capabilities.get_audio_capability()
    capabilities.get_audio_capability()
    assert len(calls) == 1


@pytest.mark.parametrize("platform,expected", [("darwin", "sandbox-exec"), ("win32", "appcontainer"),
                                                ("linux", "none")])
def test_audio_capability_isolation_by_platform(sidecar, monkeypatch, platform, expected):
    monkeypatch.setattr(capabilities, "_platform", lambda: platform)
    assert capabilities.get_audio_capability()["isolation"] == expected


def test_audio_capability_unavailable_reasons(sidecar, monkeypatch):
    sidecar.mode_file.write_text(json.dumps({"version": {"name": "docxdodyr-audio", "version": "1", "protocol": 2}}),
                                 encoding="utf-8")
    record = capabilities.get_audio_capability()
    assert record["available"] is False and record["reason"] == "protocol_mismatch"

    monkeypatch.setattr(audio_sidecar, "_base_command",
                        lambda: (_ for _ in ()).throw(audio_sidecar.SidecarError("E_ASSETS", "no sidecar")))
    record = capabilities.get_audio_capability()
    assert record["available"] is False and record["reason"] == "sidecar_missing"
    assert record["sidecar_version"] == "" and record["protocol"] == 1


def test_audio_capability_without_assets_manifest(sidecar):
    (sidecar.assets / "manifest.json").unlink()
    record = capabilities.get_audio_capability()
    assert record["available"] is False and record["reason"] == "assets_missing"


def test_audio_capability_with_changed_asset_is_unavailable(sidecar):
    (sidecar.assets / "licenses" / "NOTICE.txt").write_bytes(b"licence text!")
    record = capabilities.get_audio_capability()
    assert record["available"] is False and record["reason"] == "assets_mismatch"
    assert str(sidecar.assets) not in json.dumps(record)


def test_audio_capability_uses_the_same_check_as_a_job(sidecar, monkeypatch):
    seen = []
    monkeypatch.setattr(app_paths, "verify_audio_manifest", lambda *a: seen.append(a))
    assert capabilities.get_audio_capability()["available"] is True
    assert seen


def test_self_test_reports_changed_assets(sidecar, monkeypatch):
    (sidecar.assets / "licenses" / "NOTICE.txt").write_bytes(b"changed")
    printed = []
    monkeypatch.setattr(main, "_safe_cli_print", lambda text: printed.append(text))
    monkeypatch.setattr(sys, "argv", ["DOCXdodyr", "--self-test"])
    assert main.handle_cli_arguments() is True
    payload = json.loads(printed[0])
    assert payload["audio_protocol"]["available"] is False
    assert payload["audio_protocol"]["reason"] == "assets_mismatch"


def test_matrix_contains_audio_protocol(sidecar):
    matrix = capabilities.get_system_capability_matrix()
    assert matrix["capabilities"]["audio_protocol"]["available"] is True


def test_api_capabilities_adds_extensions(env, sidecar):
    result = env.wrapper.audio_get_capabilities()
    assert result["available"] is True and result["protocol"] == 1
    assert result["extensions"] == list(audio_jobs.AUDIO_EXTENSIONS)
    assert "wav" in result["extensions"] and "m2ts" in result["extensions"]


def test_api_capabilities_when_sidecar_missing(env, monkeypatch):
    monkeypatch.setattr(capabilities, "_AUDIO_VERSION_CACHE", {}, raising=False)
    monkeypatch.setattr(audio_sidecar, "_base_command",
                        lambda: (_ for _ in ()).throw(audio_sidecar.SidecarError("E_ASSETS", "no sidecar")))
    result = env.wrapper.audio_get_capabilities()
    assert result["available"] is False and result["extensions"]


def test_self_test_includes_audio_protocol(sidecar, monkeypatch):
    printed = []
    monkeypatch.setattr(main, "_safe_cli_print", lambda text: printed.append(text))
    monkeypatch.setattr(sys, "argv", ["DOCXdodyr", "--self-test"])
    assert main.handle_cli_arguments() is True
    payload = json.loads(printed[0])
    assert payload["status"] == "ok"
    record = payload["capabilities"]["capabilities"]["audio_protocol"]
    assert record["available"] is True and record["protocol"] == 1
    assert payload["audio_protocol"] == record


def test_self_test_reports_unavailable_audio_without_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(capabilities, "_AUDIO_VERSION_CACHE", {}, raising=False)
    monkeypatch.setattr(audio_sidecar, "_base_command",
                        lambda: (_ for _ in ()).throw(audio_sidecar.SidecarError("E_ASSETS", "no sidecar")))
    printed = []
    monkeypatch.setattr(main, "_safe_cli_print", lambda text: printed.append(text))
    monkeypatch.setattr(sys, "argv", ["DOCXdodyr", "--self-test"])
    assert main.handle_cli_arguments() is True
    payload = json.loads(printed[0])
    assert payload["status"] == "ok"
    assert payload["audio_protocol"]["available"] is False


# ------------------------------------------------ диалог выбора, drop, очередь

def test_open_file_dialog_audio_media_filters_and_enqueues(env, tmp_path):
    media = tmp_path / "Совещание.m4a"
    media.write_bytes(b"x")
    env.window.dialog_result = [str(media)]
    env.wrapper.open_file_dialog("audio_media")
    args, kwargs = env.window.dialog_calls[0]
    file_types = kwargs["file_types"]
    assert any("*.m4a" in item and "*.wav" in item for item in file_types)
    assert all("*.docx" not in item for item in file_types[:1])
    assert wait_for(lambda: env.runner.jobs)
    jobs = env.wrapper.audio_get_state()["jobs"]
    assert [j["name"] for j in jobs] == ["Совещание.m4a"]


def test_files_dropped_audio_media_uses_current_options(env, tmp_path):
    media = tmp_path / "запись.mp4"
    media.write_bytes(b"x")
    document = tmp_path / "док.docx"
    document.write_bytes(b"x")
    folder = tmp_path / "папка.wav"
    folder.mkdir()
    env.wrapper.audio_set_options({"mode": "audio"})
    env.wrapper.files_dropped("audio_media", [str(media), str(document), str(folder)])
    assert wait_for(lambda: env.runner.jobs)
    jobs = env.wrapper.audio_get_state()["jobs"]
    assert [j["name"] for j in jobs] == ["запись.mp4"]
    assert jobs[0]["mode"] == "audio"
    assert "Из видео будет сохранена только звуковая дорожка (WAV)." in jobs[0]["warnings"]
    env.api.process_files.assert_not_called()


def test_files_dropped_audio_media_empty_does_nothing(env):
    env.wrapper.files_dropped("audio_media", [])
    assert env.wrapper.audio_get_state()["jobs"] == []


def test_native_drop_binding_for_audio_dropzone(tmp_path):
    class Event:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, other):
            self.handlers.append(other)
            return self

    class Element:
        def __init__(self):
            self.events = SimpleNamespace(drop=Event())

    elements = {"#dropzone-audio": Element(), "#audio-folder-dropzone": Element()}

    class Window(FakeWindow):
        def __init__(self):
            super().__init__()
            self.dom = SimpleNamespace(get_element=lambda selector: elements.get(selector))

    wrapper = ApiWrapper(api=MagicMock())
    window = Window()
    wrapper._window = window
    wrapper._bind_native_drop_handlers()
    assert len(elements["#dropzone-audio"].events.drop.handlers) == 1
    assert any("['dropzone-audio'] = true" in script for script in window.js)

    dropped = []
    wrapper.files_dropped = lambda kind, paths: dropped.append((kind, paths))
    media = tmp_path / "a.wav"
    media.write_bytes(b"x")
    wrapper._paths_from_native_drop = lambda event: [str(media)]
    elements["#dropzone-audio"].events.drop.handlers[0]({"type": "drop"})
    assert dropped == [("audio_media", [str(media)])]


def test_state_push_reaches_js_as_audio_on_state(env, tmp_path):
    media = tmp_path / "a.wav"
    media.write_bytes(b"x")
    env.wrapper.files_dropped("audio_media", [str(media)])
    assert wait_for(lambda: any("audioOnState" in script for script in env.window.js))
    script = next(s for s in env.window.js if "audioOnState" in s)
    assert "a.wav" in script and str(tmp_path) not in script


def test_default_queue_pushes_through_ui_bridge(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(main.ui_bridge, "safe_call_js", lambda window, name, *args: calls.append((window, name, args)))
    wrapper = ApiWrapper(api=MagicMock())
    wrapper._window = "окно"
    queue = wrapper._audio()
    try:
        assert isinstance(queue, AudioJobQueue)
        assert wrapper._audio() is queue
        queue._notify()
        assert wait_for(lambda: calls)
        assert calls[0][0] == "окно" and calls[0][1] == "audioOnState"
        assert calls[0][2][0] == {"running": None, "jobs": [], "folders": []}
    finally:
        queue.shutdown()


def test_init_ui_starts_startup_cleanup(env, monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(audio_pipeline, "cleanup_orphan_work_dirs", lambda: (called.set(), 0)[1])
    env.wrapper.init_ui()
    assert called.wait(5)


# -------------------------------------------------- протокол, имена, реестр

def test_open_protocol_returns_opaque_result_id(env, tmp_path):
    path = sample(tmp_path)
    result = env.wrapper.audio_open_protocol()
    assert result == {"ok": False, "code": "E_CANCELLED", "message": "Отменено."}  # диалог вернул None
    env.window.dialog_result = [str(path)]
    result = env.wrapper.audio_open_protocol()
    assert result["ok"] is True and set(result) == {"ok", "result_id"}
    assert str(tmp_path) not in result["result_id"] and "audio" not in result["result_id"]
    assert env.queue.resolve_result(result["result_id"]).audio_json == path
    dialog_args, dialog_kwargs = env.window.dialog_calls[-1]
    assert dialog_kwargs.get("allow_multiple") is False


def test_open_protocol_rejects_foreign_file(env, tmp_path):
    bad = tmp_path / "чужой.audio.json"
    bad.write_text("{}", encoding="utf-8")
    env.window.dialog_result = [str(bad)]
    result = env.wrapper.audio_open_protocol()
    assert result == {"ok": False, "code": "E_PROTOCOL_FILE",
                      "message": "Файл не является протоколом DOCXdodyr или повреждён."}
    env.window.dialog_result = str(tmp_path / "нет.audio.json")
    assert env.wrapper.audio_open_protocol()["code"] == "E_PROTOCOL_FILE"


def test_open_protocol_without_window(env):
    env.wrapper._window = None
    result = env.wrapper.audio_open_protocol()
    assert result["ok"] is False and result["code"]


def test_get_speakers_excludes_undefined(env, tmp_path):
    result_id = open_protocol(env, sample(tmp_path))
    result = env.wrapper.audio_get_speakers(result_id)
    assert result == {"ok": True, "speakers": [
        {"index": 0, "name": "Говорящий 1", "default": "Говорящий 1", "spoke_ms": 4000, "turns": 2},
        {"index": 1, "name": "Говорящий 2", "default": "Говорящий 2", "spoke_ms": 3000, "turns": 1}]}


@pytest.mark.parametrize("bogus", ["нет-такого", "", None, 5, "/etc/passwd", "../x.audio.json"])
def test_unknown_result_id_is_rejected(env, tmp_path, bogus):
    existing = sample(tmp_path)
    for call in (lambda: env.wrapper.audio_get_speakers(bogus),
                 lambda: env.wrapper.audio_apply_names(bogus, {"0": "Анна"}),
                 lambda: env.wrapper.audio_reveal(bogus)):
        result = call()
        assert result["ok"] is False
    assert str(existing) not in json.dumps(env.wrapper.audio_get_speakers(str(existing)), ensure_ascii=False)
    assert env.wrapper.audio_get_speakers(str(existing))["ok"] is False
    env.api.open_output_folder_in_explorer.assert_not_called()


def test_apply_names_renames_and_returns_file_names(env, tmp_path):
    path = sample(tmp_path)
    result_id = open_protocol(env, path)
    result = env.wrapper.audio_apply_names(result_id, {"0": "Анна", "1": ""})
    assert result == {"ok": True, "files": ["x – протокол.md"]}
    text = (tmp_path / "x – протокол.md").read_text(encoding="utf-8")
    assert "Анна" in text and "Говорящий 2" in text
    assert [s["name"] for s in env.wrapper.audio_get_speakers(result_id)["speakers"]] == ["Анна", "Говорящий 2"]


def test_apply_names_errors(env, tmp_path):
    result_id = open_protocol(env, sample(tmp_path))
    duplicate = env.wrapper.audio_apply_names(result_id, {"0": "Анна", "1": "анна"})
    assert duplicate == {"ok": False, "code": "E_NAMES",
                         "message": "Имена участников должны быть разными и не длиннее 80 символов."}
    assert env.wrapper.audio_apply_names(result_id, ["Анна"])["code"] == "E_NAMES"
    assert env.wrapper.audio_apply_names(result_id, {"7": "Анна"})["code"] == "E_NAMES"


def test_reveal_uses_registry_folder(env, tmp_path):
    result_id = open_protocol(env, sample(tmp_path))
    assert env.wrapper.audio_reveal(result_id) == {"ok": True}
    env.api.open_output_folder_in_explorer.assert_called_once_with(str(tmp_path))
    env.api.open_output_folder_in_explorer.return_value = {"success": False}
    assert env.wrapper.audio_reveal(result_id) == {"ok": False}


def test_done_job_result_is_registered_automatically(env, tmp_path):
    media = tmp_path / "запись.wav"
    media.write_bytes(b"x")
    protocol = sample(tmp_path)
    env.wrapper.files_dropped("audio_media", [str(media)])
    assert wait_for(lambda: env.runner.jobs)
    env.runner.release.set()
    assert wait_for(lambda: env.wrapper.audio_get_state()["jobs"][0]["status"] == "done")
    job = env.wrapper.audio_get_state()["jobs"][0]
    assert job["result_id"] and env.wrapper.audio_reveal(job["result_id"]) == {"ok": True}
    # готовый протокол из задачи читается через тот же реестр
    assert env.queue.resolve_result(job["result_id"]).audio_json == protocol
    assert env.wrapper.audio_get_speakers(job["result_id"])["ok"] is True


# ------------------------------------------------------------------ shutdown

def test_shutdown_stops_queue_first(env, tmp_path):
    order = []
    env.queue.shutdown = lambda: order.append("queue")
    env.api.shutdown.side_effect = lambda: order.append("api")
    env.wrapper.shutdown()
    assert order == ["queue", "api"]


def test_shutdown_cancels_running_job(env, tmp_path):
    media = tmp_path / "запись.wav"
    media.write_bytes(b"x")
    env.wrapper.files_dropped("audio_media", [str(media)])
    assert wait_for(lambda: env.runner.jobs)
    env.wrapper.shutdown()
    assert env.wrapper.audio_get_state()["jobs"][0]["status"] == "cancelled"
    assert env.wrapper.audio_get_state()["running"] is None


def test_shutdown_without_audio_use_does_not_create_queue():
    wrapper = ApiWrapper(api=MagicMock())
    wrapper.shutdown()
    assert wrapper._audio_queue is None


# --------------------------------------------------- папки, настройки, имена по записям

def test_options_are_saved_to_settings_and_restored(env):
    env.api.settings = {}
    env.api._save_settings = MagicMock()
    options = {"mode": "audio", "formats": {"docx": True, "md": False, "txt": True}, "decoder": False,
               "report": {"md": True, "txt": True}}
    assert env.wrapper.audio_set_options(options) == {"ok": True}
    assert env.api.settings["audio_options"]["formats"]["txt"] is True
    env.api._save_settings.assert_called_once()
    got = env.wrapper.audio_get_options()
    assert got["ok"] is True and got["options"]["formats"]["txt"] is True


def test_choose_folder_cancelled_and_not_a_folder(env, tmp_path, no_real_tk_dialog):
    env.window.dialog_result = None
    assert env.wrapper.audio_choose_folder()["code"] == "E_CANCELLED"
    env.window.dialog_result = []
    assert env.wrapper.audio_choose_folder()["code"] == "E_CANCELLED"
    assert no_real_tk_dialog == []  # отмена не открывает второе окно выбора
    env.window.dialog_result = [str(tmp_path / "нет-такой-папки")]
    assert env.wrapper.audio_choose_folder()["ok"] is False


def test_choose_folder_enqueues_and_reports_status(env, tmp_path):
    root = tmp_path / "records"
    (root / "sub").mkdir(parents=True)
    (root / "a.wav").write_bytes(b"x")
    (root / "sub" / "b.wav").write_bytes(b"x")
    env.window.dialog_result = [str(root)]
    result = env.wrapper.audio_choose_folder(False)
    assert result["ok"] is True and result["count"] == 2
    assert any("audioFolderStatus" in script for script in env.window.js)
    state = env.wrapper.audio_get_state()
    assert len(state["folders"]) == 1
    folder_id = state["folders"][0]["id"]
    assert env.wrapper.audio_cancel_folder(folder_id) == {"ok": True}
    assert env.wrapper.audio_cancel_folder("нет") == {"ok": False}


def test_drop_folder_variants(env, tmp_path):
    root = tmp_path / "drop"
    root.mkdir()
    (root / "a.wav").write_bytes(b"x")
    seen = []
    env.wrapper._audio_start_folder = lambda path, cont: seen.append((path, cont))
    env.wrapper.files_dropped("audio_folder", [str(root)])
    env.wrapper.files_dropped("audio_folder_continue", [str(root)])
    assert seen == [(str(root), False), (str(root), True)]
    env.wrapper.files_dropped("audio_folder", [str(root), str(root)])
    assert len(seen) == 2
    assert any("audioFolderStatus" in script for script in env.window.js)


def test_reveal_roster_and_voice_sample_shapes(env):
    assert env.wrapper.audio_reveal_folder("нет") == {"ok": False}
    roster = env.wrapper.audio_get_roster()
    assert roster["ok"] is True
    assert env.wrapper.audio_get_voice_sample("нет", 0) == {"ok": False}
