"""Execute the frozen application with isolated synthetic user data; never skip."""
import argparse
import hashlib
import json
import math
import os
import platform
from pathlib import Path
import subprocess
import sys
import struct
import tempfile
import wave
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from version import __version__
from scripts.binary_arch import verify_macos_arch, verify_windows_pe
import re
from scripts import fetch_audio_assets, stage_audio_assets
from scripts.scan_release_sources import FORBIDDEN_OCR_ENGINE, forbidden_component_findings



def _without_dev_audio_overrides(environ) -> dict:
    """Copy the environment without dev-only audio overrides.

    The release job exports DOCXDODYR_AUDIO_* for staging; the packaged
    application must find its own bundled ``audio`` folder instead.
    """
    return {k: v for k, v in environ.items() if not k.startswith('DOCXDODYR_AUDIO_')}

def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(root):
    return {p.relative_to(root).as_posix(): _sha256_file(p) for p in root.rglob('*') if p.is_file() and not p.is_symlink()}


# --- audio payload (section 11.7) ---------------------------------------------------------

AUDIO_DIRS = ('Contents/Resources/audio', '_internal/audio', 'audio')
SIDECAR_PROTOCOL = 1
ENGINE_FOLDER = re.compile(r'^bin/crispasr[^/]*/')
ENGINE_CPU_REFUSAL = re.compile(r'avx2|lacks|compiled for', re.IGNORECASE)
STATUS_DLL_NOT_FOUND = 0xC0000135


def find_audio_dir(root):
    for candidate in AUDIO_DIRS:
        path = Path(root) / candidate
        if path.is_dir():
            return path
    raise RuntimeError('Packaged application has no audio directory (was DOCXDODYR_AUDIO_STAGE set?)')


def _files_named(root, names):
    """Regular files with the given names anywhere under ``root`` (symlinked folders are not followed)."""
    found = {name: [] for name in names}
    for folder, _, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(folder) / name
            if name in found and not path.is_symlink():
                found[name].append(path)
    return found


def _run(runner, args, **kwargs):
    return runner([str(a) for a in args], capture_output=True, text=True, timeout=60, check=False, **kwargs)


def _read_manifest(audio):
    manifest_path = audio / 'manifest.json'
    if not manifest_path.is_file():
        raise RuntimeError('audio/manifest.json is missing')
    try:
        files = json.loads(manifest_path.read_text(encoding='utf-8'))['files']
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError('audio/manifest.json is invalid') from error
    if not isinstance(files, dict) or not files:
        raise RuntimeError('audio/manifest.json lists no files')
    return files


def _check_files(audio, files):
    """Compare the payload with the manifest: presence, size, SHA-256 and the exec bit, on every platform.

    On macOS the build re-signs the Mach-O files and then rewrites the manifest (``sign_app``), so the
    manifest inside the bundle describes the signed bytes and the check stays strict.
    """
    licenses = audio / 'licenses'
    if not licenses.is_dir() or not any(p.is_file() for p in licenses.rglob('*')):
        raise RuntimeError('audio/licenses is missing or empty')
    base = audio.resolve()
    for rel, entry in files.items():
        path = (audio / rel).resolve()
        if base not in path.parents or not isinstance(entry, dict):
            raise RuntimeError(f'audio manifest lists an unsafe path: {rel}')
        if not path.is_file():
            raise RuntimeError(f'audio file listed in the manifest is missing: {rel}')
        if path.stat().st_size != entry.get('size'):
            raise RuntimeError(f'audio file has the wrong size: {rel}')
        if _sha256_file(path) != str(entry.get('sha256', '')).lower():
            raise RuntimeError(f'audio file does not match its SHA-256: {rel}')
        if entry.get('exec') and os.name == 'posix' and not os.access(path, os.X_OK):
            raise RuntimeError(f'audio file is not executable: {rel}')


def _check_models(root, files):
    found = _files_named(root, fetch_audio_assets.MODELS)
    for name, paths in found.items():
        if len(paths) != 1:
            raise RuntimeError(f'model {name} must appear exactly once in the application, found {len(paths)}')
        if f'models/{name}' not in files:
            raise RuntimeError(f'model {name} is not listed in the audio manifest')


def _engine_folders(files, windows):
    engine = 'crispasr.exe' if windows else 'crispasr'
    folders = sorted({rel.rsplit('/', 1)[0] for rel in files if ENGINE_FOLDER.match(rel) and rel.endswith('/' + engine)})
    if not folders:
        raise RuntimeError('audio has no crispasr build')
    return folders


def _check_load_paths(root, audio, folders, files, windows, runner):
    library = 'openblas.dll' if windows else 'libc2pa_c.dylib'
    for path in _files_named(root, [library])[library]:
        rel = path.resolve().relative_to(audio.resolve()).as_posix() if audio.resolve() in path.resolve().parents else ''
        if not ENGINE_FOLDER.match(rel):
            raise RuntimeError(f'{library} found outside audio/bin/crispasr*: {path.name} at {path.parent.name}')
    if windows:
        return
    for folder in folders:
        engine = audio / folder / 'crispasr'
        if f'{folder}/{library}' not in files:
            raise RuntimeError(f'{folder} has no {library}')
        listing = _run(runner, ['otool', '-L', engine])
        if '@rpath/libc2pa_c.dylib' not in listing.stdout:
            raise RuntimeError(f'{folder}/crispasr does not load @rpath/libc2pa_c.dylib (load path was rewritten)')
        commands = _run(runner, ['otool', '-l', engine])
        if not re.search(r'cmd LC_RPATH\s+cmdsize \d+\s+path @loader_path\b', commands.stdout):
            raise RuntimeError(f'{folder}/crispasr has no LC_RPATH @loader_path')


def _check_redist(audio, folders, list_imports):
    for folder in folders:
        folder_files = {p.name.lower() for p in (audio / folder).iterdir()}
        for dll in list_imports(audio / folder / 'crispasr.exe'):
            if stage_audio_assets.REDIST_PATTERN.match(dll) and dll.lower() not in folder_files:
                raise RuntimeError(f'{folder} lacks the redistributable {dll.lower()}')
        msvcp = audio / folder / 'msvcp140.dll'
        if msvcp.is_file():
            ver = stage_audio_assets.pe_file_version(msvcp)
            if ver != (0, 0, 0, 0) and ver < stage_audio_assets.MIN_MSVCP140_VERSION:
                raise RuntimeError(
                    f'{folder}/msvcp140.dll version {".".join(map(str, ver))} is too old '
                    f'(need >= {".".join(map(str, stage_audio_assets.MIN_MSVCP140_VERSION))})'
                )


SIDECAR_FORBIDDEN_IMPORTS = re.compile(r'^(vcruntime140(_1)?|msvcp140(_\w+)?|vcomp140|concrt140|ucrtbase|api-ms-win-crt-.*)\.dll$', re.IGNORECASE)


def _check_sidecar_static_crt(audio, list_imports):
    """The sidecar runs with a System32-only PATH: it must not import the VC++ runtime."""
    for dll in list_imports(audio / 'bin' / 'docxdodyr-audio.exe'):
        if SIDECAR_FORBIDDEN_IMPORTS.match(dll):
            raise RuntimeError(f'docxdodyr-audio.exe imports {dll.lower()}: the CRT must be linked statically')


def _check_tools(audio, files, windows, runner):
    suffix = '.exe' if windows else ''
    sidecar = audio / 'bin' / f'docxdodyr-audio{suffix}'
    result = _run(runner, [sidecar, '--version'])
    if result.returncode != 0:
        raise RuntimeError(f'docxdodyr-audio --version failed ({result.returncode})')
    try:
        protocol = json.loads(result.stdout).get('protocol')
    except (ValueError, AttributeError):
        protocol = None
    if protocol != SIDECAR_PROTOCOL:
        raise RuntimeError(f'docxdodyr-audio reports protocol {protocol!r}, expected {SIDECAR_PROTOCOL}')
    ffmpeg = audio / 'bin' / f'ffmpeg{suffix}'
    for flag in ('-version', '-L', '-buildconf'):
        out = _run(runner, [ffmpeg, flag])
        if out.returncode != 0:
            raise RuntimeError(f'ffmpeg {flag} failed ({out.returncode})')
        if flag == '-L' and 'Lesser General Public License' not in out.stdout + out.stderr:
            raise RuntimeError('ffmpeg is not an LGPL build')
        if flag == '-buildconf':
            text = out.stdout + out.stderr
            if re.search(r'--enable-(gpl|nonfree)\b', text):
                raise RuntimeError('ffmpeg is configured with --enable-gpl or --enable-nonfree')
            if FORBIDDEN_OCR_ENGINE.search(text):
                raise RuntimeError('ffmpeg configuration mentions a forbidden OCR engine')


def _check_engines(audio, folders, windows, machine, runner):
    suffix = '.exe' if windows else ''
    x86 = machine.lower() in ('x86_64', 'amd64')
    trimmed = None
    if windows:
        system32 = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
        trimmed = dict(os.environ, PATH=system32)
    outcomes = {}
    for folder in folders:
        engine = audio / folder / f'crispasr{suffix}'
        plain = _run(runner, [engine, '--version'])
        outcomes[folder.rsplit('/', 1)[-1]] = plain
        if trimmed is not None:
            limited = _run(runner, [engine, '--version'], env=trimmed)
            code = limited.returncode & 0xFFFFFFFF
            if code == STATUS_DLL_NOT_FOUND:
                raise RuntimeError(f'{folder}/crispasr: a DLL is missing with PATH limited to System32 (0xC0000135)')
            if plain.returncode == 0 and limited.returncode != 0:
                raise RuntimeError(f'{folder}/crispasr does not start with PATH limited to System32 ({limited.returncode})')
    unsupported = []
    for folder, result in outcomes.items():
        if result.returncode == 0:
            continue
        refused = ENGINE_CPU_REFUSAL.search(result.stdout + result.stderr)
        # Only the regular x86_64 build may refuse an old CPU, and only when the legacy build starts.
        if x86 and folder == 'crispasr' and refused and outcomes.get('crispasr-legacy') is not None \
                and outcomes['crispasr-legacy'].returncode == 0:
            unsupported.append(folder)
            continue
        raise RuntimeError(f'{folder}/crispasr --version failed ({result.returncode})')
    return unsupported


def _check_forbidden_engine(audio, files, windows, runner, list_imports):
    for rel in sorted(files):
        path = audio / rel
        name = path.name.lower()
        if windows and name.endswith(('.exe', '.dll')):
            imports = ' '.join(list_imports(path))
        elif not windows and (files[rel].get('exec') or name.endswith('.dylib')):
            imports = _run(runner, ['otool', '-L', path]).stdout
        else:
            continue
        if FORBIDDEN_OCR_ENGINE.search(imports):
            raise RuntimeError(f'audio/{rel} links a forbidden OCR engine')


def verify_audio(root, platform_name=None, runner=subprocess.run, list_imports=None, machine=None):
    """Check the audio payload of a built application; raise ``RuntimeError`` on any failure."""
    platform_name = platform_name or sys.platform
    windows = platform_name == 'win32'
    machine = machine or platform.machine()
    list_imports = list_imports or stage_audio_assets.pe_imports
    root = Path(root)
    audio = find_audio_dir(root)
    files = _read_manifest(audio)
    _check_files(audio, files)
    _check_models(root, files)
    folders = _engine_folders(files, windows)
    _check_load_paths(root, audio, folders, files, windows, runner)
    if windows:
        _check_redist(audio, folders, list_imports)
        _check_sidecar_static_crt(audio, list_imports)
    _check_tools(audio, files, windows, runner)
    unsupported = _check_engines(audio, folders, windows, machine, runner)
    _check_forbidden_engine(audio, files, windows, runner, list_imports)
    return {'status': 'pass', 'files': len(files), 'engines': folders, 'engines_refusing_cpu': unsupported}


def synthetic_wav(path, seconds=1, rate=16000):
    """A mono PCM16 sine wave: the shortest input the sidecar accepts for a real ``prepare`` run."""
    frames = b''.join(struct.pack('<h', int(8000 * math.sin(2 * math.pi * 440 * n / rate))) for n in range(seconds * rate))
    with wave.open(str(path), 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(frames)
    return Path(path)


def _run_sidecar_like_the_app(command, work, on_event):
    """Run the bundled sidecar through the application's own runner (stdin pipe kept open until exit)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'app'))
    import audio_sidecar
    return audio_sidecar.SidecarRun(command, None, on_event, env=audio_sidecar._sidecar_env(work)).run()


def verify_audio_job(audio, work_root, windows=False, run=_run_sidecar_like_the_app):
    """Run a real short ``prepare`` task with the sidecar of the bundle on a synthetic WAV.

    Recognition is not started. The job must finish with the ``prepared`` event and write ``audio16k.wav``.
    """
    work_root = Path(work_root)
    work = work_root / 'work'
    work_root.mkdir(parents=True, exist_ok=True)
    source = synthetic_wav(work_root / 'input.wav')
    sidecar = Path(audio) / 'bin' / ('docxdodyr-audio.exe' if windows else 'docxdodyr-audio')
    command = [sidecar, 'prepare', '--input', source, '--work', work, '--assets', audio]
    events = []
    try:
        final = run([str(part) for part in command], work, events.append)
    except Exception as error:
        code = getattr(error, 'code', type(error).__name__)
        raise RuntimeError(f'Packaged audio task failed: {code}') from None
    kinds = [event.get('event') for event in events]
    if not isinstance(final, dict) or final.get('event') != 'prepared' or 'prepared' not in kinds:
        raise RuntimeError('Packaged audio task did not finish with the prepared event')
    if not isinstance(final.get('duration_ms'), (int, float)) or final['duration_ms'] <= 0:
        raise RuntimeError('Packaged audio task reported no duration')
    output = work / 'audio16k.wav'
    if not output.is_file() or output.stat().st_size <= 44:
        raise RuntimeError('Packaged audio task did not write the prepared WAV')
    return {'status': 'pass', 'events': len(events)}


def verify_audio_transcribe(audio, work_root, windows=False, run=_run_sidecar_like_the_app):
    """Run ``prepare`` + ``transcribe`` through the bundled sidecar on a 1-second synthetic WAV.

    Catches runtime ABI/DLL crashes (e.g. 0xC0000005 in msvcp140.dll) or broken model loading
    that ``--version`` and ``prepare`` alone cannot detect.
    """
    audio = Path(audio)
    work_root = Path(work_root)
    work = work_root / 'work'
    work_root.mkdir(parents=True, exist_ok=True)
    source = synthetic_wav(work_root / 'input.wav')
    sidecar = audio / 'bin' / ('docxdodyr-audio.exe' if windows else 'docxdodyr-audio')
    prep_cmd = [str(sidecar), 'prepare', '--input', str(source), '--work', str(work), '--assets', str(audio)]
    try:
        prep_final = run(prep_cmd, work, lambda _e: None)
    except Exception as error:
        code = getattr(error, 'code', type(error).__name__)
        raise RuntimeError(f'Packaged audio prepare failed before transcribe: {code}') from None
    if not isinstance(prep_final, dict) or prep_final.get('event') != 'prepared':
        raise RuntimeError('Packaged audio prepare did not finish with the prepared event')

    transcribe_cmd = [str(sidecar), 'transcribe', '--work', str(work), '--assets', str(audio), '--language', 'ru']
    events = []
    try:
        final = run(transcribe_cmd, work, events.append)
    except Exception as error:
        code = getattr(error, 'code', type(error).__name__)
        if code == 'E_NO_SPEECH':
            return {'status': 'pass', 'outcome': 'E_NO_SPEECH', 'events': len(events)}
        reason = getattr(error, 'reason', None)
        msg = getattr(error, 'message', str(error))
        raise RuntimeError(f'Packaged audio transcribe failed: {code} ({reason or msg})') from None
    if not isinstance(final, dict) or final.get('event') != 'done':
        raise RuntimeError('Packaged audio transcribe did not finish with the done event')
    return {'status': 'pass', 'outcome': 'done', 'events': len(events)}


def verify_audio_engines_model_smoke(audio, work_root, windows=False, machine=None, runner=subprocess.run):
    """Run each bundled crispasr build directly on a 1-second synthetic WAV with System32-only PATH on Windows."""
    audio = Path(audio)
    work_root = Path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    wav = synthetic_wav(work_root / 'engine_input.wav')
    gigaam = audio / 'models' / 'gigaam-v4-e2e-rnnt-q8_0.gguf'
    silero = audio / 'models' / 'ggml-silero-v6.2.0.bin'
    files = _read_manifest(audio)
    folders = _engine_folders(files, windows)
    machine = machine or platform.machine()
    x86 = machine.lower() in ('x86_64', 'amd64')
    suffix = '.exe' if windows else ''
    env = None
    if windows:
        system_root = os.environ.get('SystemRoot', r'C:\Windows')
        env = dict(os.environ, PATH=os.path.join(system_root, 'System32'))
    outcomes = {}
    for folder in folders:
        name = folder.rsplit('/', 1)[-1]
        engine = audio / folder / f'crispasr{suffix}'
        out_prefix = work_root / f'out_{name}'
        cache_dir = work_root / f'cache_{name}'
        cache_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            engine, '--backend', 'gigaam', '-m', gigaam, '-f', wav, '-l', 'ru', '-t', '2',
            '--vad', '-vm', silero, '--cache-dir', cache_dir, '-ojf', '-of', out_prefix,
        ]
        res = _run(runner, cmd, env=env) if env is not None else _run(runner, cmd)
        outcomes[name] = res
    for name, res in outcomes.items():
        if res.returncode == 0:
            continue
        refused = ENGINE_CPU_REFUSAL.search((res.stdout or '') + (res.stderr or ''))
        if x86 and name == 'crispasr' and refused and outcomes.get('crispasr-legacy') is not None \
                and outcomes['crispasr-legacy'].returncode == 0:
            continue
        code_hex = f'0x{res.returncode & 0xFFFFFFFF:08X}'
        raise RuntimeError(f'{name} failed model smoke test (exit={res.returncode} / {code_hex})')
    return {'status': 'pass', 'engines': list(outcomes)}


def require_audio_available(payload, flag):
    """``--self-test`` and ``--capabilities`` of the packaged application must report the audio tab as usable."""
    record = payload.get('audio_protocol')
    if not isinstance(record, dict):
        record = (payload.get('capabilities') or {}).get('audio_protocol')
    if not isinstance(record, dict) or record.get('available') is not True:
        reason = record.get('reason') if isinstance(record, dict) else 'missing'
        raise RuntimeError(f'{flag}: audio is not available in the packaged application ({reason})')


def _terminate_process_tree(proc, psutil_module, timeout=5):
    """Never report success on an unverified process or descendant exit."""
    if proc.poll() is not None:
        return
    failures = []
    try:
        process = psutil_module.Process(proc.pid)
    except psutil_module.NoSuchProcess:
        process = None
    except psutil_module.AccessDenied:
        process = None
        failures.append('Cannot inspect process descendants')
    if process is not None:
        try:
            children = process.children(recursive=True)
        except psutil_module.NoSuchProcess:
            children = []
        except psutil_module.AccessDenied:
            children = []
            failures.append('Cannot inspect process descendants')
        for child in children:
            try:
                child.kill()
            except (psutil_module.NoSuchProcess, psutil_module.AccessDenied):
                pass
    else:
        children = []
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    for child in children:
        try:
            child.wait(timeout=timeout)
        except psutil_module.NoSuchProcess:
            pass
        except (psutil_module.TimeoutExpired, psutil_module.AccessDenied):
            failures.append('Child process exit could not be verified')
    try:
        proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, ChildProcessError):
        failures.append('Native process exit could not be verified')
    if proc.poll() is None:
        failures.append('Native process remained alive after cleanup')
    if failures:
        raise RuntimeError('; '.join(failures))


def require_scan_ocr(payload, platform_name, skipped=False):
    """The Windows package carries its own OCR engine: a scan must be recognized."""
    if not skipped and platform_name == 'win32' and payload.get('scanned_pdf_ocr') is not True:
        raise RuntimeError('Frozen application did not recognize a synthetic scan: '
                           + str(payload.get('ocr_error') or payload.get('scanned_pdf_ocr')))


def verify(root, check_gui=False, clean_machine=False):
    root = Path(root).resolve()
    forbidden = forbidden_component_findings(root)
    if forbidden:
        raise RuntimeError('Packaged application contains a forbidden OCR engine: '
                           + ', '.join(item['file'] for item in forbidden[:5]))
    if sys.platform == 'darwin':
        arch = verify_macos_arch(root)
        runner_arch = platform.machine()
        if arch != runner_arch:
            raise RuntimeError(f'Packaged architecture {arch} does not match native runner {runner_arch}')
        binary = root / 'Contents/MacOS/DOCXdodyr'
    elif sys.platform == 'win32':
        binary = root / 'DOCXdodyr.exe'
        arch = verify_windows_pe(binary, gui=True)
    else:
        raise RuntimeError('Run on a supported native target')
    before = fingerprint(root)
    audio_report = verify_audio(root)
    with tempfile.TemporaryDirectory(prefix='docxdodyr-packaged-') as folder:
        env = _without_dev_audio_overrides(os.environ)
        for key in ('DATA', 'USER_DATA', 'CONFIG', 'CACHE', 'LOG'):
            env[f'DOCXDODYR_{key}_DIR'] = str(Path(folder)/key.lower())
        env['DOCXDODYR_TEST_KEYRING'] = '1'
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            # Hosted VMs: package check only. OCR is verified on a real machine.
            env['DOCXDODYR_SMOKE_SKIP_OCR'] = '1'
            # Headless VMs block on any Keychain call; the smoke test does not
            # need a persistent key, so use keyring's no-op backend there.
            env['PYTHON_KEYRING_BACKEND'] = 'keyring.backends.null.Keyring'
        audio_dir = find_audio_dir(root)
        audio_job = verify_audio_job(audio_dir, Path(folder) / 'audio-job', sys.platform == 'win32')
        audio_transcribe = verify_audio_transcribe(
            audio_dir, Path(folder) / 'audio-transcribe', sys.platform == 'win32')
        audio_engines_smoke = verify_audio_engines_model_smoke(
            audio_dir, Path(folder) / 'audio-engines', sys.platform == 'win32')
        for flag in ('--version', '--self-test', '--capabilities', '--diagnostics', '--smoke-test'):
            report_path = Path(folder) / "cli-result.txt"
            report_path.unlink(missing_ok=True)
            trace_path = Path(folder) / "hang-trace.txt"
            env['DOCXDODYR_SMOKE_TRACE'] = str(trace_path)
            try:
                result = subprocess.run([str(binary), flag, "--report-file", str(report_path)], env=env, cwd=folder, capture_output=True, text=True, timeout=90, check=True)
            except subprocess.TimeoutExpired:
                if trace_path.is_file():
                    print(f"--- {flag} hang trace ---\n" + trace_path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
                raise
            output = report_path.read_text(encoding="utf-8")
            if flag == '--version':
                if __version__ not in output:
                    raise RuntimeError('Frozen version output is missing or incorrect')
            else:
                payload = json.loads(output)
                if 'error' in payload or payload.get('status') == 'error':
                    raise RuntimeError('Frozen CLI reports an error')
                if flag in ('--self-test', '--capabilities'):
                    require_audio_available(payload, flag)
                if flag == '--self-test' and (payload.get('status') != 'ok' or not payload.get('paths', {}).get('web_index_present')):
                    raise RuntimeError('Frozen self-test did not verify UI resources')
                if flag == '--smoke-test' and (payload.get('status') != 'ok' or any(
                    payload.get(key) is not True for key in ('docx_anonymization', 'decoder', 'docx_restoration')
                )):
                    raise RuntimeError('Frozen smoke test did not prove a DOCX roundtrip')
                if flag == '--smoke-test':
                    require_scan_ocr(payload, sys.platform, env.get('DOCXDODYR_SMOKE_SKIP_OCR') == '1')
    gui_status = 'not-tested'
    if check_gui:
        import psutil
        import time
        with tempfile.TemporaryDirectory(prefix='docxdodyr-gui-') as gui_folder:
            gui_env = _without_dev_audio_overrides(os.environ)
            for key in ('DATA', 'USER_DATA', 'CONFIG', 'CACHE', 'LOG'):
                gui_env[f'DOCXDODYR_{key}_DIR'] = str(Path(gui_folder) / key.lower())
            gui_env['DOCXDODYR_TEST_KEYRING'] = '1'
            proc = subprocess.Popen([str(binary)], env=gui_env, cwd=gui_folder)
            try:
                time.sleep(3.5)
                # Process liveness/RSS is only a launch smoke signal, not GUI/UI proof.
                p = psutil.Process(proc.pid)
                if not (p.is_running() and p.memory_info().rss > 20 * 1024 * 1024):
                    gui_status = 'fail'
            finally:
                _terminate_process_tree(proc, psutil)
            if gui_status == 'fail':
                raise RuntimeError('Frozen GUI process launch smoke failed')

    # A CLI flag records operator intent only; clean-OS provenance is not tested here.
    clean_status = 'not-tested'

    if before != fingerprint(root):
        raise RuntimeError('Application wrote into its installation directory')
    return {
        'version': __version__,
        'architecture': arch,
        'runner_architecture': platform.machine(),
        'cli': 'pass',
        'audio': audio_report['status'],
        'audio_job': audio_job['status'],
        'audio_transcribe': audio_transcribe['status'],
        'audio_engines_smoke': audio_engines_smoke['status'],
        'synthetic_docx_roundtrip': 'pass',
        'install_directory_unchanged': True,
        'gui': gui_status,
        'clean_machine': clean_status,
        'clean_machine_requested': bool(clean_machine),
        'gui_process_smoke': 'pass' if check_gui and gui_status != 'fail' else ('fail' if check_gui else 'not-tested'),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('application', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--check-gui', action='store_true', help='Record isolated process launch smoke only (not GUI/UI evidence)')
    parser.add_argument('--clean-machine', action='store_true', help='Record that clean-machine verification was requested; evidence remains not-tested')
    args = parser.parse_args()
    report = verify(args.application, check_gui=args.check_gui, clean_machine=args.clean_machine)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2))
    print('Frozen CLI checks passed; GUI and clean-machine evidence are reported separately')
