"""The Windows release carries the OCR engine and verified offline models."""
import ast
import hashlib
import io
from pathlib import Path

import pytest

from scripts import fetch_indra_models as models
from scripts.prepare_release_environment import TARGET_ENV, pins

ROOT = Path(__file__).resolve().parent.parent
WINDOWS_OCR = ("indra-ocr", "onnxruntime", "opencv-python-headless", "pypdfium2", "huggingface-hub")
PAYLOAD = b"synthetic model"
FILES = {"det.onnx": hashlib.sha256(PAYLOAD).hexdigest()}


def _opener(payload, calls):
    def open_url(url, timeout=None):
        calls.append(url)
        return io.BytesIO(payload)
    return open_url


def test_manifest_pins_a_revision_and_the_required_files():
    assert len(models.REVISION) == 40 and models.REVISION in models.BASE_URL
    assert {"det.onnx", "rec.onnx", "meta.json", "order.onnx", "LICENSE"} <= set(models.MODEL_FILES)
    assert all(len(digest) == 64 for digest in models.MODEL_FILES.values())


def test_manifest_carries_the_table_models_for_structure_recovery():
    needed = {"order.onnx", "tsr_split.onnx", "tsr_rel.onnx", "tsr_refine.onnx", "table_verify.json"}
    assert needed <= set(models.MODEL_FILES)
    assert {"orient.onnx", "meta.json"} <= set(models.MODEL_FILES)
    for name in needed | {"orient.onnx", "meta.json"}:
        digest = models.MODEL_FILES[name]
        assert len(digest) == 64 and int(digest, 16) >= 0, name


def test_download_is_verified_and_not_repeated(tmp_path):
    calls = []
    models.fetch(tmp_path, FILES, _opener(PAYLOAD, calls))
    models.fetch(tmp_path, FILES, _opener(PAYLOAD, calls))
    assert (tmp_path / "det.onnx").read_bytes() == PAYLOAD
    assert calls == [models.BASE_URL + "det.onnx"]
    assert models.verify(tmp_path, FILES) == []


def test_wrong_hash_is_rejected_and_leaves_no_file(tmp_path):
    folder = tmp_path / "models"
    with pytest.raises(RuntimeError, match="det.onnx"):
        models.fetch(folder, FILES, _opener(b"tampered", []))
    assert list(folder.iterdir()) == []


def test_corrupted_file_on_disk_is_downloaded_again(tmp_path):
    (tmp_path / "det.onnx").write_bytes(b"truncated")
    assert models.verify(tmp_path, FILES) == ["det.onnx"]
    models.fetch(tmp_path, FILES, _opener(PAYLOAD, []))
    assert models.verify(tmp_path, FILES) == []


def test_models_are_never_committed():
    assert "resources/indra_models/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_windows_lock_ships_the_ocr_engine():
    env = TARGET_ENV["windows-x64"]
    required = pins(ROOT / "requirements/requirements-windows.txt", env)
    locked = pins(ROOT / "requirements/lock-windows.txt")
    for name in WINDOWS_OCR:
        assert name in required and locked.get(name) == required[name], name
    text = (ROOT / "requirements/lock-windows.txt").read_text(encoding="utf-8")
    for name in ("indra-ocr", "onnxruntime", "opencv-python-headless"):
        block = text[text.index(f"{name}=="):].split("\n\n")[0]
        assert "--hash=sha256:" in block


def test_macos_does_not_install_the_ocr_engine():
    for target in ("macos-arm64", "macos-x86_64"):
        required = pins(ROOT / "requirements/requirements-windows.txt", TARGET_ENV[target])
        assert not set(WINDOWS_OCR) & set(required)


def _spec_lists(platform_name, bundle_qwen=False):
    """Evaluate the dependency part of the spec for one platform."""
    source = (ROOT / "DOCXdodyr.spec").read_text(encoding="utf-8")
    wanted = {"datas", "binaries", "hiddenimports", "excludes", "SHIPPED_DOCS"}
    body = []
    for node in ast.parse(source).body:
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.Expr, ast.If, ast.For)) and names & wanted \
                and "a" not in names and "Analysis" not in names:
            body.append(node)
    scope = {
        "sys": type("S", (), {"platform": platform_name}),
        "REPO_ROOT": ROOT, "BUNDLE_QWEN": bundle_qwen,
        "collect_data_files": lambda name, **kw: [("data", name, tuple(kw.get("includes", ())))],
        "collect_dynamic_libs": lambda name: [],
        "collect_submodules": lambda name, **kw: [name],
        "copy_metadata": lambda name: [("metadata", name)],
        "SPECPATH": str(ROOT), "str": str,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), "spec", "exec"), scope)
    return scope


def test_windows_bundle_has_the_engine_and_no_download_client():
    spec = _spec_lists("win32")
    assert {"indra_ocr", "onnxruntime", "cv2"} <= set(spec["hiddenimports"])
    assert "cv2" not in spec["excludes"]
    assert {"indra_ocr.viewer", "huggingface_hub", "hf_xet"} <= set(spec["excludes"])
    assert ("metadata", "indra-ocr") in spec["datas"]
    # The onnxruntime wheel keeps its licence texts next to the code, not in metadata.
    assert ("data", "onnxruntime", ("LICENSE", "ThirdPartyNotices.txt")) in spec["datas"]


def test_optional_llm_bundle_keeps_its_download_client_package():
    assert "huggingface_hub" not in _spec_lists("win32", bundle_qwen=True)["excludes"]


def test_macos_bundle_has_neither_the_engine_nor_opencv():
    spec = _spec_lists("darwin")
    assert {"cv2", "indra_ocr"} <= set(spec["excludes"])
    assert not {"indra_ocr", "onnxruntime", "cv2"} & set(spec["hiddenimports"])


@pytest.mark.parametrize("platform_name", ["win32", "darwin"])
def test_bundle_lists_the_scan_structure_modules(platform_name):
    # The modules are imported inside functions; the explicit list keeps them in the bundle.
    hidden = set(_spec_lists(platform_name)["hiddenimports"])
    assert {"scan_structure", "scan_geometry", "scan_indra"} <= hidden


def test_windows_build_rejects_missing_models(tmp_path, monkeypatch):
    from scripts import build_windows

    monkeypatch.setattr(build_windows, "APP_DIR", tmp_path)
    monkeypatch.setattr(build_windows, "MAIN_EXE", tmp_path / "missing.exe")
    assert build_windows.verify_build()["ocr_models"] == "FAIL"
    monkeypatch.setattr(build_windows, "verify_models", lambda directory: [])
    assert build_windows.verify_build()["ocr_models"] == "PASS"


def test_windows_build_requires_the_runtime_licence_and_no_video_codec(tmp_path, monkeypatch):
    from scripts import build_windows

    monkeypatch.setattr(build_windows, "APP_DIR", tmp_path)
    monkeypatch.setattr(build_windows, "MAIN_EXE", tmp_path / "missing.exe")
    results = build_windows.verify_build()
    assert results["ocr_licenses"] == "FAIL" and results["no_video_codec"] == "PASS"
    runtime = tmp_path / "_internal" / "onnxruntime"
    runtime.mkdir(parents=True)
    for name in ("LICENSE", "ThirdPartyNotices.txt"):
        (runtime / name).write_text("synthetic", encoding="utf-8")
    codec = tmp_path / "_internal" / "cv2"
    codec.mkdir()
    (codec / "opencv_videoio_ffmpeg4100_64.dll").write_bytes(b"synthetic")
    results = build_windows.verify_build()
    assert results["ocr_licenses"] == "PASS" and results["no_video_codec"] == "FAIL"


def test_smoke_report_keeps_the_reason_but_not_the_paths():
    from packaged_smoke import safe_error

    for path in (r"C:\Users\Test Person\models\det.onnx", "/home/test person/models/det.onnx"):
        message = safe_error(ValueError(f"model file is broken: '{path}'"))
        assert message.startswith("ValueError: model file is broken")
        assert "person" not in message.lower() and "det.onnx" not in message


def test_windows_package_must_prove_scan_recognition():
    from scripts.verify_packaged_app import require_scan_ocr

    require_scan_ocr({"scanned_pdf_ocr": True}, "win32")
    require_scan_ocr({"scanned_pdf_ocr": "not-tested"}, "darwin")
    # Build servers do not run OCR at all; it is checked on a real machine.
    require_scan_ocr({"scanned_pdf_ocr": "not-tested"}, "win32", skipped=True)
    with pytest.raises(RuntimeError, match="no models"):
        require_scan_ocr({"scanned_pdf_ocr": "not-tested", "ocr_error": "no models"}, "win32")


def test_ocr_models_are_fetched_before_release_tests():
    source = (ROOT / "scripts/prepare_release_environment.py").read_text(encoding="utf-8")
    assert "fetch_indra_models.py" in source
