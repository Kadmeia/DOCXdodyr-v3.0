# -*- coding: utf-8 -*-
"""Подставной сайдкар для тестов Python-обёртки: ведёт себя по JSON-файлу режима.

Запуск: ``python fake_sidecar.py --mode-file <путь> <подкоманда> [аргументы сайдкара]``.
Режим (все поля необязательны):
  lines        - сырые строки stdout (печатаются как есть);
  exit         - код выхода (по умолчанию 0);
  wait_stdin   - секунды ожидания; поток stdin читается: ``cancel`` -> событие
                 E_CANCELLED и код 8, EOF -> код 8 без события;
  ignore_cancel- не реагировать на ``cancel`` (проверка жёсткого убийства);
  spawn_child  - запустить дочерний процесс-сон в той же группе, pid в записи;
  version      - объект для ``--version``;
  pipeline     - сценарий конвейера (prepare/transcribe/turns/bleep, см. ``run_pipeline``).
Сценарий ``pipeline``: ``duration_ms``, ``decoder``, ``isolation``, ``turns`` (содержимое
``work/turns.json``), ``fail`` ({подкоманда: {code, exit}}), ``hang`` (подкоманда, которая ждёт
``cancel``). Каждый вызов дописывается в ``<режим>.calls.jsonl``: подкоманда, argv, права work,
наличие и занятость ``owner.lock``, интервалы для ``bleep``.
Рядом с файлом режима пишется ``<режим>.record.json``: argv, строки stdin, признак EOF.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


def _arg(rest, name):
    return rest[rest.index(name) + 1] if name in rest else None


def _emit(**fields) -> None:
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def _lock_state(work: Path) -> dict:
    lock = work / "owner.lock"
    state = {"lock_exists": lock.exists(), "lock_held": None}
    if lock.exists() and os.name == "posix":
        import fcntl
        with open(lock, "r+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state["lock_held"] = False
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                state["lock_held"] = True
    return state


def run_pipeline(cfg: dict, rest: list, calls_path: Path) -> int:
    sub = rest[0]
    work_arg = _arg(rest, "--work")
    work = Path(work_arg) if work_arg else None
    call = {"sub": sub, "argv": rest}
    if work is not None and work.exists():
        call["work_mode"] = oct(work.stat().st_mode & 0o777)
        call.update(_lock_state(work))
    failure = (cfg.get("fail") or {}).get(sub)

    def finish(code: int) -> int:
        with open(calls_path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(call, ensure_ascii=False) + "\n")
        return code

    if cfg.get("hang") == sub:
        _emit(event="stage", name="asr")
        for raw in sys.stdin.buffer:
            if raw.decode("utf-8", "replace").strip() == "cancel":
                _emit(event="error", code="E_CANCELLED", message="cancelled", log_tail="", reason=None)
                return finish(8)
        return finish(8)
    if failure:
        _emit(event="error", code=failure["code"], message="failed", log_tail=failure.get("log_tail", ""),
              reason=failure.get("reason"))
        return finish(int(failure.get("exit", 70)))
    if sub == "prepare":
        _emit(event="progress", stage="prepare", percent=50)
        _emit(event="prepared", duration_ms=cfg.get("duration_ms", 60000), decoder=cfg.get("decoder", "native"),
              channels=2, sample_rate=44100)
    elif sub == "transcribe":
        _emit(event="isolation", mode=cfg.get("isolation", "sandbox-exec"), reason=None)
        _emit(event="stage", name="vad")
        _emit(event="progress", stage="asr", percent=None)
        _emit(event="stage", name="asr")
        _emit(event="progress", stage="asr", percent=40)
        _emit(event="stage", name="diarize")
        _emit(event="done", peak_rss_bytes=1, elapsed_ms=2, build="normal")
    elif sub == "turns":
        data = cfg["turns"]
        (work / "turns.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _emit(event="result", version=1, duration_ms=data.get("duration_ms", 0), turns_count=len(data["turns"]),
              speakers=data.get("speakers", []), path="turns.json")
    elif sub == "bleep":
        intervals = json.loads(Path(_arg(rest, "--intervals")).read_text(encoding="utf-8"))
        call["intervals"] = intervals
        Path(_arg(rest, "--out")).write_bytes(b"RIFFfake-bleeped-wav")
        _emit(event="progress", stage="bleep", percent=50)
        _emit(event="done", elapsed_ms=1, intervals=len(intervals))
    return finish(0)


def main() -> int:
    # На Windows stdout по умолчанию в ANSI-кодовой странице: события с кириллицей должны идти в UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    mode_path = Path(argv[argv.index("--mode-file") + 1])
    rest = argv[argv.index("--mode-file") + 2:]
    mode = json.loads(mode_path.read_text(encoding="utf-8")) if mode_path.exists() else {}
    record_path = mode_path.with_suffix(".record.json")
    record = {"argv": rest, "stdin_lines": [], "stdin_eof": False, "child_pid": None}

    def save() -> None:
        record_path.write_text(json.dumps(record), encoding="utf-8")

    if rest and rest[0] == "--version":
        out = mode.get("version", {"name": "docxdodyr-audio", "version": "1.0.0", "protocol": 1})
        print(json.dumps(out), flush=True)
        save()
        return int(mode.get("exit", 0))

    if mode.get("pipeline") and rest and rest[0] in ("prepare", "transcribe", "turns", "bleep"):
        return run_pipeline(mode["pipeline"], rest, mode_path.with_suffix(".calls.jsonl"))

    if mode.get("spawn_child"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        record["child_pid"] = child.pid
    save()

    cancelled = threading.Event()
    eof = threading.Event()

    def read_stdin() -> None:
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", "replace").strip()
            record["stdin_lines"].append(line)
            save()
            if line == "cancel" and not mode.get("ignore_cancel"):
                cancelled.set()
        record["stdin_eof"] = True
        save()
        eof.set()

    if mode.get("wait_stdin") or mode.get("ignore_cancel"):
        threading.Thread(target=read_stdin, daemon=True).start()
        deadline = time.monotonic() + float(mode.get("wait_stdin", 120))
        while time.monotonic() < deadline:
            if cancelled.is_set():
                print(json.dumps({"event": "error", "code": "E_CANCELLED",
                                  "message": "cancelled", "log_tail": "", "reason": None}), flush=True)
                return 8
            if eof.is_set():
                return 8
            time.sleep(0.02)

    for line in mode.get("lines", []):
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    save()
    return int(mode.get("exit", 0))


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # поток чтения stdin не должен ронять интерпретатор при выходе
