import json
from pathlib import Path
import re
import shutil
import sys
import pytest
import yaml
from scripts import package_release, merge_release_evidence, collect_release_artifacts, prepare_ci_signing
from tests.test_production_gate import evidence_set


WORKFLOW = Path(__file__).resolve().parents[1]/'.github/workflows/release.yml'
FULL_SHA = re.compile(r'^[0-9a-f]{40}$')


def load_workflow():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def step_index(steps, predicate):
    return next(i for i, step in enumerate(steps) if predicate(step))


def test_two_phase_workflow_has_no_publication():
    data = load_workflow()
    assert set(data['on']) == {'workflow_dispatch'}
    assert set(data['jobs']) == {'ffmpeg', 'build', 'validate'}
    assert data['jobs']['build']['needs'] == 'ffmpeg'
    assert data['jobs']['ffmpeg']['if'] == data['jobs']['build']['if']
    assert data['on']['workflow_dispatch']['inputs']['channel']['default'] == 'unsigned-preview'
    downloads = [s for s in data['jobs']['validate']['steps'] if 'download-artifact@' in s.get('uses', '')]
    assert len(downloads) == 2 and all(s['with'].get('run-id') for s in downloads)
    assert data['permissions']['contents'] == 'read'
    for job in data['jobs'].values():
        assert 'github.ref_protected' in job['if']
        assert "vars.RELEASE_PROTECTED_REF != ''" in job['if']
        assert 'github.ref == vars.RELEASE_PROTECTED_REF' in job['if']
        checkout = next(step for step in job['steps'] if 'actions/checkout@' in step.get('uses', ''))
        assert checkout['with']['ref'] == '${{ github.sha }}'


def test_every_action_is_pinned_to_a_full_commit_sha():
    data = load_workflow()
    uses = [step['uses'] for job in data['jobs'].values() for step in job['steps'] if 'uses' in step]
    assert uses
    for reference in uses:
        action, _, revision = reference.partition('@')
        assert FULL_SHA.match(revision), reference
    caches = {reference for reference in uses if reference.startswith('actions/cache@')}
    assert len(caches) == 1


def test_ffmpeg_job_builds_the_three_targets_without_secrets():
    job = load_workflow()['jobs']['ffmpeg']
    assert 'environment' not in job
    assert job['runs-on'] == '${{ matrix.runner }}'
    assert job['strategy']['fail-fast'] == 'false'
    matrix = {(item['runner'], item['target']) for item in job['strategy']['matrix']['include']}
    assert matrix == {('macos-15', 'macos-arm64'), ('macos-15-intel', 'macos-x86_64'),
                      ('ubuntu-latest', 'windows-x64')}
    assert job['defaults']['run']['shell'] == 'bash'
    assert job['env']['MACOSX_DEPLOYMENT_TARGET'] == '14.0'
    assert 'secrets.' not in yaml.dump(job)
    steps = job['steps']
    checkout = steps[0]
    assert checkout['uses'].startswith('actions/checkout@')
    assert checkout['with']['ref'] == '${{ github.sha }}'
    assert checkout['with']['persist-credentials'] == 'false'
    cache = next(step for step in steps if step.get('uses', '').startswith('actions/cache@'))
    assert cache['with']['path'] == 'build-audio-cache/ffmpeg/${{ matrix.target }}'
    assert cache['with']['key'] == "ffmpeg-${{ matrix.target }}-${{ hashFiles('scripts/build_ffmpeg.sh') }}"
    mingw = next(step for step in steps if 'mingw-w64' in step.get('run', ''))
    assert mingw['if'] == "matrix.target == 'windows-x64'"
    build = next(step for step in steps if 'scripts/build_ffmpeg.sh' in step.get('run', ''))
    assert '--target "${{ matrix.target }}"' in build['run'] and '--out "build-audio-cache/ffmpeg"' in build['run']
    upload = next(step for step in steps if step.get('uses', '').startswith('actions/upload-artifact@'))
    assert upload['with']['name'] == 'ffmpeg-${{ matrix.target }}'
    assert upload['with']['path'] == 'build-audio-cache/ffmpeg/${{ matrix.target }}/*'
    assert upload['with']['if-no-files-found'] == 'error'
    order = [step_index(steps, lambda s: s is item) for item in (checkout, cache, mingw, build, upload)]
    assert order == sorted(order)


def test_ffmpeg_job_runs_in_the_same_place_as_build():
    jobs = load_workflow()['jobs']
    assert jobs['ffmpeg']['if'] == jobs['build']['if']
    assert 'inputs.operation' in jobs['ffmpeg']['if']


def test_build_job_stages_the_audio_payload_before_the_tests():
    job = load_workflow()['jobs']['build']
    steps = job['steps']
    names = [step.get('name', '') for step in steps]
    install = names.index('Install pinned native dependencies')
    suite = names.index('Base source suite (native acceptance is separate)')
    download = step_index(steps, lambda s: s.get('uses', '').startswith('actions/download-artifact@'))
    cache = step_index(steps, lambda s: s.get('uses', '').startswith('actions/cache@'))
    stage = names.index('Build audio sidecar and stage audio assets')
    assert install < download < cache < stage < suite
    assert steps[download]['with'] == {'name': 'ffmpeg-${{ matrix.target }}',
                                       'path': 'build-audio-cache/ffmpeg/${{ matrix.target }}'}
    assert steps[cache]['with']['path'] == 'build-audio-cache/downloads'
    assert steps[cache]['with']['key'] == (
        "audio-assets-${{ matrix.target }}-${{ hashFiles('scripts/fetch_audio_assets.py') }}")
    run = steps[stage]['run']
    for text in (
        '(cd audio_sidecar && cargo build --release --locked && cargo test --release --locked -- --ignored)',
        'python scripts/fetch_audio_assets.py --target "$TARGET"',
        'python scripts/stage_audio_assets.py --target "$TARGET"',
        'DOCXDODYR_TEST_FFMPEG',
        'DOCXDODYR_AUDIO_STAGE=$STAGE',
        'DOCXDODYR_AUDIO_ASSETS=$STAGE',
        'DOCXDODYR_AUDIO_SIDECAR=$STAGE/bin/docxdodyr-audio$EXE',
        '>> "$GITHUB_ENV"',
    ):
        assert text in run, text
    assert 'CARGO_TARGET_DIR="$RUNNER_TEMP/cargo-target"' in run
    assert '--manifest-path' not in run
    assert "| tr -d '\\r')" in run
    # The suite and the build step pick the variables up from GITHUB_ENV; they are not set again.
    for name in ('Base source suite (native acceptance is separate)', 'Build selected channel'):
        step = steps[names.index(name)]
        assert 'DOCXDODYR_AUDIO' not in yaml.dump(step.get('env', {}))
    verify = steps[names.index('Build selected channel')]['run']
    assert verify.count('scripts/verify_packaged_app.py') == 2


def test_macos_build_uses_native_arch_named_bundle():
    workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/release.yml').read_text()
    assert 'test "$(uname -m)" = "$ARCH"' in workflow
    assert 'platform.machine()' in workflow
    assert 'package_macos_quick_actions_pkg.py' in workflow
    assert 'MACOS_INSTALLER_SIGNING_IDENTITY' in workflow
    assert 'Developer ID Installer:' in workflow
    assert 'package_release.py --package --arch "$ARCH"' in workflow
    assert 'dist/DOCXdodyr-$ARCH.app' in workflow


def test_package_production_flag_reaches_packager(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sys, 'argv', ['package', '--package', '--production'])
    monkeypatch.setattr(package_release, 'package_macos_zip', lambda root, production: seen.append(production) or tmp_path/'synthetic.zip')
    monkeypatch.setattr(package_release, 'generate_sha256sums', lambda root: tmp_path/'SHA256SUMS.txt')
    assert package_release.main() == 0
    assert seen == [True]


def test_explicit_package_directory_reaches_zip_and_checksums(tmp_path, monkeypatch):
    seen = []
    candidate = tmp_path / 'isolated-dist'
    monkeypatch.setattr(sys, 'argv', ['package', '--package', '--development', '--dist-dir', str(candidate)])
    monkeypatch.setattr(package_release, 'package_macos_zip',
                        lambda root, production: seen.append(('zip', root, production)) or candidate / 'synthetic.zip')
    monkeypatch.setattr(package_release, 'generate_sha256sums',
                        lambda root: seen.append(('sums', root)) or candidate / 'SHA256SUMS.txt')
    assert package_release.main() == 0
    assert seen == [('zip', candidate, False), ('sums', candidate)]


def test_local_signing_provisioning_is_forbidden(monkeypatch):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    with pytest.raises(RuntimeError, match='restricted'):
        prepare_ci_signing.prepare('macos-arm64')


def test_merge_preserves_exact_build_and_evidence(tmp_path):
    build = tmp_path/'build'
    build.mkdir()
    commit = evidence_set(build)
    evidence = tmp_path/'evidence'
    evidence.mkdir()
    (build/'SHA256SUMS.txt').unlink()
    for file in build.glob('*-production-evidence.json'):
        file.rename(evidence/file.name)
    output = tmp_path/'validated'
    merge_release_evidence.merge(build, evidence, output, commit)
    assert package_release.verify_sha256sums(output/'SHA256SUMS.txt', output)['valid']


def test_evidence_cannot_replace_build_binaries(tmp_path):
    build = tmp_path/'build'; build.mkdir()
    evidence = tmp_path/'evidence'; evidence.mkdir()
    (evidence/'arbitrary.exe').write_bytes(b'synthetic')
    with pytest.raises(ValueError, match='cannot supply build artifacts'):
        merge_release_evidence.merge(build, evidence, tmp_path/'out', '1'*40)


@pytest.mark.parametrize('kind', ['same-input', 'nested-input', 'nested-output', 'output-parent', 'symlink-input', 'symlink-output'])
def test_merge_rejects_unsafe_roots_before_writing(tmp_path, kind):
    build = tmp_path / 'build'; build.mkdir()
    evidence = tmp_path / 'evidence'; evidence.mkdir()
    output = tmp_path / 'out'
    if kind == 'same-input':
        evidence = build
    elif kind == 'nested-input':
        evidence = build / 'evidence'; evidence.mkdir()
    elif kind == 'nested-output':
        output = build / 'stage'
    elif kind == 'output-parent':
        output = tmp_path
    elif kind == 'symlink-input':
        try:
            link = tmp_path / 'linked-build'; link.symlink_to(build, target_is_directory=True)
        except OSError:
            pytest.skip("Symlink creation requires administrative privileges on Windows")
        build = link
    else:
        target = tmp_path / 'target'; target.mkdir()
        try:
            output.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("Symlink creation requires administrative privileges on Windows")
    before = {str(path.relative_to(tmp_path)) for path in tmp_path.rglob('*')}
    with pytest.raises(ValueError, match='overlap|symlink|regular directory'):
        merge_release_evidence.merge(build, evidence, output, '1' * 40)
    assert before == {str(path.relative_to(tmp_path)) for path in tmp_path.rglob('*')}


def test_collect_requires_source_commit_match(tmp_path, monkeypatch):
    monkeypatch.setattr(collect_release_artifacts.subprocess, 'check_output', lambda *a, **k: '2'*40)
    with pytest.raises(ValueError, match='Checkout differs'):
        collect_release_artifacts.collect(tmp_path, tmp_path/'out', 'macos-arm64', '1'*40, 'signed-stable', tmp_path/'missing.xml')


def test_collect_emits_bound_inventory_without_approval(tmp_path, monkeypatch):
    build = tmp_path/'build'; build.mkdir()
    commit = evidence_set(build)
    monkeypatch.setattr(collect_release_artifacts, 'ROOT', build)
    monkeypatch.setattr(collect_release_artifacts.subprocess, 'check_output',
                        lambda args, **k: '' if args[1] == 'status' else commit)
    output = tmp_path/'stage'
    collect_release_artifacts.collect(build, output, 'macos-arm64', commit, 'signed-stable', build/'macos-arm64-source-tests.xml')
    provenance = json.loads((output/'macos-arm64-build-provenance.json').read_text())
    assert provenance['commit'] == commit
    assert provenance['source_checkout_policy'].startswith('clean-tracked-and-nonignored')
    assert not list(output.glob('*production-evidence*'))
    for name, digest in provenance['sha256'].items():
        assert package_release.compute_sha256(output/name) == digest


def test_preview_dmg_does_not_call_codesign(tmp_path, monkeypatch):
    from scripts import build_macos
    app = tmp_path/'synthetic.app'; app.mkdir()
    (app/'content').write_text('synthetic')
    monkeypatch.setattr(build_macos, 'DIST_DIR', tmp_path)
    monkeypatch.setattr(build_macos, 'verify_macos_arch', lambda *a: 'arm64')
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        if args[:2] == ['hdiutil', 'create']:
            Path(args[-1]).write_bytes(b'synthetic dmg')
    monkeypatch.setattr(build_macos, 'run_command', run)
    import os
    monkeypatch.setattr(os, 'symlink', lambda *a, **k: None)
    result = build_macos.build_dmg(app, skip_sign=True)
    assert result.parent == tmp_path
    assert not any(command[0] == 'codesign' for command in commands)
    with pytest.raises(ValueError, match='cannot skip'):
        build_macos.build_dmg(app, production=True, skip_sign=True)
