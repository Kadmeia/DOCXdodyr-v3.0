"""Release test gate: a skip/xfail is missing evidence, never success.

The only exception is a skip whose reason says the test cannot apply on this
runner (another OS, an interactive desktop session, OCR engine models that are
not shipped to hosted runners). Those reasons are listed explicitly below and
every accepted skip is printed, so missing evidence stays visible.
"""
import argparse
from pathlib import Path
import re
import xml.etree.ElementTree as ET

RUNNER_INAPPLICABLE_SKIPS = (
    r'DOCXDODYR_RUN_NATIVE_GUI=1',
    r'поддерживается только на win32',
    r'доступен только на macOS',
    r'not supported on Windows',
    r'requires administrative privileges on Windows',
    r'права POSIX',
    r'POSIX-группы процессов',
    r'права обычного пользователя POSIX',
    r'exist on POSIX only',
    r'POSIX bash is required',
    r'нет прав на symlink',
    r'symlinks are not available',
    r'does not make directories read-only on Windows',
    r'Indra OCR engine not available in this test environment',
    r'Indra offline models directory not present in environment',
    r'OCR backend is not installed on this machine',
    r'no local OCR engine',
    r'распознавание не запускается на виртуальных машинах CI',
    r'живой OCR не запускается на виртуальных машинах',
    r'Apple Vision только на macOS',
    r'нет indra_ocr',
    r'нет INDRA_OCR_MODEL_DIR',
)


def _skip_reason(case):
    skipped = case.find('skipped')
    if skipped is None:
        return None
    return (skipped.get('message') or '') + ' ' + (skipped.text or '')


def check(path, allowed_skips=()):
    cases = list(ET.parse(path).getroot().iter('testcase'))
    accepted = []
    bad = []
    for case in cases:
        if any(case.find(tag) is not None for tag in ('failure', 'error')):
            bad.append(case)
            continue
        reason = _skip_reason(case)
        if reason is None:
            continue
        if any(re.search(pattern, reason) for pattern in allowed_skips):
            accepted.append(case)
        else:
            bad.append(case)
    for case in accepted:
        print(f"accepted runner-inapplicable skip: {case.get('classname')}::{case.get('name')}: {_skip_reason(case).strip()}")
    if not cases or bad:
        raise RuntimeError(f'Required test gate failed: {len(cases)} tests, {len(bad)} failed/error/skipped')
    return len(cases) - len(accepted)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    print(f'{check(args.report)} required tests passed without skips')
