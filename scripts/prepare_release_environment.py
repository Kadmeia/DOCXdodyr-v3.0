"""Install a complete native release lock from verified wheels; fail on drift."""
import argparse
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
ROOT=Path(__file__).resolve().parents[1]


try:
    from packaging.markers import Marker
except ImportError:  # bare release interpreter: only pip is installed
    from pip._vendor.packaging.markers import Marker

TARGET_ENV = {
    'macos-arm64': {'sys_platform': 'darwin', 'platform_machine': 'arm64'},
    'macos-x86_64': {'sys_platform': 'darwin', 'platform_machine': 'x86_64'},
    'windows-x64': {'sys_platform': 'win32', 'platform_machine': 'AMD64'},
}


def pins(path, env=None):
    """Pinned versions of a requirements file; with env, skip lines whose marker is false."""
    result={}
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith('-r '):
            result.update(pins(path.parent/line[3:].strip(), env))
        match=re.match(r'([\w.-]+)==([^\s;\\]+)\s*(?:;([^\\#]*))?',line)
        if not match:
            continue
        if env is not None and match[3] and not Marker(match[3].strip()).evaluate(env):
            continue
        result[re.sub(r'[-_.]+','-',match[1]).lower()]=match[2]
    return result


def check_lock(target):
    if target == 'macos-x86_64':
        lock = ROOT / 'requirements' / 'lock-macos-intel.txt'
        suffix = 'macos'
    elif target == 'windows-x64':
        lock = ROOT / 'requirements' / 'lock-windows.txt'
        suffix = 'windows'
    else:
        lock = ROOT / 'requirements' / 'lock-macos.txt'
        suffix = 'macos'
    env = TARGET_ENV[target]
    required = pins(ROOT / 'requirements/requirements-dev.txt', env)
    required.update(pins(ROOT / 'requirements' / f'requirements-{suffix}.txt', env))
    if target == 'macos-x86_64':
        intel_overrides = {
            'cryptography': '48.0.1',
        }
        required = {k: intel_overrides.get(k, v) for k, v in required.items()}
    locked = pins(lock)
    missing = [name for name, version in required.items() if locked.get(name) != version]
    if missing:
        raise RuntimeError('Release lock is incomplete or stale: ' + ', '.join(sorted(missing)))
    return lock


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--target', choices=('macos-arm64', 'macos-x86_64', 'windows-x64'), required=True)
    args = parser.parse_args()
    expected = 'windows-x64' if sys.platform == 'win32' and platform.machine().lower() in ('amd64', 'x86_64') else 'macos-' + platform.machine() if sys.platform == 'darwin' else None
    if expected != args.target or platform.python_version() not in ('3.11.15', '3.11.16'):
        raise SystemExit('Use the native target runner and canonical Python 3.11.15 or verified portable 3.11.16')
    lock = check_lock(args.target)
    with tempfile.TemporaryDirectory(prefix='docxdodyr-wheels-') as folder:
        subprocess.run([sys.executable, '-m', 'pip', 'download', '--only-binary=:all:', '--require-hashes', '--find-links', str(ROOT / 'requirements/wheels'), '-r', str(lock), '-d', folder], check=True)
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-index', '--require-hashes', '--find-links', folder, '-r', str(lock)], check=True)
    subprocess.run([sys.executable, '-m', 'pip', 'check'], check=True)
    if args.target == 'windows-x64':
        # Before the source suite, so that it runs on the engine the build ships.
        subprocess.run([sys.executable, str(ROOT / 'scripts/fetch_indra_models.py')], check=True)
