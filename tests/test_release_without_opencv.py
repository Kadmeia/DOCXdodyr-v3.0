"""OpenCV ships only with the Windows OCR engine: other wheels carry a banned OCR engine."""
import ast
import re
import subprocess
from pathlib import Path

from scripts.prepare_release_environment import check_lock

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = [
    *sorted((ROOT / 'requirements').glob('*.txt')),
    *sorted((ROOT / 'requirements').glob('*.in')),
    ROOT / 'requirements.txt',
    ROOT / 'pyproject.toml',
    ROOT / 'setup.py',
    ROOT / 'sbom.json',
]
# The Windows wheels were inspected and carry no banned libraries.
WINDOWS_MANIFESTS = {
    'requirements/lock-windows.txt',
    'requirements/requirements-windows.txt',
    'requirements/requirements-windows.in',
    'sbom.json',
}


def _non_windows_mentions(pattern):
    return [name for p in MANIFESTS
            if (name := p.relative_to(ROOT).as_posix()) not in WINDOWS_MANIFESTS
            and re.search(pattern, p.read_text(encoding='utf-8'), re.IGNORECASE)]


def test_non_windows_manifests_do_not_pin_opencv():
    assert _non_windows_mentions(r'opencv') == []


def test_release_tooling_does_not_mention_opencv():
    tooling = (ROOT / 'scripts/prepare_release_environment.py').read_text(encoding='utf-8')
    assert 'opencv' not in tooling.lower()


def test_sources_do_not_import_cv2():
    names = subprocess.check_output(['git', 'ls-files', '-z', '*.py'], cwd=ROOT).decode('utf-8').split('\0')
    offenders = []
    for name in filter(None, names):
        if not (ROOT / name).is_file():
            continue
        for node in ast.walk(ast.parse((ROOT / name).read_text(encoding='utf-8-sig'))):
            modules = ([a.name for a in node.names] if isinstance(node, ast.Import)
                       else [node.module or ''] if isinstance(node, ast.ImportFrom) else [])
            if any(m.split('.')[0] == 'cv2' for m in modules):
                offenders.append(name)
    assert offenders == []


def test_neural_ocr_is_a_windows_only_dependency():
    assert _non_windows_mentions(r'indra[-_]ocr') == []


def test_windows_release_lock_stays_complete():
    assert check_lock('windows-x64').name == 'lock-windows.txt'
