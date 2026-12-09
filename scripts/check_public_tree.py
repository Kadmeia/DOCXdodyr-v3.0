"""Check that a source tree does not contain private test corpora or old paths."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIRS = {
    "1", "Тест", "тест 2", "тест 3", "manual_tests", "artifacts",
    "scratch", "outputs", "corpus", ".work_contract_2026",
    "dist", "build", "venv", ".release-audit",
}
# Hidden top-level directories allowed in a public tree; any other one
# (tool workspaces, local notes) is treated as private.
ALLOWED_HIDDEN_DIRS = {
    ".git", ".github", ".vscode", ".idea", ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
DOCUMENT_EXTENSIONS = {
    ".doc", ".docx", ".docm", ".xls", ".xlsx", ".xlsm", ".pdf",
    ".rtf", ".csv", ".ppt", ".pptx", ".zip", ".7z", ".rar",
    ".sqlite", ".db",
}
MEDIA_EXTENSIONS = {
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wma",
    ".amr", ".3gp", ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi",
    ".ts", ".mts", ".m2ts",
}
MEDIA_FIXTURES_DIR = ("tests", "fixtures", "audio", "media")
MEDIA_FIXTURE_MAX_BYTES = 256 * 1024
OLD_FOLDER = "DOCXdodyr2.2"


def check() -> list[str]:
    problems = []
    for name in sorted(PRIVATE_DIRS):
        if (ROOT / name).exists():
            problems.append(f"private directory present: {name}")
    for entry in sorted(ROOT.iterdir()):
        if (entry.is_dir() and entry.name.startswith(".")
                and entry.name not in ALLOWED_HIDDEN_DIRS and not entry.name.startswith(".venv")):
            problems.append(f"private directory present: {entry.name}")
    for name in ("source_files", "test_data", "output_files"):
        if (ROOT / "tests" / name).exists():
            problems.append(f"generated tests directory present: tests/{name}")
    if list((ROOT / "tests").glob("fresh_corpus*")):
        problems.append("private test corpus present")
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts:
            continue
        relative = path.relative_to(ROOT)
        if path.suffix.lower() in DOCUMENT_EXTENSIONS:
            problems.append(f"document present: {relative}")
        if path.suffix.lower() in MEDIA_EXTENSIONS:
            in_fixtures = relative.parts[:4] == MEDIA_FIXTURES_DIR
            try:
                too_big = path.stat().st_size > MEDIA_FIXTURE_MAX_BYTES
            except OSError:
                too_big = True
            if not in_fixtures or too_big:
                problems.append(f"media present: {relative.as_posix()}")
        if path.suffix.lower() in {".py", ".md", ".txt", ".json", ".yml", ".yaml", ".toml", ".bat", ".command", ".spec"}:
            try:
                content = path.read_text(encoding="utf-8")
            except (UnicodeError, OSError):
                continue
            if OLD_FOLDER in content and path != Path(__file__).resolve():
                problems.append(f"old absolute path present: {relative}")
    return problems


if __name__ == "__main__":
    failures = check()
    for failure in failures:
        print(failure)
    print(f"Public tree: {'FAILED' if failures else 'OK'}")
    sys.exit(bool(failures))
