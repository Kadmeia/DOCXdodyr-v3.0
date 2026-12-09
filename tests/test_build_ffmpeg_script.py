"""scripts/build_ffmpeg.sh: pinned source, exact configuration, skip logic (no real build)."""
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from scripts import stage_audio_assets

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_ffmpeg.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="POSIX bash is required")
TARGETS = ("macos-arm64", "macos-x86_64", "windows-x64")
COMMON = (
    "--disable-gpl --disable-nonfree --disable-network --disable-autodetect --disable-doc "
    "--disable-everything --disable-programs --enable-ffmpeg "
    "--disable-avdevice --disable-swscale --disable-postproc --enable-swresample "
    "--enable-protocol=file,pipe "
    "--enable-demuxer=mov,matroska,avi,mpegts,ogg,wav,mp3,flac,aac,asf,amr "
    "--enable-decoder=aac,aac_fixed,mp3,mp3float,opus,vorbis,flac,alac,ac3,eac3,wmav1,wmav2,amrnb,amrwb,"
    "pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,pcm_s16be,pcm_alaw,pcm_mulaw "
    "--enable-parser=aac,mpegaudio,ac3,opus,vorbis,flac "
    "--enable-encoder=pcm_s16le --enable-muxer=wav --enable-filter=aresample,aformat,anull"
)


def run(*args, cwd=None, env=None):
    return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True, cwd=cwd, env=env, check=False)


def plan(target):
    result = run("--target", target, "--dry-run")
    assert result.returncode == 0, result.stderr
    lines = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    configure = lines["configure"].replace(" --disable-x86asm", "")
    return configure, lines["build key"]


def test_script_parses():
    result = subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_version_and_hash_are_pinned():
    text = SCRIPT.read_text(encoding="utf-8")
    version = re.search(r"^FFMPEG_VERSION=(\S+)$", text, re.MULTILINE).group(1)
    digest = re.search(r"^FFMPEG_SHA256=([0-9a-f]{64})$", text, re.MULTILINE).group(1)
    assert re.fullmatch(r"7\.1\.\d+", version)
    assert version == stage_audio_assets.FFMPEG_VERSION
    assert digest == "d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f"


@pytest.mark.parametrize("target", TARGETS)
def test_configure_line_is_exact(target):
    configure, _ = plan(target)
    assert configure.startswith(COMMON)
    assert "--enable-gpl" not in configure and "--enable-nonfree" not in configure
    tail = configure[len(COMMON):].strip()
    if target.startswith("macos"):
        assert tail == "--extra-cflags=-mmacosx-version-min=14.0 --extra-ldflags=-mmacosx-version-min=14.0"
    else:
        assert tail == ("--enable-cross-compile --target-os=mingw32 --arch=x86_64 "
                        "--cross-prefix=x86_64-w64-mingw32- --extra-ldflags=-static")


def test_build_keys_differ_by_target():
    assert len({plan(target)[1] for target in TARGETS}) == 3


def test_bad_options_are_refused():
    assert run().returncode != 0
    assert run("--target", "linux-x64", "--dry-run").returncode != 0
    assert run("--target", "macos-arm64", "--bogus").returncode != 0


def test_dry_run_touches_nothing(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run("--target", "macos-arm64", "--dry-run", "--out", str(empty / "out"), cwd=empty)
    assert result.returncode == 0 and list(empty.iterdir()) == []


def test_source_with_wrong_hash_is_refused(tmp_path):
    bogus = tmp_path / "ffmpeg-7.1.6.tar.xz"
    bogus.write_bytes(b"not the pinned source")
    result = run("--target", "macos-arm64", "--out", str(tmp_path / "out"), "--source-archive", str(bogus))
    assert result.returncode != 0 and "SHA-256" in result.stderr
    assert bogus.exists()
    assert not (tmp_path / "out" / "macos-arm64" / "ffmpeg").exists()


def test_downloaded_source_with_wrong_hash_is_deleted(tmp_path):
    served = tmp_path / "served"
    served.mkdir()
    (served / "ffmpeg-7.1.6.tar.xz").write_bytes(b"tampered download")
    work = tmp_path / "work"
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "FFMPEG_BASE_URL": served.as_uri()}
    result = run("--target", "macos-arm64", "--out", str(tmp_path / "out"), "--work", str(work), env=env)
    assert result.returncode != 0 and "SHA-256" in result.stderr
    assert list(work.glob("ffmpeg-*")) == []


def stamp(binary_dir, key, binary_bytes=b"ffmpeg"):
    binary_dir.mkdir(parents=True)
    (binary_dir / "ffmpeg").write_bytes(binary_bytes)
    (binary_dir / "build.sha256").write_text(f"{key}\n{hashlib.sha256(binary_bytes).hexdigest()}\n", encoding="utf-8")


def test_up_to_date_build_is_skipped(tmp_path):
    _, key = plan("macos-arm64")
    stamp(tmp_path / "out" / "macos-arm64", key)
    missing = tmp_path / "missing.tar.xz"
    result = run("--target", "macos-arm64", "--out", str(tmp_path / "out"), "--source-archive", str(missing))
    assert result.returncode == 0 and "up to date" in result.stdout


def test_changed_binary_or_key_is_not_skipped(tmp_path):
    _, key = plan("macos-arm64")
    missing = tmp_path / "missing.tar.xz"
    stamp(tmp_path / "a" / "macos-arm64", key)
    (tmp_path / "a" / "macos-arm64" / "ffmpeg").write_bytes(b"replaced")
    stamp(tmp_path / "b" / "macos-arm64", "0" * 64)
    for out in ("a", "b"):
        result = run("--target", "macos-arm64", "--out", str(tmp_path / out), "--source-archive", str(missing))
        assert result.returncode != 0 and "up to date" not in result.stdout
