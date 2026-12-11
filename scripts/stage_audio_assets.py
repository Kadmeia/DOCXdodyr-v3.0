"""Lay out the audio payload of a release: ``build-audio-stage/<target>/audio``.

CrispASR and the models come from the cache that ``fetch_audio_assets.py`` fills; the
sidecar and ffmpeg are built separately and passed in. The result is described by
``manifest.json`` (SHA-256, size and exec bit of every file) and is what PyInstaller
collects and ``verify_packaged_app.py`` checks.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

try:
    from scripts import fetch_audio_assets as fetch
    from scripts.binary_arch import MACH_MAGICS
except ImportError:  # run as ``python scripts/stage_audio_assets.py``
    import fetch_audio_assets as fetch
    from binary_arch import MACH_MAGICS

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STAGE = ROOT / 'build-audio-stage'
LICENSES_DIR = ROOT / 'audio_sidecar' / 'licenses'
SIDECAR_VERSION_FILE = ROOT / 'audio_sidecar' / 'Cargo.toml'
# Keep in step with FFMPEG_VERSION in build_ffmpeg.sh (a test compares them).
FFMPEG_VERSION = '7.1.6'
CRISPASR_NOTICE_NAMES = {'LICENSE': 'CrispASR-LICENSE.txt', 'THIRD_PARTY_NOTICES.txt': 'CrispASR-THIRD_PARTY_NOTICES.txt'}
EXECUTABLE_NAMES = {'docxdodyr-audio', 'ffmpeg', 'crispasr', 'docxdodyr-audio.exe', 'ffmpeg.exe', 'crispasr.exe'}
# Runtime DLLs that crispasr.exe needs and a clean Windows does not have.
REDIST_PATTERN = re.compile(r'^(vcruntime140(_1)?|msvcp140(_\w+)?|vcomp140|concrt140)\.dll$', re.IGNORECASE)
# MSVC 14.38+ / 14.4x builds (such as crispasr.exe) crash with 0xC0000005 in std::mutex if paired
# with an older msvcp140.dll (for example 14.29.x from VS 2019).
MIN_MSVCP140_VERSION = (14, 38, 0, 0)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def sidecar_version():
    text = SIDECAR_VERSION_FILE.read_text(encoding='utf-8')
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise fetch.AssetError('Cannot read the sidecar version from Cargo.toml')
    return match.group(1)


def pe_imports(path):
    """DLL names imported by a Windows executable or library."""
    import pefile
    binary = pefile.PE(str(path), fast_load=True)
    try:
        binary.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_IMPORT']])
        return [entry.dll.decode('ascii', 'replace') for entry in getattr(binary, 'DIRECTORY_ENTRY_IMPORT', [])]
    finally:
        binary.close()


def pe_file_version(path):
    """Return ``(major, minor, build, rev)`` from PE ``VS_FIXEDFILEINFO``, or ``(0, 0, 0, 0)``."""
    try:
        import pefile
        binary = pefile.PE(str(path), fast_load=True)
        try:
            binary.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']])
            info = getattr(binary, 'VS_FIXEDFILEINFO', None) or []
            if info:
                ms = int(info[0].FileVersionMS)
                ls = int(info[0].FileVersionLS)
                return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
        finally:
            binary.close()
    except Exception:
        pass
    return (0, 0, 0, 0)


def _path_msvc_version(path):
    """Extract numeric version tuple (e.g. ``(14, 44, 35207)``) from a path if present."""
    for part in reversed(Path(path).parts):
        if re.fullmatch(r'\d+(?:\.\d+){1,3}', part):
            return tuple(int(x) for x in part.split('.'))
    return ()


def vc_redist_dirs():
    """CRT and OpenMP redistributable folders of the newest Visual Studio on this machine."""
    installer = Path(os.environ.get('ProgramFiles(x86)', '')) / 'Microsoft Visual Studio' / 'Installer'
    vswhere = installer / 'vswhere.exe'
    if not vswhere.is_file():
        return []
    found = []
    for pattern in (r'VC\Redist\MSVC\*\x64\Microsoft.VC*.CRT', r'VC\Redist\MSVC\*\x64\Microsoft.VC*.OpenMP'):
        result = subprocess.run([str(vswhere), '-latest', '-find', pattern], capture_output=True, text=True, check=False)
        found.extend(Path(line.strip()) for line in result.stdout.splitlines() if line.strip())
    return sorted(found, key=_path_msvc_version, reverse=True)


def _copy_redist(folder, redist_dirs, list_imports):
    available = {}
    best_rank = {}
    for directory in redist_dirs:
        for path in Path(directory).glob('*.dll'):
            if REDIST_PATTERN.match(path.name):
                key = path.name.lower()
                rank = (pe_file_version(path), _path_msvc_version(path))
                if key not in available or rank > best_rank[key]:
                    available[key] = path
                    best_rank[key] = rank
    needed = set()
    for binary in sorted(folder.iterdir()):
        if binary.suffix.lower() in ('.exe', '.dll'):
            needed.update(name.lower() for name in list_imports(binary))
    copied = []
    for name in sorted(needed & set(available)):
        source_dll = available[name]
        if name == 'msvcp140.dll':
            ver = pe_file_version(source_dll)
            if ver != (0, 0, 0, 0) and ver < MIN_MSVCP140_VERSION:
                raise fetch.AssetError(
                    f'Bundled {source_dll.name} version {".".join(map(str, ver))} is too old '
                    f'(need >= {".".join(map(str, MIN_MSVCP140_VERSION))})'
                )
        shutil.copy2(source_dll, folder / source_dll.name)
        copied.append(name)
    if not copied:
        raise fetch.AssetError(f'No Visual C++ redistributable DLL was found for {folder.name}')


def _place(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o755 if destination.name in EXECUTABLE_NAMES else 0o644)


def _require(path, label):
    if not Path(path).is_file():
        raise fetch.AssetError(f'{label} not found: {path}')
    return Path(path)


def file_entries(audio):
    """``{relative posix path: {sha256, size, exec}}`` of every file in ``audio`` except ``manifest.json``."""
    audio = Path(audio)
    return {
        path.relative_to(audio).as_posix(): {
            'sha256': _sha256(path), 'size': path.stat().st_size, 'exec': path.name in EXECUTABLE_NAMES}
        for path in sorted(audio.rglob('*')) if path.is_file() and path.relative_to(audio).as_posix() != 'manifest.json'}


def _manifest(files, crispasr, ffmpeg, sidecar):
    return {'version': 1, 'files': files, 'crispasr': crispasr, 'ffmpeg': ffmpeg, 'sidecar': sidecar}


def _write_manifest(audio, manifest):
    (Path(audio) / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def _is_mach_o(path):
    with Path(path).open('rb') as stream:
        return stream.read(4) in MACH_MAGICS


def refresh_manifest_after_signing(audio):
    """Re-record the hashes of Mach-O files that code signing rewrote inside a built ``audio`` folder.

    ``codesign`` changes the size and SHA-256 of every Mach-O file, so the manifest written at staging
    time no longer matches the bundle. The set of files must be unchanged and every file that is not a
    Mach-O binary (models, licences) must still match the old manifest; otherwise ``RuntimeError``.
    All other manifest fields are kept. Returns the names of the files whose entry changed.
    """
    audio = Path(audio)
    manifest_path = audio / 'manifest.json'
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        old = manifest['files']
        if not isinstance(old, dict) or not old:
            raise ValueError('no files')
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError('audio/manifest.json is missing or invalid') from error
    current = file_entries(audio)
    if set(current) != set(old):
        raise RuntimeError('The set of audio files differs from audio/manifest.json')
    changed = []
    for rel, entry in current.items():
        previous = old[rel]
        if not isinstance(previous, dict):
            raise RuntimeError(f'audio/manifest.json has an invalid entry: {rel}')
        if (entry['size'], entry['sha256']) == (previous.get('size'), str(previous.get('sha256', '')).lower()):
            continue
        if not _is_mach_o(audio / rel):
            raise RuntimeError(f'audio file changed after staging and is not a Mach-O binary: {rel}')
        old[rel] = {**previous, 'sha256': entry['sha256'], 'size': entry['size']}
        changed.append(rel)
    _write_manifest(audio, manifest)
    return changed


def stage(target, sidecar, ffmpeg, cache=fetch.DEFAULT_CACHE, out_root=DEFAULT_STAGE, redist_dirs=None,
          list_imports=pe_imports, licenses_dir=LICENSES_DIR):
    """Build ``<out_root>/<target>/audio`` and return its absolute path."""
    if target not in fetch.TARGET_BUILDS:
        raise fetch.AssetError(f'Unknown target: {target}')
    windows = target.startswith('windows')
    cache = Path(cache)
    sidecar = _require(sidecar, 'docxdodyr-audio')
    ffmpeg = _require(ffmpeg, 'ffmpeg')
    builds = {}
    for folder_name, key in fetch.TARGET_BUILDS[target].items():
        source = fetch.crispasr_dir(cache, key)
        archive = fetch.ARCHIVES[key]
        for name in archive.files:
            if name not in archive.optional:
                _require(source / name, f'CrispASR file {name} (run fetch_audio_assets.py)')
        builds[folder_name] = source
    for name in fetch.MODELS:
        _require(fetch.model_path(cache, name), f'Model {name} (run fetch_audio_assets.py)')
    licenses_dir = Path(licenses_dir)
    if not licenses_dir.is_dir() or not any(licenses_dir.iterdir()):
        raise fetch.AssetError(f'License texts not found: {licenses_dir}')

    audio = (Path(out_root) / target / 'audio').resolve()
    shutil.rmtree(audio, ignore_errors=True)
    suffix = '.exe' if windows else ''
    _place(sidecar, audio / 'bin' / f'docxdodyr-audio{suffix}')
    _place(ffmpeg, audio / 'bin' / f'ffmpeg{suffix}')
    for folder_name, source in builds.items():
        target_dir = audio / 'bin' / folder_name
        for path in sorted(source.iterdir()):
            if path.name != fetch.MARKER:
                _place(path, target_dir / path.name)
        if windows:
            dirs = vc_redist_dirs() if redist_dirs is None else redist_dirs
            _copy_redist(target_dir, dirs, list_imports)
    for name in fetch.MODELS:
        _place(fetch.model_path(cache, name), audio / 'models' / name)
    for path in sorted(licenses_dir.iterdir()):
        if path.is_file():
            _place(path, audio / 'licenses' / path.name)
    if 'crispasr' in builds:
        for name, new_name in CRISPASR_NOTICE_NAMES.items():
            _place(builds['crispasr'] / name, audio / 'licenses' / new_name)

    manifest = _manifest(file_entries(audio), fetch.CRISPASR_VERSION, FFMPEG_VERSION, sidecar_version())
    _write_manifest(audio, manifest)
    return audio


def check_stage(audio):
    """Verify a staged ``audio`` directory against its ``manifest.json``; return its path.

    Used by the build scripts before PyInstaller: the manifest must exist and every listed
    file must be present with the recorded size and SHA-256.
    """
    audio = Path(audio)
    manifest_path = audio / 'manifest.json'
    if not manifest_path.is_file():
        raise RuntimeError(f'DOCXDODYR_AUDIO_STAGE has no manifest.json: {audio}')
    try:
        files = json.loads(manifest_path.read_text(encoding='utf-8'))['files']
        if not isinstance(files, dict) or not files:
            raise ValueError('no files')
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f'manifest.json in DOCXDODYR_AUDIO_STAGE is invalid: {audio}') from error
    root = audio.resolve()
    for rel, entry in files.items():
        path = (audio / rel).resolve()
        if root not in path.parents or not isinstance(entry, dict):
            raise RuntimeError(f'manifest.json lists an unsafe path: {rel}')
        if not path.is_file():
            raise RuntimeError(f'Staged audio file is missing: {rel}')
        if path.stat().st_size != entry.get('size') or _sha256(path) != str(entry.get('sha256', '')).lower():
            raise RuntimeError(f'Staged audio file does not match its SHA-256 in manifest.json: {rel}')
    return audio


def check_stage_from_env(environ=None):
    """``check_stage`` for ``DOCXDODYR_AUDIO_STAGE``; ``None`` when the variable is not set."""
    value = (os.environ if environ is None else environ).get('DOCXDODYR_AUDIO_STAGE')
    return check_stage(value) if value else None


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True, choices=sorted(fetch.TARGET_BUILDS))
    parser.add_argument('--sidecar', type=Path, required=True)
    parser.add_argument('--ffmpeg', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=fetch.DEFAULT_CACHE)
    parser.add_argument('--out', type=Path, default=DEFAULT_STAGE)
    args = parser.parse_args()
    try:
        print(stage(args.target, args.sidecar, args.ffmpeg, args.cache, args.out))
    except fetch.AssetError as error:
        sys.exit(str(error))
