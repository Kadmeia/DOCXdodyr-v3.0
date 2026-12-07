"""Synthetic repositories only: scanner evidence must not contain secret values."""
import json
import subprocess

import pytest

from scripts import scan_release_sources as scanner


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.DEVNULL)


def test_history_finds_removed_secret_without_exporting_it(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.name', 'Synthetic Fixture')
    git(tmp_path, 'config', 'user.email', 'fixture@example.invalid')
    secret = 'ghp_' + 'X' * 36
    (tmp_path / 'sample.txt').write_text('synthetic\n' + secret + '\n')
    (tmp_path / 'binary.dat').write_bytes(b'\0' + secret.encode())
    try:
        (tmp_path / 'link').symlink_to('sample.txt')
    except OSError:
        pytest.skip("Symlink creation requires administrative privileges on Windows")
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'synthetic baseline')
    first = git(tmp_path, 'rev-parse', 'HEAD').decode().strip()
    (tmp_path / 'sample.txt').write_text('synthetic cleaned\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'synthetic cleanup')
    before = git(tmp_path, 'status', '--porcelain')
    report = scanner.scan_history(tmp_path)
    assert report['commits'] == 2
    assert len(report['findings']) == 1
    hit = report['findings'][0]
    assert (hit['file'], hit['commit'], hit['line'], hit['rule']) == (
        'sample.txt', first, 2, 'github-token')
    assert secret not in json.dumps(report)
    assert {'binary.dat', 'link'} == {item['file'] for item in report['skipped']}
    assert git(tmp_path, 'status', '--porcelain') == before


def test_worktree_scan_does_not_follow_symlinked_parent(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'private.txt').write_text('ghp_' + 'Y' * 36)
    try:
        (root / 'linked').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires administrative privileges on Windows")
    monkeypatch.setattr(scanner, 'ROOT', root)
    monkeypatch.setattr(scanner.subprocess, 'check_output', lambda *a, **k: b'linked/private.txt\0')
    report = scanner.scan()
    assert report['files_hashed'] == 0
    assert report['findings'] == []
    assert len(report['skipped']) == 1


def test_forbidden_ocr_engine_rule_flags_manifests_and_artifacts(tmp_path):
    (tmp_path / 'requirements').mkdir()
    (tmp_path / 'requirements' / 'requirements-macos.in').write_text('pyobjc-core\npytesseract>=0.3\n')
    (tmp_path / 'resources' / 'tessdata').mkdir(parents=True)
    (tmp_path / 'resources' / 'tessdata' / 'rus.traineddata').write_bytes(b'\0synthetic')
    (tmp_path / 'Contents' / 'Frameworks').mkdir(parents=True)
    (tmp_path / 'Contents' / 'Frameworks' / 'libtesseract.5.dylib').write_bytes(b'\0')
    (tmp_path / 'notes.md').write_text('documentation mentioning tesseract is not a manifest\n')
    hits = scanner.forbidden_component_findings(tmp_path)
    files = {h['file'] for h in hits}
    assert files == {'requirements/requirements-macos.in', 'resources/tessdata/rus.traineddata',
                     'Contents/Frameworks/libtesseract.5.dylib'}
    assert all(h['rule'] == 'forbidden-ocr-engine' for h in hits)


def test_forbidden_ocr_engine_rule_flags_its_image_library(tmp_path):
    names = ('libleptonica.6.dylib', 'liblept-5.dll', 'leptonica-1.84.1.dll')
    for name in names:
        (tmp_path / name).write_bytes(b'\0')
    hits = scanner.forbidden_component_findings(tmp_path)
    assert {h['file'] for h in hits} == set(names)


def test_forbidden_ocr_engine_rule_is_clean_on_repository():
    names = git(scanner.ROOT, 'ls-files', '-z').decode('utf-8').split('\0')
    names = [n for n in names if n and (scanner.ROOT / n).is_file()]
    assert scanner.forbidden_component_findings(scanner.ROOT, names) == []


def test_packaged_app_gates_reject_tesseract_artifacts(tmp_path):
    import pytest
    from scripts.audit_macos_deployment import audit
    from scripts.verify_packaged_app import verify

    app = tmp_path / "Fake.app" / "Contents" / "Frameworks"
    app.mkdir(parents=True)
    (app / "libtesseract.5.dylib").write_bytes(b"synthetic")
    with pytest.raises(RuntimeError, match="forbidden OCR engine"):
        verify(tmp_path / "Fake.app")
    with pytest.raises(ValueError, match="forbidden OCR engine"):
        audit(tmp_path / "Fake.app")
