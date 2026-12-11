"""Packaging of the audio payload: spec, build scripts and the checks of a built application.

Nothing here builds an application or starts a real binary: the payload is a synthetic tree
and every external command is replaced by a recording runner.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts import build_macos, build_windows, stage_audio_assets as stage, verify_packaged_app as verifier

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "DOCXdodyr.spec"
POSIX = os.name == "posix"
MODELS = ("gigaam-v4-e2e-rnnt-q8_0.gguf", "Nemotron-3-Diarization.q8_0.gguf", "ggml-silero-v6.2.0.bin")
MACHO_MAGIC = b"\xcf\xfa\xed\xfe"
BAD_EXIT = 0xC0000135
OCR_ENGINE = "tess" + "eract"  # the forbidden engine, spelled out only here


# --- spec -------------------------------------------------------------------------------

def _calls(tree, name):
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and (getattr(n.func, "id", None) == name or getattr(n.func, "attr", None) == name)]


def test_spec_collects_the_audio_tree_after_analysis():
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    (tree_call,) = _calls(tree, "Tree")
    keywords = {k.arg: ast.literal_eval(k.value) for k in tree_call.keywords}
    assert keywords == {"prefix": "audio", "typecode": "DATA"}
    (collect,) = _calls(tree, "COLLECT")
    assert "audio_tree" in {n.id for arg in collect.args for n in ast.walk(arg) if isinstance(n, ast.Name)}


def test_spec_keeps_the_audio_tree_out_of_analysis():
    source = SPEC.read_text(encoding="utf-8")
    (analysis,) = _calls(ast.parse(source), "Analysis")
    text = ast.get_source_segment(source, analysis)
    assert "DOCXDODYR_AUDIO_STAGE" not in text
    assert "audio_tree" not in text and "audio_stage" not in text
    assert "Tree(" not in text


def test_spec_lists_the_release_notes_of_this_version():
    assert "RELEASE_NOTES_v3.2.0.md" in SPEC.read_text(encoding="utf-8")


def _run_audio_part(env, tree_stub):
    source = SPEC.read_text(encoding="utf-8")
    body = [n for n in ast.parse(source).body
            if (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in {"audio_stage", "audio_tree"} for t in n.targets))
            or (isinstance(n, ast.If) and "audio_stage" in {x.id for x in ast.walk(n.test) if isinstance(x, ast.Name)})]
    assert body, "audio part of the spec not found"
    scope = {"os": type("O", (), {"environ": env}), "Path": Path, "Tree": tree_stub}
    exec(compile(ast.Module(body=body, type_ignores=[]), "spec", "exec"), scope)
    return scope["audio_tree"]


def test_spec_without_stage_builds_without_audio():
    assert _run_audio_part({}, lambda *a, **k: pytest.fail("Tree must not be created")) == []


def test_spec_with_stage_without_manifest_fails(tmp_path):
    with pytest.raises(SystemExit, match="manifest.json"):
        _run_audio_part({"DOCXDODYR_AUDIO_STAGE": str(tmp_path)}, lambda *a, **k: [])
    with pytest.raises(SystemExit, match="manifest.json"):
        _run_audio_part({"DOCXDODYR_AUDIO_STAGE": str(tmp_path / "absent")}, lambda *a, **k: [])


def test_spec_with_stage_collects_it_as_data(tmp_path):
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    seen = []
    result = _run_audio_part({"DOCXDODYR_AUDIO_STAGE": str(tmp_path)},
                             lambda *a, **k: seen.append((a, k)) or ["entry"])
    assert result == ["entry"]
    assert seen == [((str(tmp_path),), {"prefix": "audio", "typecode": "DATA"})]


# --- build scripts: only a check of the staged payload -------------------------------------

def _stage_dir(tmp_path, content=b"payload"):
    folder = tmp_path / "stage" / "audio"
    (folder / "bin").mkdir(parents=True)
    (folder / "bin" / "ffmpeg").write_bytes(content)
    manifest = {"version": 1, "files": {"bin/ffmpeg": {
        "sha256": hashlib.sha256(content).hexdigest(), "size": len(content), "exec": True}}}
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


@pytest.mark.parametrize("module", [build_macos, build_windows])
def test_build_scripts_ignore_an_unset_stage(module, monkeypatch):
    monkeypatch.delenv("DOCXDODYR_AUDIO_STAGE", raising=False)
    assert module.check_audio_stage() is None


@pytest.mark.parametrize("module", [build_macos, build_windows])
def test_build_scripts_accept_a_consistent_stage(module, tmp_path, monkeypatch):
    monkeypatch.setenv("DOCXDODYR_AUDIO_STAGE", str(_stage_dir(tmp_path)))
    assert Path(module.check_audio_stage()) == tmp_path / "stage" / "audio"


@pytest.mark.parametrize("module", [build_macos, build_windows])
def test_build_scripts_refuse_a_stage_without_manifest(module, tmp_path, monkeypatch):
    monkeypatch.setenv("DOCXDODYR_AUDIO_STAGE", str(tmp_path))
    with pytest.raises(RuntimeError, match="manifest.json"):
        module.check_audio_stage()


@pytest.mark.parametrize("module", [build_macos, build_windows])
def test_build_scripts_refuse_a_changed_file(module, tmp_path, monkeypatch):
    folder = _stage_dir(tmp_path)
    (folder / "bin" / "ffmpeg").write_bytes(b"tampered")
    monkeypatch.setenv("DOCXDODYR_AUDIO_STAGE", str(folder))
    with pytest.raises(RuntimeError, match="SHA-256"):
        module.check_audio_stage()


@pytest.mark.parametrize("module", [build_macos, build_windows])
def test_build_scripts_refuse_a_missing_file(module, tmp_path, monkeypatch):
    folder = _stage_dir(tmp_path)
    (folder / "bin" / "ffmpeg").unlink()
    monkeypatch.setenv("DOCXDODYR_AUDIO_STAGE", str(folder))
    with pytest.raises(RuntimeError, match="ffmpeg"):
        module.check_audio_stage()


def test_macos_build_checks_the_stage_before_pyinstaller(tmp_path, monkeypatch):
    class Stop(Exception):
        pass

    def refuse():
        raise Stop

    monkeypatch.setattr(build_macos, "check_audio_stage", refuse)
    monkeypatch.setattr(build_macos, "platform", SimpleNamespace(machine=lambda: "arm64"))
    monkeypatch.setattr(build_macos, "sys", SimpleNamespace(version_info=(3, 11, 0)))
    monkeypatch.setattr(build_macos, "run_command", lambda *a, **k: pytest.fail("PyInstaller was started"))
    with pytest.raises(Stop):
        build_macos.build_app(clean=False, output_root=tmp_path / "out")


def test_windows_build_checks_the_stage_before_cleaning(tmp_path, monkeypatch):
    class Stop(Exception):
        pass

    def refuse():
        raise Stop

    monkeypatch.setattr(build_windows, "check_audio_stage", refuse)
    monkeypatch.setattr(build_windows, "sys", SimpleNamespace(platform="win32", version_info=(3, 11, 0), executable="python"))
    monkeypatch.setattr(build_windows, "BUILD_DIR", tmp_path / "build")
    monkeypatch.setattr(build_windows, "shutil", SimpleNamespace(rmtree=lambda *a, **k: pytest.fail("build was cleaned")))
    (tmp_path / "build").mkdir()
    with pytest.raises(Stop):
        build_windows.build_app(clean=True)


def _windows_results(tmp_path, monkeypatch, with_manifest, stage_set):
    monkeypatch.setattr(build_windows, "APP_DIR", tmp_path)
    monkeypatch.setattr(build_windows, "MAIN_EXE", tmp_path / "missing.exe")
    if stage_set:
        monkeypatch.setenv("DOCXDODYR_AUDIO_STAGE", str(tmp_path / "stage"))
    else:
        monkeypatch.delenv("DOCXDODYR_AUDIO_STAGE", raising=False)
    if with_manifest:
        folder = tmp_path / "_internal" / "audio"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text("{}", encoding="utf-8")
    return build_windows.verify_build()


def test_windows_verify_requires_the_audio_manifest_when_a_stage_is_set(tmp_path, monkeypatch):
    assert _windows_results(tmp_path, monkeypatch, with_manifest=False, stage_set=True)["audio"] == "FAIL"


def test_windows_verify_accepts_the_packaged_manifest(tmp_path, monkeypatch):
    assert _windows_results(tmp_path, monkeypatch, with_manifest=True, stage_set=True)["audio"] == "PASS"


def test_windows_verify_passes_without_a_stage(tmp_path, monkeypatch):
    assert _windows_results(tmp_path, monkeypatch, with_manifest=False, stage_set=False)["audio"] == "PASS"


# --- manifest after code signing ------------------------------------------------------------

def _signed_app(tmp_path):
    """A synthetic .app whose audio folder has a consistent manifest (as staged before signing)."""
    app = tmp_path / "Fake.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "DOCXdodyr").write_bytes(MACHO_MAGIC + b"main")
    audio = app / "Contents" / "Resources" / "audio"
    files = {"bin/ffmpeg": MACHO_MAGIC + b"ffmpeg", "bin/docxdodyr-audio": MACHO_MAGIC + b"sidecar",
             "bin/crispasr/libc2pa_c.dylib": MACHO_MAGIC + b"lib", "models/m.gguf": b"model",
             "licenses/L.txt": b"licence"}
    entries = {}
    for rel, data in files.items():
        path = audio / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entries[rel] = {"sha256": _sha(data), "size": len(data), "exec": Path(rel).name in stage.EXECUTABLE_NAMES}
    manifest = {"version": 1, "files": entries, "crispasr": "0.8.56", "ffmpeg": "7.1.6", "sidecar": "1.0.0"}
    (audio / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return app, audio


def _fake_codesign(app, audio, events):
    """Replaces run_command: ``codesign`` appends a signature to Mach-O files like the real tool."""
    def run(cmd, **kwargs):
        target = Path(cmd[-1])
        if target.is_file():
            target.write_bytes(target.read_bytes() + b"\x00signature")
        manifest_ok = True
        try:
            stage.check_stage(audio)
        except RuntimeError:
            manifest_ok = False
        events.append((target.name, manifest_ok))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


def test_refresh_manifest_records_resigned_binaries(tmp_path):
    app, audio = _signed_app(tmp_path)
    for rel in ("bin/ffmpeg", "bin/docxdodyr-audio", "bin/crispasr/libc2pa_c.dylib"):
        (audio / rel).write_bytes((audio / rel).read_bytes() + b"sig")
    changed = stage.refresh_manifest_after_signing(audio)
    assert sorted(changed) == ["bin/crispasr/libc2pa_c.dylib", "bin/docxdodyr-audio", "bin/ffmpeg"]
    stage.check_stage(audio)
    manifest = json.loads((audio / "manifest.json").read_text(encoding="utf-8"))
    assert {k: manifest[k] for k in ("version", "crispasr", "ffmpeg", "sidecar")} == {
        "version": 1, "crispasr": "0.8.56", "ffmpeg": "7.1.6", "sidecar": "1.0.0"}
    assert manifest["files"]["bin/ffmpeg"]["exec"] is True
    assert manifest["files"]["models/m.gguf"]["exec"] is False


def test_refresh_manifest_without_changes_is_a_no_op(tmp_path):
    app, audio = _signed_app(tmp_path)
    assert stage.refresh_manifest_after_signing(audio) == []
    stage.check_stage(audio)


@pytest.mark.parametrize("rel", ["models/m.gguf", "licenses/L.txt"])
def test_refresh_manifest_refuses_a_changed_non_binary(tmp_path, rel):
    app, audio = _signed_app(tmp_path)
    (audio / rel).write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="Mach-O"):
        stage.refresh_manifest_after_signing(audio)


def test_refresh_manifest_refuses_a_binary_replaced_by_a_script(tmp_path):
    app, audio = _signed_app(tmp_path)
    (audio / "bin" / "ffmpeg").write_bytes(b"#!/bin/sh\n")
    with pytest.raises(RuntimeError, match="Mach-O"):
        stage.refresh_manifest_after_signing(audio)


def test_refresh_manifest_refuses_an_extra_or_missing_file(tmp_path):
    app, audio = _signed_app(tmp_path)
    (audio / "bin" / "extra").write_bytes(MACHO_MAGIC)
    with pytest.raises(RuntimeError, match="set of audio files"):
        stage.refresh_manifest_after_signing(audio)
    (audio / "bin" / "extra").unlink()
    (audio / "licenses" / "L.txt").unlink()
    with pytest.raises(RuntimeError, match="set of audio files"):
        stage.refresh_manifest_after_signing(audio)


def test_sign_app_rewrites_the_audio_manifest_before_the_final_signatures(tmp_path, monkeypatch):
    app, audio = _signed_app(tmp_path)
    events = []
    monkeypatch.setattr(build_macos, "run_command", _fake_codesign(app, audio, events))
    build_macos.sign_app(app, "-")
    stage.check_stage(audio)  # the manifest in the signed bundle matches its files
    names = [name for name, _ in events]
    assert names[-2:] == ["DOCXdodyr", "Fake.app"]
    # Nested binaries are signed while the manifest is still stale; the final two signatures see it fixed.
    assert dict(events[-2:]) == {"DOCXdodyr": True, "Fake.app": True}
    assert not all(ok for name, ok in events[:-2])


def test_sign_app_refuses_a_tampered_model(tmp_path, monkeypatch):
    app, audio = _signed_app(tmp_path)
    (audio / "models" / "m.gguf").write_bytes(b"tampered")
    monkeypatch.setattr(build_macos, "run_command", _fake_codesign(app, audio, []))
    with pytest.raises(RuntimeError, match="Mach-O"):
        build_macos.sign_app(app, "-")


def test_sign_app_without_audio_signs_as_before(tmp_path, monkeypatch):
    app = tmp_path / "Fake.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "DOCXdodyr").write_bytes(MACHO_MAGIC + b"main")
    events = []
    monkeypatch.setattr(build_macos, "run_command", lambda cmd, **k: events.append(cmd[-1]) or SimpleNamespace())
    build_macos.sign_app(app, "-")
    assert events[-1] == str(app)


# --- checks of a built application (11.7) -------------------------------------------------

def _sha(data):
    return hashlib.sha256(data).hexdigest()


class World:
    """A synthetic packaged application plus a recording command runner."""

    def __init__(self, tmp_path, platform_name, builds=("crispasr",)):
        self.platform = platform_name
        self.windows = platform_name == "win32"
        self.builds = builds
        self.calls = []
        self.out = {}
        self.imports = {}
        self.root = tmp_path / ("dist" if self.windows else "Fake.app")
        self.audio = self.root / ("_internal/audio" if self.windows else "Contents/Resources/audio")
        exe = ".exe" if self.windows else ""
        files = {f"bin/docxdodyr-audio{exe}": b"sidecar", f"bin/ffmpeg{exe}": b"ffmpeg"}
        for build in builds:
            files[f"bin/{build}/crispasr{exe}"] = b"engine-" + build.encode()
            files[f"bin/{build}/LICENSE"] = b"licence"
            if self.windows:
                files[f"bin/{build}/openblas.dll"] = b"blas-" + build.encode()
                for dll in ("vcruntime140.dll", "msvcp140.dll"):
                    files[f"bin/{build}/{dll}"] = b"redist-" + build.encode()
                self.imports[f"bin/{build}/crispasr{exe}"] = [
                    "KERNEL32.dll", "VCRUNTIME140.dll", "MSVCP140.dll", "openblas.dll"]
            else:
                files[f"bin/{build}/libc2pa_c.dylib"] = b"c2pa-" + build.encode()
        for name in MODELS:
            files[f"models/{name}"] = b"model-" + name.encode()
        files["licenses/LGPL-2.1.txt"] = b"licence text"
        self.manifest = {}
        for rel, data in files.items():
            path = self.audio / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            executable = Path(rel).name in stage.EXECUTABLE_NAMES
            if not self.windows and (executable or rel.endswith(".dylib")):
                data = MACHO_MAGIC + data
            path.write_bytes(data)
            if POSIX:
                path.chmod(0o755 if executable else 0o644)
            self.manifest[rel] = {"sha256": _sha(data), "size": len(data), "exec": executable}
        self.write_manifest()
        self.defaults()

    def write_manifest(self):
        (self.audio / "manifest.json").write_text(json.dumps({"version": 1, "files": self.manifest}), encoding="utf-8")

    def defaults(self):
        self.out = {
            "--version-sidecar": (0, json.dumps({"name": "docxdodyr-audio", "version": "1.0.0", "protocol": 1}), ""),
            "-version": (0, "ffmpeg version 7.1.6", ""),
            "-L": (0, "GNU Lesser General Public License version 2.1 or later", ""),
            "-buildconf": (0, "configuration:\n  --disable-gpl\n  --disable-nonfree", ""),
            "--version-engine": (0, "crispasr 0.8.56", ""),
            "otool-L": (0, "crispasr:\n\t@rpath/libc2pa_c.dylib (compatibility version 0.0.0)\n"
                           "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n", ""),
            "otool-l": (0, "Load command 20\n          cmd LC_RPATH\n      cmdsize 32\n"
                           "         path @loader_path (offset 12)\n", ""),
        }

    def runner(self, args, **kwargs):
        args = [str(a) for a in args]
        self.calls.append((args, kwargs))
        name = Path(args[0]).name.lower()
        if name == "otool":
            key = "otool" + args[1]
        elif name.startswith("docxdodyr-audio"):
            key = "--version-sidecar"
        elif name.startswith("crispasr"):
            key = "--version-engine"
            build = Path(args[0]).parent.name
            key = ("--version-engine", build) if ("--version-engine", build) in self.out else key
        else:
            key = args[1]
        code, out, err = self.out[key]
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    def list_imports(self, path):
        rel = Path(path).relative_to(self.audio).as_posix()
        return self.imports.get(rel, ["KERNEL32.dll"])

    def check(self, **kwargs):
        kwargs.setdefault("machine", "arm64" if not self.windows else "AMD64")
        return verifier.verify_audio(self.root, platform_name=self.platform, runner=self.runner,
                                     list_imports=self.list_imports, **kwargs)


@pytest.fixture
def mac(tmp_path):
    return World(tmp_path, "darwin")


@pytest.fixture
def win(tmp_path):
    return World(tmp_path, "win32", builds=("crispasr", "crispasr-legacy"))


def test_a_complete_macos_tree_passes(mac):
    report = mac.check()
    assert report["status"] == "pass"
    assert [Path(c[0][0]).name for c in mac.calls if Path(c[0][0]).name != "otool"] == [
        "docxdodyr-audio", "ffmpeg", "ffmpeg", "ffmpeg", "crispasr"]


def test_a_complete_windows_tree_passes_and_runs_with_a_trimmed_path(win, monkeypatch):
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    report = win.check()
    assert report["status"] == "pass"
    engines = [c for c in win.calls if Path(c[0][0]).name.lower().startswith("crispasr")]
    assert len(engines) == 2 * 2  # plain and with the trimmed PATH, for both builds
    trimmed = [c for c in engines if c[1].get("env", {}).get("PATH", "").lower().endswith("system32")]
    assert len(trimmed) == 2
    assert all(";" not in c[1]["env"]["PATH"] for c in trimmed)


def test_a_missing_manifest_fails(mac):
    (mac.audio / "manifest.json").unlink()
    with pytest.raises(RuntimeError, match="manifest.json"):
        mac.check()


def test_a_missing_audio_directory_fails(tmp_path):
    (tmp_path / "Fake.app" / "Contents" / "Resources").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="audio"):
        verifier.verify_audio(tmp_path / "Fake.app", platform_name="darwin")


def test_empty_licenses_fail(mac):
    for path in (mac.audio / "licenses").iterdir():
        path.unlink()
        del mac.manifest["licenses/" + path.name]
    mac.write_manifest()
    with pytest.raises(RuntimeError, match="licenses"):
        mac.check()


def test_a_changed_file_fails(mac):
    model = f"models/{MODELS[0]}"
    (mac.audio / model).write_bytes(b"x" * len(b"model-" + MODELS[0].encode()))
    with pytest.raises(RuntimeError, match="SHA-256"):
        mac.check()


def test_macos_binaries_are_compared_by_hash(mac):
    # The manifest is rewritten after signing, so a Mach-O file that differs from it is an error.
    path = mac.audio / "bin" / "ffmpeg"
    path.write_bytes(path.read_bytes() + b"\x00signature")
    with pytest.raises(RuntimeError, match="size|SHA-256"):
        mac.check()


def test_macos_same_size_binary_with_other_content_fails(mac):
    path = mac.audio / "bin" / "crispasr" / "libc2pa_c.dylib"
    data = path.read_bytes()
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(RuntimeError, match="SHA-256"):
        mac.check()


def test_macos_binaries_resigned_and_recorded_pass(mac):
    # What the build does: sign (bytes change), then refresh the manifest.
    for rel in ("bin/ffmpeg", "bin/crispasr/crispasr", "bin/crispasr/libc2pa_c.dylib"):
        path = mac.audio / rel
        path.write_bytes(path.read_bytes() + b"\x00signature")
    stage.refresh_manifest_after_signing(mac.audio)
    assert mac.check()["status"] == "pass"


def test_windows_binaries_are_compared_by_hash(win):
    (win.audio / "bin" / "docxdodyr-audio.exe").write_bytes(b"patched")
    with pytest.raises(RuntimeError, match="size|SHA-256"):
        win.check()


def test_a_wrong_size_fails(mac):
    mac.manifest[f"models/{MODELS[0]}"]["size"] += 1
    mac.write_manifest()
    with pytest.raises(RuntimeError, match="size"):
        mac.check()


@pytest.mark.skipif(not POSIX, reason="exec bits exist on POSIX only")
def test_a_lost_exec_bit_fails(mac):
    (mac.audio / "bin" / "ffmpeg").chmod(0o644)
    with pytest.raises(RuntimeError, match="executable"):
        mac.check()


def test_a_listed_file_that_is_missing_fails(mac):
    (mac.audio / "bin" / "ffmpeg").unlink()
    with pytest.raises(RuntimeError, match="ffmpeg"):
        mac.check()


def test_a_model_twice_in_the_application_fails(mac):
    copy = mac.root / "Contents" / "Frameworks" / "extra"
    copy.mkdir(parents=True)
    (copy / MODELS[0]).write_bytes(b"duplicate")
    with pytest.raises(RuntimeError, match="model"):
        mac.check()


def test_a_missing_model_fails(mac):
    (mac.audio / "models" / MODELS[1]).unlink()
    del mac.manifest["models/" + MODELS[1]]
    mac.write_manifest()
    with pytest.raises(RuntimeError, match="model"):
        mac.check()


def test_a_symlinked_audio_directory_is_not_counted_twice(mac):
    frameworks = mac.root / "Contents" / "Frameworks"
    frameworks.mkdir(parents=True)
    try:
        (frameworks / "audio").symlink_to(mac.audio, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    assert mac.check()["status"] == "pass"


def test_the_c2pa_library_outside_the_engine_folder_fails(mac):
    stray = mac.root / "Contents" / "Frameworks"
    stray.mkdir(parents=True)
    (stray / "libc2pa_c.dylib").write_bytes(b"copied by PyInstaller")
    with pytest.raises(RuntimeError, match="libc2pa_c"):
        mac.check()


def test_a_rewritten_load_path_fails(mac):
    mac.out["otool-L"] = (0, "crispasr:\n\t@loader_path/../Frameworks/libc2pa_c.dylib (compat 1.0)\n", "")
    with pytest.raises(RuntimeError, match="@rpath"):
        mac.check()


def test_a_missing_rpath_entry_fails(mac):
    mac.out["otool-l"] = (0, "Load command 1\n cmd LC_LOAD_DYLIB\n", "")
    with pytest.raises(RuntimeError, match="LC_RPATH"):
        mac.check()


def test_the_sidecar_protocol_is_checked(mac):
    mac.out["--version-sidecar"] = (0, json.dumps({"protocol": 2}), "")
    with pytest.raises(RuntimeError, match="protocol"):
        mac.check()


def test_a_failing_sidecar_fails(mac):
    mac.out["--version-sidecar"] = (1, "", "boom")
    with pytest.raises(RuntimeError, match="docxdodyr-audio"):
        mac.check()


def test_a_non_lgpl_ffmpeg_fails(mac):
    mac.out["-L"] = (0, "This program is free software; GNU General Public License", "")
    with pytest.raises(RuntimeError, match="LGPL"):
        mac.check()


@pytest.mark.parametrize("flag", ["--enable-gpl", "--enable-nonfree"])
def test_a_gpl_build_configuration_fails(mac, flag):
    mac.out["-buildconf"] = (0, f"configuration:\n  {flag}\n", "")
    with pytest.raises(RuntimeError, match="gpl|nonfree"):
        mac.check()


def test_a_failing_engine_fails(mac):
    mac.out["--version-engine"] = (1, "", "dyld: Library not loaded")
    with pytest.raises(RuntimeError, match="crispasr"):
        mac.check()


def test_the_regular_x86_64_engine_may_refuse_an_old_cpu(tmp_path):
    world = World(tmp_path, "darwin", builds=("crispasr", "crispasr-legacy"))
    world.out[("--version-engine", "crispasr")] = (1, "", "this build was compiled for AVX2 and the CPU lacks it")
    assert world.check(machine="x86_64")["status"] == "pass"


def test_the_legacy_x86_64_engine_must_start(tmp_path):
    world = World(tmp_path, "darwin", builds=("crispasr", "crispasr-legacy"))
    world.out[("--version-engine", "crispasr-legacy")] = (1, "", "this build was compiled for AVX2 and the CPU lacks it")
    with pytest.raises(RuntimeError, match="crispasr-legacy"):
        world.check(machine="x86_64")


def test_the_regular_engine_may_not_fail_for_other_reasons(tmp_path):
    world = World(tmp_path, "darwin", builds=("crispasr", "crispasr-legacy"))
    world.out[("--version-engine", "crispasr")] = (1, "", "dyld: Library not loaded")
    with pytest.raises(RuntimeError, match="crispasr"):
        world.check(machine="x86_64")


def test_arm64_does_not_excuse_a_failing_engine(mac):
    mac.out["--version-engine"] = (1, "", "this build was compiled for AVX2")
    with pytest.raises(RuntimeError, match="crispasr"):
        mac.check()


def test_the_forbidden_engine_in_the_load_commands_fails(mac):
    mac.out["otool-L"] = (0, "crispasr:\n\t@rpath/libc2pa_c.dylib\n\t/opt/lib/lib" + OCR_ENGINE.capitalize() + ".5.dylib\n", "")
    with pytest.raises(RuntimeError, match="forbidden OCR engine"):
        mac.check()


def test_leptonica_in_the_ffmpeg_configuration_fails(mac):
    mac.out["-buildconf"] = (0, "configuration:\n  --disable-gpl --extra-libs=-llept --with-leptonica\n", "")
    with pytest.raises(RuntimeError, match="forbidden OCR engine"):
        mac.check()


def test_the_forbidden_engine_among_the_windows_imports_fails(win):
    win.imports["bin/crispasr/crispasr.exe"].append(f"lib{OCR_ENGINE}-5.dll")
    with pytest.raises(RuntimeError, match="forbidden OCR engine"):
        win.check()


def test_openblas_outside_the_engine_folders_fails(win):
    (win.root / "_internal").mkdir(parents=True, exist_ok=True)
    (win.root / "_internal" / "openblas.dll").write_bytes(b"copied by PyInstaller")
    with pytest.raises(RuntimeError, match="openblas"):
        win.check()


def test_a_missing_redist_dll_fails(win):
    (win.audio / "bin" / "crispasr-legacy" / "msvcp140.dll").unlink()
    del win.manifest["bin/crispasr-legacy/msvcp140.dll"]
    win.write_manifest()
    with pytest.raises(RuntimeError, match="msvcp140"):
        win.check()


@pytest.mark.parametrize("dll", ["VCRUNTIME140.dll", "MSVCP140.dll", "api-ms-win-crt-runtime-l1-1-0.dll"])
def test_a_dynamically_linked_sidecar_fails(win, dll):
    win.imports["bin/docxdodyr-audio.exe"] = ["KERNEL32.dll", dll]
    with pytest.raises(RuntimeError, match="statically"):
        win.check()


def test_missing_dlls_under_a_trimmed_path_fail(win, monkeypatch):
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    original = win.runner

    def run(args, **kwargs):
        if Path(str(args[0])).name.lower().startswith("crispasr") and "env" in kwargs:
            win.calls.append(([str(a) for a in args], kwargs))
            return SimpleNamespace(returncode=BAD_EXIT, stdout="", stderr="")
        return original(args, **kwargs)

    with pytest.raises(RuntimeError, match="0xC0000135"):
        verifier.verify_audio(win.root, platform_name="win32", runner=run, list_imports=win.list_imports,
                              machine="AMD64")


def test_fingerprint_covers_the_audio_files(mac):
    before = verifier.fingerprint(mac.root)
    assert "Contents/Resources/audio/bin/ffmpeg" in before
    (mac.audio / "bin" / "ffmpeg").write_bytes(b"changed")
    assert before != verifier.fingerprint(mac.root)


def test_verify_rejects_a_build_without_audio(tmp_path, monkeypatch):
    app = tmp_path / "Fake.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    monkeypatch.setattr(verifier.sys, "platform", "darwin")
    monkeypatch.setattr(verifier, "verify_macos_arch", lambda root: "arm64")
    monkeypatch.setattr(verifier.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(verifier.subprocess, "run", lambda *a, **k: pytest.fail("the application was started"))
    with pytest.raises(RuntimeError, match="audio"):
        verifier.verify(app)


def test_packaged_smoke_ignores_dev_audio_overrides():
    from scripts.verify_packaged_app import _without_dev_audio_overrides

    env = _without_dev_audio_overrides({
        'PATH': 'x',
        'DOCXDODYR_AUDIO_ASSETS': 'a',
        'DOCXDODYR_AUDIO_SIDECAR': 'b',
        'DOCXDODYR_DATA_DIR': 'c',
    })
    assert env == {'PATH': 'x', 'DOCXDODYR_DATA_DIR': 'c'}


# --- real short task and capabilities of the built application ---------------------------

def test_synthetic_wav_is_one_second_of_mono_pcm16(tmp_path):
    import wave
    path = verifier.synthetic_wav(tmp_path / "in.wav")
    with wave.open(str(path), "rb") as stream:
        assert (stream.getnchannels(), stream.getsampwidth(), stream.getframerate(), stream.getnframes()) == (
            1, 2, 16000, 16000)


class FakeSidecar:
    """Stands in for the application's runner; records the command and writes the prepared WAV."""

    def __init__(self, events=None, write=True, error=None):
        self.events = [{"event": "progress", "percent": 50},
                       {"event": "prepared", "duration_ms": 1000, "decoder": "native"}] if events is None else events
        self.write = write
        self.error = error
        self.command = None

    def __call__(self, command, work, on_event):
        self.command = command
        if self.error:
            raise self.error
        assert Path(command[command.index("--input") + 1]).is_file()
        if self.write:
            Path(work).mkdir(parents=True, exist_ok=True)
            (Path(work) / "audio16k.wav").write_bytes(b"RIFF" + b"\0" * 64)
        for event in self.events:
            on_event(event)
        return self.events[-1] if self.events else None


def test_audio_job_runs_prepare_with_the_bundled_sidecar(mac, tmp_path):
    fake = FakeSidecar()
    report = verifier.verify_audio_job(mac.audio, tmp_path / "job", run=fake)
    assert report["status"] == "pass"
    assert fake.command[0] == str(mac.audio / "bin" / "docxdodyr-audio")
    assert fake.command[1] == "prepare" and "transcribe" not in fake.command
    assert fake.command[fake.command.index("--assets") + 1] == str(mac.audio)


def test_audio_job_uses_the_exe_on_windows(win, tmp_path):
    fake = FakeSidecar()
    verifier.verify_audio_job(win.audio, tmp_path / "job", windows=True, run=fake)
    assert fake.command[0].endswith("docxdodyr-audio.exe")


def test_audio_job_fails_on_a_sidecar_error(mac, tmp_path):
    import audio_sidecar
    error = audio_sidecar.SidecarError("E_ASSETS", "asset checksum mismatch")
    with pytest.raises(RuntimeError, match="E_ASSETS") as caught:
        verifier.verify_audio_job(mac.audio, tmp_path / "job", run=FakeSidecar(error=error))
    assert "checksum" not in str(caught.value)


def test_audio_job_requires_the_prepared_event(mac, tmp_path):
    with pytest.raises(RuntimeError, match="prepared"):
        verifier.verify_audio_job(mac.audio, tmp_path / "job", run=FakeSidecar(events=[{"event": "progress"}]))


def test_audio_job_requires_the_output_wav(mac, tmp_path):
    with pytest.raises(RuntimeError, match="WAV"):
        verifier.verify_audio_job(mac.audio, tmp_path / "job", run=FakeSidecar(write=False))


def test_default_runner_reads_the_events_of_the_process(tmp_path):
    script = tmp_path / "sidecar.py"
    script.write_text("import json\nprint(json.dumps({'event': 'prepared', 'duration_ms': 5}), flush=True)\n",
                      encoding="utf-8")
    events = []
    final = verifier._run_sidecar_like_the_app([sys.executable, str(script)], tmp_path, events.append)
    assert final["event"] == "prepared" and events == [final]


@pytest.mark.parametrize("payload", [
    {"audio_protocol": {"available": True}},
    {"capabilities": {"audio_protocol": {"available": True}}},
])
def test_audio_available_is_accepted(payload):
    verifier.require_audio_available(payload, "--self-test")


@pytest.mark.parametrize("payload", [
    {"audio_protocol": {"available": False, "reason": "assets_mismatch"}},
    {"capabilities": {"audio_protocol": {"available": False, "reason": "sidecar_missing"}}},
    {"capabilities": {}},
    {},
])
def test_audio_unavailable_fails(payload):
    with pytest.raises(RuntimeError, match="audio is not available"):
        verifier.require_audio_available(payload, "--capabilities")


def test_windows_signing_leaves_audio_files_untouched(tmp_path):
    from scripts import build_windows

    internal = tmp_path / "_internal"
    (internal / "audio" / "bin" / "crispasr").mkdir(parents=True)
    (internal / "audio" / "bin" / "crispasr" / "openblas.dll").write_bytes(b"x")
    (internal / "python311.dll").write_bytes(b"x")
    (internal / "mod.pyd").write_bytes(b"x")
    names = sorted(p.name for p in build_windows.signable_libraries(tmp_path))
    assert names == ["mod.pyd", "python311.dll"]


def test_check_redist_rejects_old_msvcp140_pe_version(win, monkeypatch):
    monkeypatch.setattr(
        stage,
        "pe_file_version",
        lambda path: (14, 29, 30157, 0) if path.name.lower() == "msvcp140.dll" else (0, 0, 0, 0),
    )
    with pytest.raises(RuntimeError, match="msvcp140.dll"):
        win.check()


def test_verify_audio_transcribe_accepts_done_and_no_speech_and_rejects_asr_failed(win, tmp_path):
    import audio_sidecar

    def run_ok(command, work, on_event):
        sub = command[1]
        if sub == "prepare":
            ev = {"event": "prepared", "duration_ms": 1000, "decoder": "native"}
            on_event(ev)
            return ev
        ev = {"event": "done", "peak_rss_bytes": 10, "elapsed_ms": 50, "build": "normal"}
        on_event(ev)
        return ev

    assert verifier.verify_audio_transcribe(win.audio, tmp_path / "t1", windows=True, run=run_ok)["outcome"] == "done"

    def run_no_speech(command, work, on_event):
        if command[1] == "prepare":
            return {"event": "prepared", "duration_ms": 1000, "decoder": "native"}
        raise audio_sidecar.SidecarError("E_NO_SPEECH", "no speech detected")

    assert verifier.verify_audio_transcribe(win.audio, tmp_path / "t2", windows=True, run=run_no_speech)["outcome"] == "E_NO_SPEECH"

    def run_crash(command, work, on_event):
        if command[1] == "prepare":
            return {"event": "prepared", "duration_ms": 1000, "decoder": "native"}
        raise audio_sidecar.SidecarError("E_ASR_FAILED", "crispasr failed", reason="access_violation")

    with pytest.raises(RuntimeError, match="E_ASR_FAILED"):
        verifier.verify_audio_transcribe(win.audio, tmp_path / "t3", windows=True, run=run_crash)


def test_verify_audio_engines_model_smoke_catches_runtime_crash(win, tmp_path):
    calls = []

    def runner_ok(args, **kwargs):
        calls.append([str(a) for a in args])
        return SimpleNamespace(returncode=0, stdout="", stderr="crispasr: warning: no speech detected")

    report = verifier.verify_audio_engines_model_smoke(win.audio, tmp_path / "e1", windows=True, machine="AMD64", runner=runner_ok)
    assert report["status"] == "pass"
    assert len(calls) == 2

    def runner_crash(args, **kwargs):
        return SimpleNamespace(returncode=-1073741819, stdout="", stderr="auto-detected backend")

    with pytest.raises(RuntimeError, match="0xC0000005"):
        verifier.verify_audio_engines_model_smoke(win.audio, tmp_path / "e2", windows=True, machine="AMD64", runner=runner_crash)
