from pathlib import Path
import subprocess
import sys

import pytest

from scripts import check_public_tree, check_sidecar_deps, generate_rust_notices

ROOT = Path(__file__).resolve().parents[1]


def write_crate(root, lock_names=(), manifest_extra=""):
    (root / "Cargo.toml").write_text(
        '[package]\nname = "x"\nversion = "1.0.0"\nedition = "2021"\n\n'
        "[dependencies]\n" + manifest_extra,
        encoding="utf-8",
    )
    lock = "version = 4\n\n"
    for name in ("x", *lock_names):
        lock += f'[[package]]\nname = "{name}"\nversion = "1.0.0"\n\n'
    (root / "Cargo.lock").write_text(lock, encoding="utf-8")
    return root


def test_clean_crate_passes(tmp_path):
    write_crate(tmp_path, ["serde_json", "itoa"])
    assert check_sidecar_deps.check(tmp_path) == []


@pytest.mark.parametrize("name", ["reqwest", "hyper", "ureq", "curl", "rustls", "openssl-sys", "tokio"])
def test_network_crate_in_lock_is_rejected(tmp_path, name):
    write_crate(tmp_path, ["serde_json", name])
    problems = check_sidecar_deps.check(tmp_path)
    assert any(name in problem for problem in problems)


def test_winsock_feature_is_rejected(tmp_path):
    write_crate(
        tmp_path,
        ["windows-sys"],
        'windows-sys = { version = "0.61", features = ["Win32_Foundation", "Win32_Networking_WinSock"] }\n',
    )
    problems = check_sidecar_deps.check(tmp_path)
    assert any("Win32_Networking_WinSock" in problem for problem in problems)


def test_target_specific_winsock_feature_is_rejected(tmp_path):
    write_crate(
        tmp_path,
        ["windows-sys"],
        '\n[target.\'cfg(windows)\'.dependencies]\nwindows-sys = { version = "0.61", features = ["Win32_Networking_WinSock"] }\n',
    )
    assert check_sidecar_deps.check(tmp_path)


def test_real_sidecar_is_clean():
    assert check_sidecar_deps.check(ROOT / "audio_sidecar") == []


def test_script_exit_code(tmp_path):
    write_crate(tmp_path, ["reqwest"])
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_sidecar_deps.py"), "--root", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "reqwest" in result.stdout


def test_notices_render_is_deterministic_and_sorted():
    metadata = {
        "packages": [
            {"name": "b-crate", "version": "2.0.0", "license": "MIT", "repository": "https://example.org/b", "source": "registry+x"},
            {"name": "a-crate", "version": "1.0.0", "license": "MIT OR Apache-2.0", "repository": None, "source": "registry+x"},
            {"name": "own", "version": "1.0.0", "license": None, "repository": None, "source": None},
        ]
    }
    first = generate_rust_notices.render(metadata)
    assert first == generate_rust_notices.render(metadata)
    assert first.index("a-crate") < first.index("b-crate")
    assert "own" not in first.split("| ---")[1]
    assert "MIT OR Apache-2.0" in first


def test_notices_unknown_license_is_marked():
    metadata = {"packages": [{"name": "z", "version": "1", "license": None, "repository": None, "source": "registry+x"}]}
    assert "не указана" in generate_rust_notices.render(metadata)


def test_committed_notices_have_no_personal_paths():
    text = (ROOT / "audio_sidecar" / "licenses" / "RUST_CRATES.md").read_text(encoding="utf-8")
    assert "/Users/" not in text and "/home/" not in text
    assert "serde_json" in text


def test_public_tree_flags_media_outside_fixtures(tmp_path, monkeypatch):
    monkeypatch.setattr(check_public_tree, "ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "x.wav").write_bytes(b"RIFF")
    assert "media present: x.wav" in check_public_tree.check()


def test_public_tree_allows_small_media_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(check_public_tree, "ROOT", tmp_path)
    media = tmp_path / "tests" / "fixtures" / "audio" / "media"
    media.mkdir(parents=True)
    (media / "tone.wav").write_bytes(b"RIFF")
    assert check_public_tree.check() == []


def test_public_tree_flags_large_media_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(check_public_tree, "ROOT", tmp_path)
    media = tmp_path / "tests" / "fixtures" / "audio" / "media"
    media.mkdir(parents=True)
    (media / "big.flac").write_bytes(b"\0" * (256 * 1024 + 1))
    assert any(p.startswith("media present") for p in check_public_tree.check())


def test_public_tree_media_extension_is_case_insensitive(tmp_path, monkeypatch):
    monkeypatch.setattr(check_public_tree, "ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "Запись.MP3").write_bytes(b"ID3")
    assert any(p.startswith("media present") for p in check_public_tree.check())


def test_audio_live_marker_registered():
    text = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "audio_live" in text


def test_gitignore_covers_audio_artifacts():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for item in ("audio_sidecar/target/", "*.gguf", "*.audio.json", "*.wav", "*.mp4", "!tests/fixtures/audio/media/**"):
        assert item in text


def test_ci_has_rust_step_between_tree_check_and_pytest():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    tree = text.index("Check public source tree")
    rust = text.index("name: Rust audio sidecar")
    pytest_step = text.index("Run offline pytest suite")
    assert tree < rust < pytest_step
    for command in ("cargo fmt --check", "-- -D warnings", "cargo test --locked --no-fail-fast --features test-helpers",
                    "check_sidecar_deps.py", "generate_rust_notices.py --check", "DOCXDODYR_AUDIO_SIDECAR"):
        assert command in text


def test_windows_sidecar_links_the_crt_statically():
    text = (ROOT / "audio_sidecar" / ".cargo" / "config.toml").read_text(encoding="utf-8")
    assert "[target.x86_64-pc-windows-msvc]" in text
    assert '"target-feature=+crt-static"' in text
