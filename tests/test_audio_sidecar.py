# -*- coding: utf-8 -*-
"""Пути аудио-ассетов и обёртка над сайдкаром docxdodyr-audio (раздел 6.1, 6.2)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import app_paths
import audio_sidecar
from audio_sidecar import SidecarError

FIXTURES = Path(__file__).parent / "fixtures" / "audio"
FAKE = FIXTURES / "fake_sidecar.py"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-группы процессов")


# ---------------------------------------------------------------- app_paths: пути


def test_audio_dir_env_has_priority_and_is_realpath(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("нет прав на symlink")
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(link))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert app_paths.get_audio_dir() == real.resolve()


def test_audio_dir_frozen_uses_realpath_of_bundle_audio(tmp_path, monkeypatch):
    resources = tmp_path / "Contents" / "Resources"
    frameworks = tmp_path / "Contents" / "Frameworks"
    (resources / "audio").mkdir(parents=True)
    frameworks.mkdir(parents=True)
    try:
        (frameworks / "audio").symlink_to(resources / "audio", target_is_directory=True)
    except OSError:
        pytest.skip("нет прав на symlink")
    monkeypatch.delenv("DOCXDODYR_AUDIO_ASSETS", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(frameworks), raising=False)
    assert app_paths.get_audio_dir() == (resources / "audio").resolve()


def test_audio_dir_dev_default_is_build_stage(monkeypatch):
    monkeypatch.delenv("DOCXDODYR_AUDIO_ASSETS", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    path = app_paths.get_audio_dir()
    assert path.name == "audio"
    assert path.parent.parent.name == "build-audio-stage"
    assert path.parent.name in {"macos-arm64", "macos-x86_64", "windows-x64", "linux-x64"}


def test_sidecar_path_env_priority(tmp_path, monkeypatch):
    exe = tmp_path / "custom-sidecar"
    exe.write_bytes(b"x")
    monkeypatch.setenv("DOCXDODYR_AUDIO_SIDECAR", str(exe))
    assert app_paths.get_audio_sidecar_path() == exe.resolve()


def test_sidecar_path_default_inside_audio_bin(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCXDODYR_AUDIO_SIDECAR", raising=False)
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(tmp_path))
    assert app_paths.get_audio_sidecar_path() is None  # файла нет
    name = "docxdodyr-audio.exe" if sys.platform == "win32" else "docxdodyr-audio"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / name).write_bytes(b"x")
    assert app_paths.get_audio_sidecar_path() == (tmp_path / "bin" / name).resolve()


def test_output_dir_next_to_source_when_writable(tmp_path):
    src = tmp_path / "Запись разговора.mp3"
    src.write_bytes(b"x")
    assert app_paths.resolve_audio_output_dir(src) == tmp_path.resolve()


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="нужны права обычного пользователя POSIX")
def test_output_dir_falls_back_to_downloads(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    ro = tmp_path / "ro"
    ro.mkdir()
    src = ro / "a.wav"
    src.write_bytes(b"x")
    ro.chmod(0o500)
    try:
        out = app_paths.resolve_audio_output_dir(src)
    finally:
        ro.chmod(0o700)
    assert out == home / "Downloads" / "DOCXdodyr_Output"
    assert out.is_dir()


# ---------------------------------------------------------------- app_paths: манифест


def _make_assets(root: Path, files: dict[str, bytes], *, version="9.9.9") -> Path:
    entries = {}
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        entries[rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "exec": False}
    (root / "manifest.json").write_text(
        json.dumps({"version": 1, "files": entries, "crispasr": "0", "ffmpeg": "0", "sidecar": version}),
        encoding="utf-8",
    )
    return root


@pytest.fixture()
def hash_counter(monkeypatch):
    calls = []
    original = app_paths._sha256_file

    def counting(path):
        calls.append(str(path))
        return original(path)

    monkeypatch.setattr(app_paths, "_sha256_file", counting)
    return calls


def test_manifest_ok_then_cached(tmp_path, hash_counter):
    audio = _make_assets(tmp_path / "audio", {"models/a.bin": b"alpha", "bin/x": b"beta"})
    app_paths.verify_audio_manifest(audio)
    assert len(hash_counter) == 2
    app_paths.verify_audio_manifest(audio)
    assert len(hash_counter) == 2  # из кэша


def test_manifest_mismatch_raises_and_is_not_cached(tmp_path, hash_counter):
    audio = _make_assets(tmp_path / "audio", {"models/a.bin": b"alpha"})
    (audio / "models" / "a.bin").write_bytes(b"alphX")  # тот же размер
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(audio)
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(audio)
    assert len(hash_counter) == 2


def test_manifest_cache_invalidated_by_file_change(tmp_path, hash_counter):
    audio = _make_assets(tmp_path / "audio", {"models/a.bin": b"alpha"})
    app_paths.verify_audio_manifest(audio)
    (audio / "models" / "a.bin").write_bytes(b"corrupted!")
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(audio)


def test_manifest_cache_invalidated_by_app_version(tmp_path, hash_counter, monkeypatch):
    audio = _make_assets(tmp_path / "audio", {"models/a.bin": b"alpha"})
    app_paths.verify_audio_manifest(audio)
    monkeypatch.setattr(app_paths, "_app_version", lambda: "0.0.1-other")
    app_paths.verify_audio_manifest(audio)
    assert len(hash_counter) == 2


def test_manifest_missing_file_or_manifest(tmp_path):
    audio = _make_assets(tmp_path / "audio", {"models/a.bin": b"alpha"})
    (audio / "models" / "a.bin").unlink()
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(audio)
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(tmp_path / "empty")


@pytest.mark.parametrize("rel", ["../evil", "/abs/path", "a/../../b"])
def test_manifest_rejects_escaping_paths(tmp_path, rel):
    audio = _make_assets(tmp_path / "audio", {"ok.bin": b"1"})
    manifest = json.loads((audio / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][rel] = {"sha256": "0" * 64, "size": 1, "exec": False}
    (audio / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(app_paths.AudioManifestError):
        app_paths.verify_audio_manifest(audio)


# ---------------------------------------------------------------- подставной сайдкар


class FakeSidecar:
    def __init__(self, directory: Path):
        self.dir = directory
        self.mode_file = directory / "mode.json"
        self.record_file = directory / "mode.record.json"
        self.command = [sys.executable, str(directory / "fake_sidecar.py"), "--mode-file", str(self.mode_file)]

    def mode(self, **kwargs):
        self.mode_file.write_text(json.dumps(kwargs), encoding="utf-8")

    def record(self) -> dict:
        return json.loads(self.record_file.read_text(encoding="utf-8"))


def ev(**fields) -> str:
    return json.dumps(fields, ensure_ascii=False)


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    directory = tmp_path / "fake"
    directory.mkdir()
    shutil.copy(FAKE, directory / "fake_sidecar.py")
    sidecar = FakeSidecar(directory)
    monkeypatch.setattr(audio_sidecar, "_base_command", lambda: list(sidecar.command))
    assets = _make_assets(tmp_path / "assets", {"models/m.bin": b"model"})
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(assets))
    return sidecar


@pytest.fixture()
def work(tmp_path):
    path = tmp_path / "work dir Задача"
    path.mkdir()
    return path


def collect():
    events = []
    return events, events.append


def test_events_parsed_unknown_ignored_result_returned(fake, work):
    fake.mode(lines=[
        ev(event="progress", stage="prepare", percent=10, extra="ignored"),
        ev(event="brand_new_event", x=1),
        ev(event="prepared", duration_ms=1000, decoder="native", channels=2, sample_rate=44100, future=True),
    ])
    events, on_event = collect()
    result = audio_sidecar.prepare(work / "in.wav", work, on_event, threading.Event())
    assert result["event"] == "prepared" and result["decoder"] == "native"
    assert [e["event"] for e in events] == ["progress", "prepared"]
    assert events[0]["percent"] == 10


def test_invalid_lines_ignored_and_never_logged(fake, work, caplog):
    secret = "СЕКРЕТНАЯ РЕЧЬ ИВАНОВ"
    fake.mode(lines=[secret, "{broken json " + secret, "[1,2]", "", ev(event="done", elapsed_ms=5, intervals=0)])
    events, on_event = collect()
    with caplog.at_level(logging.DEBUG):
        result = audio_sidecar.bleep(work / "i.wav", work / "iv.json", work / "o.wav", work, "native",
                                     on_event, threading.Event())
    assert result["event"] == "done"
    assert [e["event"] for e in events] == ["done"]
    assert secret not in caplog.text and "СЕКРЕТНАЯ" not in caplog.text


def test_error_event_gives_sidecar_error_with_code(fake, work):
    fake.mode(lines=[ev(event="error", code="E_NO_SPEECH", message="no speech", log_tail="", reason=None)], exit=6)
    with pytest.raises(SidecarError) as info:
        audio_sidecar.turns(work)
    assert info.value.code == "E_NO_SPEECH"
    assert info.value.message == "no speech"


def test_error_event_wins_over_exit_code(fake, work):
    fake.mode(lines=[ev(event="error", code="E_DECODE", message="m", log_tail="", reason="x")], exit=70)
    with pytest.raises(SidecarError) as info:
        audio_sidecar.prepare(work / "a.mp3", work, None, threading.Event())
    assert info.value.code == "E_DECODE"
    assert info.value.reason == "x"


@pytest.mark.parametrize("exit_code,code", [
    (2, "E_USAGE"), (3, "E_INPUT_MISSING"), (4, "E_DECODE"), (5, "E_NO_AUDIO"), (6, "E_NO_SPEECH"),
    (7, "E_ASR_FAILED"), (8, "E_CANCELLED"), (9, "E_ASSETS"), (10, "E_OUT_WRITE"), (70, "E_INTERNAL"),
    (1, "E_INTERNAL"), (123, "E_INTERNAL"),
])
def test_exit_code_fallback_when_no_error_event(fake, work, exit_code, code):
    fake.mode(lines=[ev(event="progress", stage="prepare", percent=None)], exit=exit_code)
    with pytest.raises(SidecarError) as info:
        audio_sidecar.prepare(work / "a.mp3", work, None, threading.Event())
    assert info.value.code == code


def test_success_without_final_event_is_internal_error(fake, work):
    fake.mode(lines=[ev(event="progress", stage="prepare", percent=1)], exit=0)
    with pytest.raises(SidecarError) as info:
        audio_sidecar.turns(work)
    assert info.value.code == "E_INTERNAL"


def test_user_messages_russian_by_code_and_usage_as_internal():
    assert audio_sidecar.user_message("E_NO_SPEECH") == "Речь в записи не найдена."
    assert audio_sidecar.user_message("E_ASSETS", "media_foundation").startswith("В этой редакции Windows")
    assert audio_sidecar.user_message("E_ASSETS", "non_ascii_path").startswith("Путь к временной папке")
    assert audio_sidecar.user_message("E_ASSETS", "something_else") == (
        "Компоненты распознавания не найдены. Переустановите приложение.")
    assert audio_sidecar.user_message("E_USAGE") == audio_sidecar.user_message("E_INTERNAL")
    assert audio_sidecar.user_message("E_ISOLATION") == "Не удалось включить сетевую изоляцию, запуск отменён."
    assert audio_sidecar.user_message("E_CANCELLED") == "Отменено."
    assert audio_sidecar.user_message("E_TOTALLY_NEW") == audio_sidecar.user_message("E_INTERNAL")
    for reason in ("dll_not_found", "dll_init_failed", "access_violation", "bad_image", "illegal_instruction", "access_denied"):
        msg = audio_sidecar.user_message("E_ASR_FAILED", reason)
        assert msg != audio_sidecar.user_message("E_ASR_FAILED")
        assert len(msg) > 20


def test_log_tail_is_sanitized_of_paths(fake, work):
    users = "/" + "Users"  # без литерала пути профиля в исходниках
    tail = (f"crispasr: loading {users}/ivan/Library/Caches/ggml-metal/Apple_M4.archive\n"
            "whisper_vad_init_from_file: /Volumes/Data/models/ggml-silero.bin\n"
            "see C:\\Users\\Иван\\AppData\\Local\\Temp\\x.log")
    fake.mode(lines=[ev(event="error", code="E_ASR_FAILED", message="m", log_tail=tail, reason=None)], exit=7)
    with pytest.raises(SidecarError) as info:
        audio_sidecar.transcribe(work, None, threading.Event())
    shown = info.value.log_tail
    assert "ivan" not in shown and "Иван" not in shown and "/Volumes/Data" not in shown
    assert "crispasr: loading" in shown


def test_arguments_for_each_subcommand_with_unicode_paths(fake, work, tmp_path):
    audio = tmp_path / "Входной файл с пробелом.m4a"
    fake.mode(lines=[ev(event="prepared", duration_ms=1, decoder="ffmpeg", channels=1, sample_rate=8000)])
    audio_sidecar.prepare(audio, work, None, threading.Event())
    argv = fake.record()["argv"]
    assert argv[0] == "prepare"
    assert argv[argv.index("--input") + 1] == str(audio)
    assert argv[argv.index("--work") + 1] == str(work)
    assert argv[argv.index("--assets") + 1] == str(app_paths.get_audio_dir())

    fake.mode(lines=[ev(event="done", peak_rss_bytes=1, elapsed_ms=1, build="normal")])
    audio_sidecar.transcribe(work, None, threading.Event(), language="en")
    argv = fake.record()["argv"]
    assert argv[0] == "transcribe" and argv[argv.index("--language") + 1] == "en"

    fake.mode(lines=[ev(event="result", version=1, duration_ms=1, turns_count=0, speakers=[], path="turns.json")])
    audio_sidecar.turns(work)
    argv = fake.record()["argv"]
    assert argv[0] == "turns" and "--assets" not in argv and argv[argv.index("--work") + 1] == str(work)

    fake.mode(lines=[ev(event="done", elapsed_ms=1, intervals=2)])
    out = work / "вывод.wav"
    audio_sidecar.bleep(audio, work / "intervals.json", out, work, "ffmpeg", None, threading.Event())
    argv = fake.record()["argv"]
    assert argv[0] == "bleep"
    assert argv[argv.index("--intervals") + 1] == str(work / "intervals.json")
    assert argv[argv.index("--out") + 1] == str(out)
    assert argv[argv.index("--force-decoder") + 1] == "ffmpeg"


def _stdin_spy(monkeypatch):
    """Wraps Popen: records the stdin argument and whether stdin was closed while the process still ran."""
    seen = {"stdin": [], "closed_while_running": []}
    real = subprocess.Popen

    class Stdin:
        def __init__(self, stream, proc):
            self._stream, self._proc = stream, proc

        def close(self):
            seen["closed_while_running"].append(self._proc.poll() is None)
            self._stream.close()

        def __getattr__(self, name):
            return getattr(self._stream, name)

    def popen(*args, **kwargs):
        seen["stdin"].append(kwargs.get("stdin"))
        proc = real(*args, **kwargs)
        proc.stdin = Stdin(proc.stdin, proc)
        return proc

    monkeypatch.setattr(audio_sidecar.subprocess, "Popen", popen)
    return seen


@pytest.mark.parametrize("operation", ["prepare", "transcribe", "turns", "bleep"])
def test_every_operation_keeps_stdin_open_until_the_process_ends(fake, work, monkeypatch, operation):
    seen = _stdin_spy(monkeypatch)
    final = {
        "prepare": ev(event="prepared", duration_ms=1, decoder="native"),
        "transcribe": ev(event="done", peak_rss_bytes=1, elapsed_ms=1, build="normal"),
        "turns": ev(event="result", version=1, duration_ms=1, turns_count=0, speakers=[], path="turns.json"),
        "bleep": ev(event="done", elapsed_ms=1, intervals=0),
    }[operation]
    fake.mode(wait_stdin=0.3, lines=[final]) if operation != "turns" else fake.mode(lines=[final])
    calls = {
        "prepare": lambda: audio_sidecar.prepare(work / "a.wav", work),
        "transcribe": lambda: audio_sidecar.transcribe(work),
        "turns": lambda: audio_sidecar.turns(work),
        "bleep": lambda: audio_sidecar.bleep(work / "a.wav", work / "i.json", work / "o.wav", work, "native"),
    }
    calls[operation]()
    assert seen["stdin"] == [subprocess.PIPE]
    assert seen["closed_while_running"] == [False]
    if operation != "turns":
        assert fake.record()["stdin_eof"] is False


def test_stdin_stays_open_during_run(fake, work):
    fake.mode(wait_stdin=0.6, lines=[ev(event="done", peak_rss_bytes=1, elapsed_ms=1, build="normal")])
    result = audio_sidecar.transcribe(work, None, threading.Event())
    assert result["event"] == "done"  # EOF на stdin дал бы код 8
    assert fake.record()["stdin_eof"] is False


def test_cancel_sends_cancel_line_and_raises_cancelled(fake, work):
    fake.mode(wait_stdin=30)
    cancel = threading.Event()
    threading.Timer(0.4, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(SidecarError) as info:
        audio_sidecar.transcribe(work, None, cancel)
    assert info.value.code == "E_CANCELLED"
    assert time.monotonic() - started < 3
    assert "cancel" in fake.record()["stdin_lines"]


def test_cancel_already_set_before_start(fake, work):
    fake.mode(wait_stdin=30)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SidecarError) as info:
        audio_sidecar.prepare(work / "a.mp3", work, None, cancel)
    assert info.value.code == "E_CANCELLED"


@posix_only
def test_cancel_kills_process_group_after_grace(fake, work):
    fake.mode(ignore_cancel=True, spawn_child=True)
    cancel = threading.Event()
    run = audio_sidecar.SidecarRun(
        fake.command + ["transcribe", "--work", str(work)], cancel, None, kill_after=0.4)
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(SidecarError) as info:
        run.run()
    assert info.value.code == "E_CANCELLED"
    assert time.monotonic() - started < 3
    child = fake.record()["child_pid"]
    assert child
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("дочерний процесс пережил убийство группы")


def test_missing_sidecar_is_assets_error(tmp_path, monkeypatch, work):
    monkeypatch.setenv("DOCXDODYR_AUDIO_SIDECAR", str(tmp_path / "nope"))
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(tmp_path / "nope-assets"))
    with pytest.raises(SidecarError) as info:
        audio_sidecar.turns(work)
    assert info.value.code == "E_ASSETS"


# ---------------------------------------------------------------- check_sidecar


def test_version_queries_hide_console_window_on_windows(monkeypatch):
    import capabilities
    seen = []

    class Done:
        stdout = b'{"name": "docxdodyr-audio", "protocol": 1}\n'

    def fake_run(cmd, **kwargs):
        seen.append(kwargs)
        return Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(audio_sidecar.app_paths, "verify_audio_manifest", lambda *a, **k: None)
    monkeypatch.setattr(audio_sidecar, "_base_command", lambda: ["sidecar"])
    monkeypatch.setattr(audio_sidecar.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(capabilities, "_AUDIO_VERSION_CACHE", {})
    audio_sidecar.check_sidecar()
    capabilities._query_sidecar_version(["sidecar"])
    assert len(seen) == 2
    assert all(kw.get("creationflags") == 0x08000000 for kw in seen)
    monkeypatch.setattr(audio_sidecar.sys, "platform", "darwin")
    assert audio_sidecar.hidden_window_kwargs() == {}



def test_check_sidecar_ok(fake):
    info = audio_sidecar.check_sidecar()
    assert info["protocol"] == 1 and info["name"] == "docxdodyr-audio"


def test_check_sidecar_wrong_protocol(fake):
    fake.mode(version={"name": "docxdodyr-audio", "version": "9", "protocol": 2})
    with pytest.raises(SidecarError) as info:
        audio_sidecar.check_sidecar()
    assert info.value.code == "E_ASSETS"


def test_check_sidecar_garbage_version(fake):
    fake.mode(version="not an object")
    with pytest.raises(SidecarError) as info:
        audio_sidecar.check_sidecar()
    assert info.value.code == "E_ASSETS"


def test_check_sidecar_assets_missing(fake, monkeypatch, tmp_path):
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(tmp_path / "absent"))
    with pytest.raises(SidecarError) as info:
        audio_sidecar.check_sidecar()
    assert info.value.code == "E_ASSETS"


def test_check_sidecar_manifest_mismatch(fake, tmp_path):
    (tmp_path / "assets" / "models" / "m.bin").write_bytes(b"MODEL")
    with pytest.raises(SidecarError) as info:
        audio_sidecar.check_sidecar()
    assert info.value.code == "E_ASSETS"


# ---------------------------------------------------------------- настоящий сайдкар

REAL = os.environ.get("DOCXDODYR_AUDIO_SIDECAR")
needs_real = pytest.mark.skipif(not REAL, reason="нет DOCXDODYR_AUDIO_SIDECAR")


@needs_real
def test_real_sidecar_version(tmp_path, monkeypatch):
    assets = _make_assets(tmp_path / "assets", {"models/m.bin": b"model"})
    monkeypatch.setenv("DOCXDODYR_AUDIO_ASSETS", str(assets))
    info = audio_sidecar.check_sidecar()
    assert info == {"name": "docxdodyr-audio", "version": info["version"], "protocol": 1}


@needs_real
def test_real_sidecar_turns_match_golden(tmp_path):
    work = tmp_path / "работа с пробелом"
    work.mkdir()
    shutil.copy(FIXTURES / "crispasr_basic.json", work / "result.json")
    result = audio_sidecar.turns(work)
    golden = json.loads((FIXTURES / "crispasr_basic.turns.json").read_text(encoding="utf-8"))
    produced = json.loads((work / "turns.json").read_text(encoding="utf-8"))
    assert produced == golden
    assert result["event"] == "result" and result["path"] == "turns.json"
    assert result["turns_count"] == len(golden["turns"])
    assert "text" not in json.dumps(result)


@needs_real
@pytest.mark.parametrize("fixture", ["crispasr_empty.json", "crispasr_blank.json"])
def test_real_sidecar_empty_result_is_no_speech(tmp_path, fixture):
    shutil.copy(FIXTURES / fixture, tmp_path / "result.json")
    with pytest.raises(SidecarError) as info:
        audio_sidecar.turns(tmp_path)
    assert info.value.code == "E_NO_SPEECH"
