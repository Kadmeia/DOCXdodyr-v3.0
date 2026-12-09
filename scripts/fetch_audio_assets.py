"""Download the audio assets bundled with the release, pinned and verified.

CrispASR archives and speech models are build inputs only and are never committed.
Everything is cached under ``build-audio-cache``: models in ``downloads/``, the files
taken out of each CrispASR archive in ``crispasr/<key>/``. An archive is deleted after it
has been unpacked, so the cache holds no ``.zip`` or ``.tar.gz``.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import time
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE = ROOT / 'build-audio-cache'
CRISPASR_VERSION = '0.8.56'
CRISPASR_URL = f'https://github.com/CrispStrobe/CrispASR/releases/download/v{CRISPASR_VERSION}/'
MARKER = '.source.json'
ATTEMPTS = 3


class AssetError(RuntimeError):
    """An asset could not be obtained or does not match its pinned content."""


@dataclass(frozen=True)
class Archive:
    key: str
    name: str
    url: str
    sha256: str
    size: int
    kind: str  # 'tar.gz' or 'zip'
    files: tuple  # file names taken from the archive
    optional: tuple = ()  # members of ``files`` that may be absent


@dataclass(frozen=True)
class Model:
    name: str
    url: str
    sha256: str
    size: int


_MAC_FILES = ('crispasr', 'libc2pa_c.dylib', 'LICENSE', 'THIRD_PARTY_NOTICES.txt')
_WIN_FILES = ('crispasr.exe', 'openblas.dll', 'LICENSE', 'THIRD_PARTY_NOTICES.txt')


def _archive(key, name, sha256, size, kind, files, optional=()):
    return Archive(key, name, CRISPASR_URL + name, sha256, size, kind, files, optional)


# ``crispasr-quantize`` is never taken: the distribution does not need it.
ARCHIVES = {a.key: a for a in (
    _archive('macos-arm64', 'crispasr-macos-arm64.tar.gz',
             'f3670dd456599896a8ac38408f631c9e3b19d13ba4e9766b7d2ad65012d1b4da', 19206401, 'tar.gz', _MAC_FILES),
    _archive('macos-x86_64', 'crispasr-macos-x86_64.tar.gz',
             '31fa49a0380bf919d5fb3ed216a7c0285ee2dd9d8936e4d98bea60888b54b377', 19777737, 'tar.gz', _MAC_FILES),
    _archive('macos-x86_64-legacy', 'crispasr-macos-x86_64-cpu-legacy.tar.gz',
             '3b2c14ce1c9cd85ac25106b0dbea2b7aafbed8001ffb35c0718151d3a18003d8', 19589960, 'tar.gz', _MAC_FILES),
    _archive('windows-x64', 'crispasr-windows-x86_64-cpu.zip',
             'a32576b7985dd98b6c05b815dc8e4976c8254393bd25c26c3954228e8042432f', 9789366, 'zip', _WIN_FILES),
    # The legacy Windows build has no openblas.dll.
    _archive('windows-x64-legacy', 'crispasr-windows-x86_64-cpu-legacy.zip',
             '9fbc77f0aead2087fc23d07f95aa4ad170b99f4936622dd83f59b5bdce244285', 9201955, 'zip', _WIN_FILES,
             optional=('openblas.dll',)),
)}

_HF = 'https://huggingface.co/'
MODELS = {m.name: m for m in (
    Model('gigaam-v4-e2e-rnnt-q8_0.gguf',
          _HF + 'cstr/gigaam-v4-GGUF/resolve/e871032515f71694ac45ee2cc9e1790ec58a718f/gigaam-v4-e2e-rnnt-q8_0.gguf',
          '9347ba5afa046e1080f8bed334ac11a5bc1283bfcba81fe4b3cfe79cff59623a', 263234720),
    Model('Nemotron-3-Diarization.q8_0.gguf',
          _HF + 'nvidia/Nemotron-3-Diarization/resolve/52a432672732425e4c19765b9fec9b5810e6f4ba/'
                'Nemotron-3-Diarization.q8_0.gguf',
          '08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1', 107012128),
    Model('ggml-silero-v6.2.0.bin',
          _HF + 'ggml-org/whisper-vad/resolve/9ffd54a1e1ee413ddf265af9913beaf518d1639b/ggml-silero-v6.2.0.bin',
          '2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987', 885098),
)}

# target -> {folder under audio/bin: archive key}. The legacy build exists only for x86_64.
TARGET_BUILDS = {
    'macos-arm64': {'crispasr': 'macos-arm64'},
    'macos-x86_64': {'crispasr': 'macos-x86_64', 'crispasr-legacy': 'macos-x86_64-legacy'},
    'windows-x64': {'crispasr': 'windows-x64', 'crispasr-legacy': 'windows-x64-legacy'},
    'linux-x64': {},
}


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def crispasr_dir(cache, key):
    return Path(cache) / 'crispasr' / key


def model_path(cache, name):
    return Path(cache) / 'downloads' / name


def _download(url, target, opener):
    for attempt in range(ATTEMPTS):
        try:
            with opener(url, timeout=120) as response, open(target, 'wb') as stream:
                while chunk := response.read(1 << 20):
                    stream.write(chunk)
            return
        except OSError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(5 * (attempt + 1))


def _download_verified(name, url, sha256, size, target, opener):
    """Download to ``target`` and keep it only when size and SHA-256 match the pin."""
    partial = target.with_name(target.name + '.part')
    try:
        _download(url, partial, opener)
        if partial.stat().st_size != size or _sha256(partial) != sha256:
            raise AssetError(f'Downloaded file does not match its pinned size and SHA-256: {name}')
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def _fetch_model(cache, model, opener):
    target = model_path(cache, model.name)
    if target.is_file():
        if target.stat().st_size == model.size and _sha256(target) == model.sha256:
            return
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    _download_verified(model.name, model.url, model.sha256, model.size, target, opener)


def _extracted_ok(folder, archive):
    """True when ``folder`` holds the files of exactly this archive, unchanged."""
    try:
        marker = json.loads((folder / MARKER).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if marker.get('archive') != archive.sha256:
        return False
    files = marker.get('files')
    if not isinstance(files, dict) or {p.name for p in folder.iterdir()} != set(files) | {MARKER}:
        return False
    return all((folder / name).is_file() and _sha256(folder / name) == digest for name, digest in files.items())


def _members(archive, path):
    """Yield (basename, opener) for regular files directly inside the archive's single top folder."""
    if archive.kind == 'tar.gz':
        with tarfile.open(path, 'r:gz') as bundle:
            for member in bundle.getmembers():
                parts = Path(member.name).parts
                if member.isreg() and len(parts) == 2 and '..' not in parts:
                    yield parts[1], lambda m=member, b=bundle: b.extractfile(m)
    else:
        with zipfile.ZipFile(path) as bundle:
            for info in bundle.infolist():
                parts = Path(info.filename).parts
                if not info.is_dir() and len(parts) == 2 and '..' not in parts and not Path(info.filename).is_absolute():
                    yield parts[1], lambda i=info, b=bundle: b.open(i)


def _unpack(archive, path, folder):
    wanted = set(archive.files)
    staging = folder.with_name(folder.name + '.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        written = {}
        for name, open_member in _members(archive, path):
            if name not in wanted or name in written:
                continue
            with open_member() as source, open(staging / name, 'wb') as target:
                shutil.copyfileobj(source, target)
            written[name] = _sha256(staging / name)
        missing = sorted(wanted - set(written) - set(archive.optional))
        if missing:
            raise AssetError(f'Archive {archive.name} does not contain: {", ".join(missing)}')
        (staging / MARKER).write_text(
            json.dumps({'archive': archive.sha256, 'files': written}, indent=2, sort_keys=True), encoding='utf-8')
        shutil.rmtree(folder, ignore_errors=True)
        staging.replace(folder)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _fetch_archive(cache, archive, opener):
    folder = crispasr_dir(cache, archive.key)
    if folder.is_dir() and _extracted_ok(folder, archive):
        return
    shutil.rmtree(folder, ignore_errors=True)
    downloads = Path(cache) / 'downloads'
    downloads.mkdir(parents=True, exist_ok=True)
    path = downloads / archive.name
    try:
        _download_verified(archive.name, archive.url, archive.sha256, archive.size, path, opener)
        _unpack(archive, path, folder)
    finally:
        path.unlink(missing_ok=True)


def fetch(target, cache=DEFAULT_CACHE, opener=urllib.request.urlopen, archives=None, models=None):
    """Make ``cache`` hold the pinned CrispASR build(s) and models needed for ``target``."""
    archives = ARCHIVES if archives is None else archives
    models = MODELS if models is None else models
    if target not in TARGET_BUILDS:
        raise AssetError(f'Unknown target: {target}')
    cache = Path(cache)
    for model in models.values():
        _fetch_model(cache, model, opener)
    for key in TARGET_BUILDS[target].values():
        _fetch_archive(cache, archives[key], opener)
    return cache


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True, choices=sorted(TARGET_BUILDS))
    parser.add_argument('--cache', type=Path, default=DEFAULT_CACHE)
    args = parser.parse_args()
    try:
        fetch(args.target, args.cache)
    except AssetError as error:
        raise SystemExit(str(error))
    print(f'Audio assets verified for {args.target}: {len(MODELS)} models, '
          f'{len(TARGET_BUILDS[args.target])} CrispASR build(s)')
