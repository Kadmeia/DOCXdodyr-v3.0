"""The release test gate accepts only explicitly runner-inapplicable skips."""
import pytest

from scripts.check_test_results import RUNNER_INAPPLICABLE_SKIPS, check


def _report(tmp_path, body):
    path = tmp_path / 'r.xml'
    path.write_text(f'<testsuites><testsuite>{body}</testsuite></testsuites>', encoding='utf-8')
    return path


def test_plain_skip_still_fails_the_gate(tmp_path):
    report = _report(tmp_path, '<testcase classname="t" name="a"><skipped message="flaky"/></testcase>')
    with pytest.raises(RuntimeError):
        check(report, RUNNER_INAPPLICABLE_SKIPS)


def test_failure_fails_even_with_allowlist(tmp_path):
    report = _report(tmp_path, '<testcase classname="t" name="a"><failure message="x"/></testcase>')
    with pytest.raises(RuntimeError):
        check(report, RUNNER_INAPPLICABLE_SKIPS)


def test_runner_inapplicable_skip_is_accepted_and_not_counted(tmp_path):
    report = _report(
        tmp_path,
        '<testcase classname="t" name="ok"/>'
        '<testcase classname="t" name="gui"><skipped message="Native desktop WebView requires an '
        'interactive session and DOCXDODYR_RUN_NATIVE_GUI=1"/></testcase>',
    )
    assert check(report, RUNNER_INAPPLICABLE_SKIPS) == 1


def test_default_gate_rejects_every_skip(tmp_path):
    report = _report(tmp_path, '<testcase classname="t" name="a"><skipped message="права POSIX"/></testcase>')
    with pytest.raises(RuntimeError):
        check(report)


@pytest.mark.parametrize('reason', [
    'распознавание не запускается на виртуальных машинах CI',
    'живой OCR не запускается на виртуальных машинах',
    'Apple Vision только на macOS',
    'нет indra_ocr',
    'нет INDRA_OCR_MODEL_DIR',
])
def test_ci_recognition_skips_are_runner_inapplicable(tmp_path, reason):
    report = _report(
        tmp_path,
        f'<testcase classname="t" name="ok"/><testcase classname="t" name="ocr"><skipped message="{reason}"/></testcase>',
    )
    assert check(report, RUNNER_INAPPLICABLE_SKIPS) == 1
