"""Release lock files must match the pinned requirements of their own target."""
import re
from pathlib import Path

import pytest

from scripts.prepare_release_environment import check_lock, pins

ROOT = Path(__file__).resolve().parents[1]
REQ = ROOT / 'requirements'


@pytest.mark.parametrize('target', ['macos-arm64', 'macos-x86_64', 'windows-x64'])
def test_release_lock_passes_its_own_check(target):
    check_lock(target)


def test_pins_follow_platform_markers(tmp_path):
    req = tmp_path / 'r.txt'
    req.write_text(
        'numpy==2.4.6; sys_platform == "darwin" and platform_machine == "arm64"\n'
        'numpy==1.26.4; sys_platform == "darwin" and platform_machine == "x86_64"\n'
        'docx2pdf==0.1.8; sys_platform == "win32"\n'
        'pillow==11.3.0\n',
        encoding='utf-8',
    )
    arm = pins(req, {'sys_platform': 'darwin', 'platform_machine': 'arm64'})
    intel = pins(req, {'sys_platform': 'darwin', 'platform_machine': 'x86_64'})
    win = pins(req, {'sys_platform': 'win32', 'platform_machine': 'AMD64'})
    assert arm == {'numpy': '2.4.6', 'pillow': '11.3.0'}
    assert intel == {'numpy': '1.26.4', 'pillow': '11.3.0'}
    assert win == {'docx2pdf': '0.1.8', 'pillow': '11.3.0'}


def _locked_names(name):
    text = (REQ / name).read_text(encoding='utf-8')
    return {re.sub(r'[-_.]+', '-', m).lower() for m in re.findall(r'^([A-Za-z][\w.-]*)==', text, re.M)}


def test_windows_lock_has_windows_only_runtime_dependencies():
    # pywebview needs pythonnet/clr-loader on Windows; docx2pdf needs pywin32;
    # tqdm and pytest need colorama. pip --require-hashes refuses anything unlisted.
    missing = {'pythonnet', 'clr-loader', 'pywin32', 'colorama'} - _locked_names('lock-windows.txt')
    assert not missing
