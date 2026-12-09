#!/usr/bin/env python3
"""Замер памяти и времени распознавания через сайдкар (prepare, transcribe, turns).

Запуск на машине разработчика, где есть ассеты аудио:

    DOCXDODYR_AUDIO_ASSETS=<audio> DOCXDODYR_AUDIO_SIDECAR=<docxdodyr-audio> \
        python scripts/measure_audio_pipeline.py <запись> [--out report.json]

Печатает JSON-отчёт: длительность записи, время каждой стадии, пиковую память сайдкара
и всего дерева процессов, число реплик и говорящих. В отчёт не попадают ни имя файла,
ни текст речи. Порог решения о нарезке длинных записей — 3 ГБ.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT)]

SPLIT_THRESHOLD_BYTES = 3 * 1024 ** 3


def _children_peak_bytes() -> int:
    """Пик RSS самого тяжёлого завершённого потомка (macOS — байты, Linux — КиБ)."""
    try:
        import resource
    except ImportError:  # Windows: модуля нет, пик по потомкам недоступен
        return 0
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return int(peak if sys.platform == "darwin" else peak * 1024)


def measure(source: Path) -> dict:
    import audio_sidecar

    work = Path(tempfile.mkdtemp(prefix="docxdodyr-measure-"))
    stages: dict = {}
    progress: dict = {"events": 0, "last_percent": None}
    cancel = threading.Event()

    def on_event(event: dict) -> None:
        if event.get("event") == "progress":
            progress["events"] += 1
            progress["last_percent"] = event.get("percent")

    try:
        audio_sidecar.check_sidecar()
        started = time.monotonic()
        prepared = audio_sidecar.prepare(source, work, on_event, cancel)
        stages["prepare_s"] = round(time.monotonic() - started, 2)
        wav_bytes = (work / "audio16k.wav").stat().st_size

        started = time.monotonic()
        done = audio_sidecar.transcribe(work, on_event, cancel)
        stages["transcribe_s"] = round(time.monotonic() - started, 2)

        started = time.monotonic()
        result = audio_sidecar.turns(work)
        stages["turns_s"] = round(time.monotonic() - started, 2)
        turns = json.loads((work / "turns.json").read_text(encoding="utf-8"))
        children_peak = _children_peak_bytes()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    duration_s = prepared.get("duration_ms", 0) / 1000
    total_s = round(sum(stages.values()), 2)
    sidecar_peak = int(done.get("peak_rss_bytes") or 0)
    speakers = [s for s in result.get("speakers", []) if s.get("index") is not None]
    return {
        "audio_duration_s": round(duration_s, 1),
        "decoder": prepared.get("decoder"),
        "wav16k_bytes": wav_bytes,
        "stages": stages,
        "total_s": total_s,
        "realtime_factor": round(duration_s / total_s, 1) if total_s else None,
        "asr_elapsed_ms": done.get("elapsed_ms"),
        "crispasr_build": done.get("build"),
        "peak_rss_bytes": sidecar_peak,
        "peak_rss_gb": round(sidecar_peak / 1024 ** 3, 2),
        "children_peak_rss_bytes": children_peak,
        "split_threshold_gb": SPLIT_THRESHOLD_BYTES // 1024 ** 3,
        "split_needed": max(sidecar_peak, children_peak) > SPLIT_THRESHOLD_BYTES,
        "turns_count": len(turns.get("turns", [])),
        "speakers_count": len(speakers),
        "progress_events": progress["events"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input", type=Path, help="аудио- или видеозапись")
    parser.add_argument("--out", type=Path, help="куда записать JSON-отчёт (иначе только stdout)")
    args = parser.parse_args(argv)
    if not args.input.is_file():
        print("Файл не найден", file=sys.stderr)
        return 2
    if not os.environ.get("DOCXDODYR_AUDIO_ASSETS") and not os.environ.get("DOCXDODYR_AUDIO_SIDECAR"):
        print("Задайте DOCXDODYR_AUDIO_ASSETS (и при необходимости DOCXDODYR_AUDIO_SIDECAR)", file=sys.stderr)
        return 2
    report = measure(args.input)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
