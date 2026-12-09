"""Generate audio_sidecar/licenses/RUST_CRATES.md from `cargo metadata`."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = ROOT / "audio_sidecar"
OUTPUT = CRATE_DIR / "licenses" / "RUST_CRATES.md"

HEADER = """# Rust-крейты сайдкара docxdodyr-audio

Список сформирован автоматически (`scripts/generate_rust_notices.py`) по `Cargo.lock`
и метаданным пакетов; не редактировать вручную. Для крейтов с двойной лицензией
(`OR`) применяется любой из вариантов.

| Крейт | Версия | Лицензия | Репозиторий |
| --- | --- | --- | --- |
"""


def render(metadata):
    packages = [p for p in metadata["packages"] if p.get("source")]
    rows = []
    for package in sorted(packages, key=lambda p: (p["name"], p["version"])):
        license_name = (package.get("license") or "").strip() or "не указана"
        repository = package.get("repository") or "—"
        rows.append(f"| {package['name']} | {package['version']} | {license_name} | {repository} |")
    return HEADER + "\n".join(rows) + "\n"


def load_metadata(crate_dir=CRATE_DIR):
    cargo = shutil.which("cargo")
    if not cargo:
        raise SystemExit("cargo not found in PATH")
    result = subprocess.run(
        [cargo, "metadata", "--format-version", "1", "--locked"],
        cwd=crate_dir, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"cargo metadata failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the file is out of date")
    args = parser.parse_args(argv)
    text = render(load_metadata())
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.is_file() else None
        if current != text:
            print(f"{OUTPUT.relative_to(ROOT).as_posix()} is out of date; run scripts/generate_rust_notices.py")
            return 1
        print("Rust crate notices: OK")
        return 0
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {OUTPUT.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
