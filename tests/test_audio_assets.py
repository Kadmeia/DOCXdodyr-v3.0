"""Fetching and staging of the audio assets; the network is replaced by in-memory files."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import zipfile

import pytest

from scripts import check_public_tree, fetch_audio_assets as fetch, stage_audio_assets as stage

ROOT = Path(__file__).resolve().parents[1]
MAC_FILES = {"crispasr": b"mac-bin", "libc2pa_c.dylib": b"mac-lib", "crispasr-quantize": b"skip-me",
             "LICENSE": b"MIT text", "THIRD_PARTY_NOTICES.txt": b"notices"}
WIN_FILES = {"crispasr.exe": b"win-bin", "openblas.dll": b"win-blas", "crispasr-quantize.exe": b"skip-me",
             "LICENSE": b"MIT text", "THIRD_PARTY_NOTICES.txt": b"notices"}
WIN_LEGACY_FILES = {k: v + b"-legacy" for k, v in WIN_FILES.items() if k != "openblas.dll"}
MODEL_DATA = {
    "gigaam-v4-e2e-rnnt-q8_0.gguf": b"giga" * 10,
    "Nemotron-3-Diarization.q8_0.gguf": b"nemo" * 7,
    "ggml-silero-v6.2.0.bin": b"vad" * 5,
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tar_bytes(top, files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def zip_bytes(top, files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(f"{top}/{name}", data)
    return buffer.getvalue()


def archive_entry(key, data, kind, files):
    suffix = ".tar.gz" if kind == "tar.gz" else ".zip"
    name = f"crispasr-{key}{suffix}"
    wanted = tuple(sorted(n for n in files if n != "crispasr-quantize" and n != "crispasr-quantize.exe"))
    return fetch.Archive(key=key, name=name, url=f"https://example.invalid/{name}", sha256=sha(data),
                         size=len(data), kind=kind, files=wanted,
                         optional=tuple(n for n in wanted if n == "openblas.dll"))


@pytest.fixture
def world():
    blobs = {
        "macos-arm64": tar_bytes("crispasr-macos-arm64", MAC_FILES),
        "macos-x86_64": tar_bytes("crispasr-macos-x86_64", MAC_FILES),
        "macos-x86_64-legacy": tar_bytes("crispasr-macos-x86_64-legacy", {**MAC_FILES, "crispasr": b"mac-legacy"}),
        "windows-x64": zip_bytes("crispasr-windows-x64", WIN_FILES),
        "windows-x64-legacy": zip_bytes("crispasr-windows-x64-legacy", WIN_LEGACY_FILES),
    }
    layout = {"macos-arm64": ("tar.gz", MAC_FILES), "macos-x86_64": ("tar.gz", MAC_FILES),
              "macos-x86_64-legacy": ("tar.gz", MAC_FILES), "windows-x64": ("zip", WIN_FILES),
              "windows-x64-legacy": ("zip", WIN_LEGACY_FILES)}
    archives = {key: archive_entry(key, blobs[key], kind, files) for key, (kind, files) in layout.items()}
    models = {name: fetch.Model(name=name, url=f"https://example.invalid/models/{name}",
                                sha256=sha(data), size=len(data)) for name, data in MODEL_DATA.items()}
    served = {a.url: blobs[key] for key, a in archives.items()}
    served.update({m.url: MODEL_DATA[m.name] for m in models.values()})
    calls = []

    def opener(url, timeout=None):
        calls.append(url)
        return io.BytesIO(served[url])

    return type("World", (), {"archives": archives, "models": models, "served": served,
                              "calls": calls, "opener": staticmethod(opener)})


def run_fetch(world, cache, target):
    return fetch.fetch(target, cache, opener=world.opener, archives=world.archives, models=world.models)


def test_models_are_pinned_to_revisions_and_sizes():
    assert sum(m.size for m in fetch.MODELS.values()) == 371_131_946
    assert set(fetch.MODELS) == {"gigaam-v4-e2e-rnnt-q8_0.gguf", "Nemotron-3-Diarization.q8_0.gguf",
                                 "ggml-silero-v6.2.0.bin"}
    revisions = {"gigaam-v4-e2e-rnnt-q8_0.gguf": "e871032515f71694ac45ee2cc9e1790ec58a718f",
                 "Nemotron-3-Diarization.q8_0.gguf": "52a432672732425e4c19765b9fec9b5810e6f4ba",
                 "ggml-silero-v6.2.0.bin": "9ffd54a1e1ee413ddf265af9913beaf518d1639b"}
    for name, revision in revisions.items():
        model = fetch.MODELS[name]
        assert f"/resolve/{revision}/{name}" in model.url and model.url.startswith("https://huggingface.co/")
        assert len(model.sha256) == 64
    assert fetch.MODELS["ggml-silero-v6.2.0.bin"].sha256 == \
        "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987"


def test_crispasr_archives_are_pinned():
    expected = {
        "macos-arm64": "f3670dd456599896a8ac38408f631c9e3b19d13ba4e9766b7d2ad65012d1b4da",
        "macos-x86_64": "31fa49a0380bf919d5fb3ed216a7c0285ee2dd9d8936e4d98bea60888b54b377",
        "macos-x86_64-legacy": "3b2c14ce1c9cd85ac25106b0dbea2b7aafbed8001ffb35c0718151d3a18003d8",
        "windows-x64": "a32576b7985dd98b6c05b815dc8e4976c8254393bd25c26c3954228e8042432f",
        "windows-x64-legacy": "9fbc77f0aead2087fc23d07f95aa4ad170b99f4936622dd83f59b5bdce244285",
    }
    assert {key: a.sha256 for key, a in fetch.ARCHIVES.items()} == expected
    for archive in fetch.ARCHIVES.values():
        assert "/releases/download/v0.8.56/" in archive.url and archive.size > 1_000_000
        assert "crispasr-quantize" not in " ".join(archive.files)


def test_legacy_build_only_on_x86_64_targets():
    assert set(fetch.TARGET_BUILDS["macos-arm64"]) == {"crispasr"}
    for target in ("macos-x86_64", "windows-x64"):
        assert set(fetch.TARGET_BUILDS[target]) == {"crispasr", "crispasr-legacy"}
    assert fetch.TARGET_BUILDS["linux-x64"] == {}


def test_fetch_extracts_only_needed_files_and_removes_archives(world, tmp_path):
    cache = tmp_path / "cache"
    run_fetch(world, cache, "windows-x64")
    main = fetch.crispasr_dir(cache, "windows-x64")
    assert sorted(p.name for p in main.iterdir() if p.name != ".source.json") == \
        ["LICENSE", "THIRD_PARTY_NOTICES.txt", "crispasr.exe", "openblas.dll"]
    legacy = fetch.crispasr_dir(cache, "windows-x64-legacy")
    assert not (legacy / "openblas.dll").exists() and (legacy / "crispasr.exe").read_bytes() == b"win-bin-legacy"
    assert not any(p.suffix in {".zip", ".part", ".gz"} for p in cache.rglob("*"))
    for name, data in MODEL_DATA.items():
        assert fetch.model_path(cache, name).read_bytes() == data


def test_tar_archive_is_unpacked_and_removed(world, tmp_path):
    run_fetch(world, tmp_path, "macos-arm64")
    folder = fetch.crispasr_dir(tmp_path, "macos-arm64")
    assert (folder / "crispasr").read_bytes() == b"mac-bin"
    assert not (folder / "crispasr-quantize").exists()
    assert not list(tmp_path.rglob("*.tar.gz"))
    assert not fetch.crispasr_dir(tmp_path, "macos-x86_64").exists()


def test_hash_mismatch_refuses_and_leaves_nothing(world, tmp_path):
    archive = world.archives["macos-arm64"]
    world.served[archive.url] = world.served[archive.url] + b"x"
    with pytest.raises(fetch.AssetError, match="macos-arm64"):
        run_fetch(world, tmp_path, "macos-arm64")
    assert not list((tmp_path / "downloads").glob("*arm64*"))
    assert not fetch.crispasr_dir(tmp_path, "macos-arm64").exists()


def test_model_with_wrong_hash_is_rejected_and_removed(world, tmp_path):
    name = "ggml-silero-v6.2.0.bin"
    world.served[world.models[name].url] = b"v" * len(MODEL_DATA[name])
    with pytest.raises(fetch.AssetError, match=name):
        run_fetch(world, tmp_path, "macos-arm64")
    assert not fetch.model_path(tmp_path, name).exists()
    assert not list((tmp_path / "downloads").glob("*.part"))


def test_wrong_size_is_rejected(world, tmp_path):
    name = "ggml-silero-v6.2.0.bin"
    model = world.models[name]
    world.models[name] = fetch.Model(name=name, url=model.url, sha256=model.sha256, size=model.size + 1)
    with pytest.raises(fetch.AssetError, match=name):
        run_fetch(world, tmp_path, "macos-arm64")
    assert not fetch.model_path(tmp_path, name).exists()


def test_corrupt_cached_model_is_replaced(world, tmp_path):
    run_fetch(world, tmp_path, "macos-arm64")
    target = fetch.model_path(tmp_path, "ggml-silero-v6.2.0.bin")
    target.write_bytes(b"damaged")
    world.calls.clear()
    run_fetch(world, tmp_path, "macos-arm64")
    assert target.read_bytes() == MODEL_DATA["ggml-silero-v6.2.0.bin"]
    assert world.calls == [world.models["ggml-silero-v6.2.0.bin"].url]


def test_second_run_uses_cache_without_network(world, tmp_path):
    run_fetch(world, tmp_path, "macos-x86_64")
    world.calls.clear()
    run_fetch(world, tmp_path, "macos-x86_64")
    assert world.calls == []


def test_damaged_extracted_file_is_fetched_again(world, tmp_path):
    run_fetch(world, tmp_path, "macos-arm64")
    binary = fetch.crispasr_dir(tmp_path, "macos-arm64") / "crispasr"
    binary.write_bytes(b"tampered")
    world.calls.clear()
    run_fetch(world, tmp_path, "macos-arm64")
    assert binary.read_bytes() == b"mac-bin"
    assert world.calls == [world.archives["macos-arm64"].url]


def test_unsafe_archive_members_are_ignored(world, tmp_path):
    members = {f"crispasr-macos-arm64/{name}": data for name, data in MAC_FILES.items()}
    members["../evil"] = b"x"
    members["crispasr-macos-arm64/sub/crispasr"] = b"nested"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    data = buffer.getvalue()
    archive = world.archives["macos-arm64"]
    world.archives["macos-arm64"] = fetch.Archive(**{**archive.__dict__, "sha256": sha(data), "size": len(data)})
    world.served[archive.url] = data
    run_fetch(world, tmp_path, "macos-arm64")
    assert not (tmp_path / "evil").exists() and not (tmp_path.parent / "evil").exists()
    assert (fetch.crispasr_dir(tmp_path, "macos-arm64") / "crispasr").read_bytes() == b"mac-bin"


def test_archive_missing_required_file_is_refused(world, tmp_path):
    files = {k: v for k, v in MAC_FILES.items() if k != "libc2pa_c.dylib"}
    data = tar_bytes("crispasr-macos-arm64", files)
    archive = world.archives["macos-arm64"]
    world.archives["macos-arm64"] = fetch.Archive(**{**archive.__dict__, "sha256": sha(data), "size": len(data)})
    world.served[archive.url] = data
    with pytest.raises(fetch.AssetError, match="libc2pa_c.dylib"):
        run_fetch(world, tmp_path, "macos-arm64")
    assert not fetch.crispasr_dir(tmp_path, "macos-arm64").exists()


def test_unknown_target_is_refused(world, tmp_path):
    with pytest.raises(fetch.AssetError):
        run_fetch(world, tmp_path, "freebsd")


def test_public_tree_stays_clean_after_fetch(world, tmp_path, monkeypatch):
    run_fetch(world, tmp_path / "build-audio-cache", "windows-x64")
    run_fetch(world, tmp_path / "build-audio-cache", "macos-x86_64")
    monkeypatch.setattr(check_public_tree, "ROOT", tmp_path)
    assert check_public_tree.check() == []


# ---------------------------------------------------------------- stage

def fake_tools(tmp_path, windows=False):
    sidecar = tmp_path / "tools" / ("docxdodyr-audio.exe" if windows else "docxdodyr-audio")
    ffmpeg = tmp_path / "tools" / ("ffmpeg.exe" if windows else "ffmpeg")
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_bytes(b"sidecar")
    ffmpeg.write_bytes(b"ffmpeg")
    for path in (sidecar, ffmpeg):
        path.chmod(0o644)
    return sidecar, ffmpeg


def run_stage(world, tmp_path, target, **kwargs):
    cache = tmp_path / "cache"
    run_fetch(world, cache, target)
    sidecar, ffmpeg = fake_tools(tmp_path, windows=target.startswith("windows"))
    return stage.stage(target, sidecar, ffmpeg, cache=cache, out_root=tmp_path / "stage", **kwargs)


def tree(audio):
    return sorted(p.relative_to(audio).as_posix() for p in audio.rglob("*") if p.is_file())


def test_macos_arm64_layout(world, tmp_path):
    audio = run_stage(world, tmp_path, "macos-arm64")
    assert audio == (tmp_path / "stage" / "macos-arm64" / "audio").resolve()
    files = tree(audio)
    for name in ("bin/docxdodyr-audio", "bin/ffmpeg", "bin/crispasr/crispasr", "bin/crispasr/libc2pa_c.dylib",
                 "bin/crispasr/LICENSE", "bin/crispasr/THIRD_PARTY_NOTICES.txt", "manifest.json",
                 "models/gigaam-v4-e2e-rnnt-q8_0.gguf", "models/Nemotron-3-Diarization.q8_0.gguf",
                 "models/ggml-silero-v6.2.0.bin"):
        assert name in files
    assert not any(f.startswith("bin/crispasr-legacy") for f in files)
    assert not any("quantize" in f for f in files)


def test_macos_x86_64_has_legacy_build(world, tmp_path):
    audio = run_stage(world, tmp_path, "macos-x86_64")
    files = tree(audio)
    assert "bin/crispasr-legacy/crispasr" in files and "bin/crispasr-legacy/libc2pa_c.dylib" in files
    assert (audio / "bin/crispasr-legacy/crispasr").read_bytes() == b"mac-legacy"
    assert (audio / "bin/crispasr/crispasr").read_bytes() == b"mac-bin"


def test_windows_layout_and_redist(world, tmp_path):
    redist = tmp_path / "redist"
    redist.mkdir()
    for dll in ("vcruntime140.dll", "msvcp140.dll", "vcomp140.dll", "unrelated.dll"):
        (redist / dll).write_bytes(dll.encode())
    imports = {"crispasr.exe": ["KERNEL32.dll", "VCRUNTIME140.dll", "MSVCP140.dll", "VCOMP140.DLL"],
               "openblas.dll": ["KERNEL32.dll", "VCRUNTIME140.dll"]}
    audio = run_stage(world, tmp_path, "windows-x64", redist_dirs=[redist],
                      list_imports=lambda path: imports.get(Path(path).name, ["KERNEL32.dll"]))
    files = tree(audio)
    for folder in ("bin/crispasr", "bin/crispasr-legacy"):
        assert f"{folder}/crispasr.exe" in files
        assert f"{folder}/vcruntime140.dll" in files and f"{folder}/vcomp140.dll" in files
        assert f"{folder}/msvcp140.dll" in files
        assert f"{folder}/unrelated.dll" not in files
    assert "bin/crispasr/openblas.dll" in files and "bin/crispasr-legacy/openblas.dll" not in files
    assert "bin/docxdodyr-audio.exe" in files and "bin/ffmpeg.exe" in files


def test_windows_without_redist_is_refused(world, tmp_path):
    with pytest.raises(fetch.AssetError, match="(?i)redist"):
        run_stage(world, tmp_path, "windows-x64", redist_dirs=[], list_imports=lambda path: ["VCRUNTIME140.dll"])


def test_exec_bits_and_manifest(world, tmp_path):
    audio = run_stage(world, tmp_path, "macos-x86_64")
    manifest = json.loads((audio / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1 and manifest["crispasr"] == "0.8.56"
    assert manifest["ffmpeg"] == stage.FFMPEG_VERSION and manifest["sidecar"] == "1.0.0"
    files = manifest["files"]
    assert "manifest.json" not in files
    assert sorted(files) == [p for p in tree(audio) if p != "manifest.json"]
    for relative, entry in files.items():
        path = audio / relative
        assert entry["sha256"] == sha(path.read_bytes()) and entry["size"] == path.stat().st_size
        if os.name == "posix":  # exec bits exist on POSIX only
            assert entry["exec"] == bool(path.stat().st_mode & stat.S_IXUSR)
    for relative in ("bin/docxdodyr-audio", "bin/ffmpeg", "bin/crispasr/crispasr", "bin/crispasr-legacy/crispasr"):
        assert files[relative]["exec"] is True
        if os.name == "posix":
            assert (audio / relative).stat().st_mode & 0o777 == 0o755
    assert files["models/ggml-silero-v6.2.0.bin"]["exec"] is False
    assert files["bin/crispasr/LICENSE"]["exec"] is False


def test_stage_dir_is_recreated(world, tmp_path):
    audio = run_stage(world, tmp_path, "macos-arm64")
    (audio / "stale.txt").write_text("old", encoding="utf-8")
    audio = run_stage(world, tmp_path, "macos-arm64")
    assert not (audio / "stale.txt").exists()


def test_licenses_are_staged(world, tmp_path):
    audio = run_stage(world, tmp_path, "macos-arm64")
    licenses = {p.name for p in (audio / "licenses").iterdir()}
    for name in ("OpenMDW-1.1.txt", "LGPL-2.1.txt", "MPL-2.0.txt", "GigaAM-MIT.txt", "Silero-VAD-MIT.txt",
                 "RUST_CRATES.md", "CrispASR-LICENSE.txt", "CrispASR-THIRD_PARTY_NOTICES.txt"):
        assert name in licenses
    assert (audio / "licenses" / "CrispASR-LICENSE.txt").read_bytes() == b"MIT text"


def test_stage_without_fetched_files_is_refused(world, tmp_path):
    sidecar, ffmpeg = fake_tools(tmp_path)
    with pytest.raises(fetch.AssetError):
        stage.stage("macos-arm64", sidecar, ffmpeg, cache=tmp_path / "empty", out_root=tmp_path / "stage")


def test_stage_missing_sidecar_is_refused(world, tmp_path):
    cache = tmp_path / "cache"
    run_fetch(world, cache, "macos-arm64")
    with pytest.raises(fetch.AssetError, match="docxdodyr-audio"):
        stage.stage("macos-arm64", tmp_path / "nope" / "docxdodyr-audio", tmp_path / "nope" / "ffmpeg",
                    cache=cache, out_root=tmp_path / "stage")


def test_repository_license_texts_are_real():
    folder = ROOT / "audio_sidecar" / "licenses"
    expected = {
        "OpenMDW-1.1.txt": "OpenMDW License Agreement, version 1.1",
        "LGPL-2.1.txt": "GNU LESSER GENERAL PUBLIC LICENSE",
        "MPL-2.0.txt": "Mozilla Public License Version 2.0",
        "GigaAM-MIT.txt": "Permission is hereby granted, free of charge",
        "Silero-VAD-MIT.txt": "Permission is hereby granted, free of charge",
    }
    for name, marker in expected.items():
        text = (folder / name).read_text(encoding="utf-8")
        assert marker in text and len(text) > 500


def test_windows_redist_picks_newest_version_across_dirs(world, tmp_path, monkeypatch):
    old_dir = tmp_path / "MSVC" / "14.29.30133" / "x64" / "Microsoft.VC142.CRT"
    new_dir = tmp_path / "MSVC" / "14.42.34433" / "x64" / "Microsoft.VC143.CRT"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    for dll in ("vcruntime140.dll", "msvcp140.dll", "vcomp140.dll"):
        (old_dir / dll).write_bytes(b"old-" + dll.encode())
        (new_dir / dll).write_bytes(b"new-" + dll.encode())
    monkeypatch.setattr(
        stage,
        "pe_file_version",
        lambda path: (14, 29, 30157, 0) if "14.29" in str(path) else (14, 42, 34438, 0),
    )
    imports = {"crispasr.exe": ["KERNEL32.dll", "VCRUNTIME140.dll", "MSVCP140.dll", "VCOMP140.dll"]}
    # Pass old_dir first — staging must still pick new_dir!
    audio = run_stage(
        world,
        tmp_path,
        "windows-x64",
        redist_dirs=[old_dir, new_dir],
        list_imports=lambda path: imports.get(Path(path).name, ["KERNEL32.dll"]),
    )
    for folder in ("bin/crispasr", "bin/crispasr-legacy"):
        assert (audio / folder / "msvcp140.dll").read_bytes() == b"new-msvcp140.dll"
        assert (audio / folder / "vcruntime140.dll").read_bytes() == b"new-vcruntime140.dll"


def test_windows_redist_rejects_old_msvcp140(world, tmp_path, monkeypatch):
    old_dir = tmp_path / "MSVC" / "14.29.30133" / "x64" / "Microsoft.VC142.CRT"
    old_dir.mkdir(parents=True)
    (old_dir / "msvcp140.dll").write_bytes(b"old-msvcp140")
    monkeypatch.setattr(stage, "pe_file_version", lambda path: (14, 29, 30157, 0))
    with pytest.raises(fetch.AssetError, match="msvcp140.dll"):
        run_stage(
            world,
            tmp_path,
            "windows-x64",
            redist_dirs=[old_dir],
            list_imports=lambda path: ["MSVCP140.dll"],
        )
