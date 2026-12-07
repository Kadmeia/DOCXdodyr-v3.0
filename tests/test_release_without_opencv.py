"""The release must not ship OpenCV: its wheels carry a banned OCR engine and nothing uses it."""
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


def _manifest_mentions(pattern):
    return [p.relative_to(ROOT).as_posix() for p in MANIFESTS
            if re.search(pattern, p.read_text(encoding='utf-8'), re.IGNORECASE)]


def _top_level_spec_list(name):
    """Unconditional entries of a list in the spec; branches such as the Qwen one do not count."""
    tree = ast.parse((ROOT / 'DOCXdodyr.spec').read_text(encoding='utf-8'))
    values = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets) and isinstance(node.value, ast.List):
            values += [e.value for e in node.value.elts if isinstance(e, ast.Constant)]
    return values


def test_manifests_do_not_pin_opencv():
    assert _manifest_mentions(r'opencv') == []


def test_release_tooling_does_not_mention_opencv():
    tooling = (ROOT / 'scripts/prepare_release_environment.py').read_text(encoding='utf-8')
    assert 'opencv' not in tooling.lower()


def test_spec_excludes_cv2_even_from_a_dirty_build_environment():
    assert 'cv2' not in _top_level_spec_list('hiddenimports')
    assert 'cv2' in _top_level_spec_list('excludes')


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


def test_neural_ocr_is_not_a_release_dependency():
    assert _manifest_mentions(r'indra[-_]ocr') == [], (
        'This OCR engine imports cv2: pick a cv2 build without banned libraries '
        'and lift the exclusion in the spec')


def test_windows_release_lock_stays_complete():
    assert check_lock('windows-x64').name == 'lock-windows.txt'
