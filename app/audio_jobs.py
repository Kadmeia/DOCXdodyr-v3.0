# -*- coding: utf-8 -*-
"""Очередь заданий вкладки «Аудио и видео» (раздел 6.6 ТЗ).

Одна рабочая нить, FIFO, не больше 50 заданий. Состояние — только в памяти и без путей:
в JS уходят имена файлов без каталога и непрозрачные `job_id`/`result_id`. Стадия
обезличивания берёт токен `UnifiedOperationManager` (с ожиданием, без UI-предупреждений);
на время распознавания токен не держится. Отмена у каждой задачи своя (`threading.Event`) и
не затрагивает обезличивание документов.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Optional

import audio_pipeline
from audio_pipeline import AudioJob, JobResult, PipelineError

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = (
    "wav", "mp3", "m4a", "aac", "flac", "ogg", "oga", "opus", "wma", "amr", "3gp",
    "mp4", "m4v", "mov", "mkv", "webm", "avi", "ts", "mts", "m2ts",
)
VIDEO_EXTENSIONS = ("mp4", "m4v", "mov", "mkv", "webm", "avi", "ts", "mts", "m2ts")

MAX_JOBS = 50
MAX_FINISHED = 50
MAX_RESULTS = 200
PUSH_INTERVAL_SECONDS = 0.25
GATE_POLL_SECONDS = 0.5
SHUTDOWN_JOIN_SECONDS = 5.0

OPERATION_TYPE = "audio_anonymize"
OPERATION_DESCRIPTION = "Обезличивание расшифровки"

LABEL_QUEUED = "В очереди"
LABEL_WAITING = "Ожидает завершения обезличивания документов"
LABEL_DONE = "Готово"
LABEL_CANCELLED = "Отменено"
WARNING_VIDEO = "Из видео будет сохранена только звуковая дорожка (WAV)."
WARNING_NO_ISOLATION = ("Сетевая изоляция недоступна на этом компьютере. Распознавание выполняется "
                        "локально, но защита от сети не гарантируется.")

DEFAULT_OPTIONS = {
    "mode": "text",
    "formats": {"docx": True, "md": True, "txt": False},
    "decoder": True,
    "report": {"md": True, "txt": False},
}

_STAGE_LABELS = {
    "preparing": audio_pipeline.LABEL_PREPARING,
    "recognizing": audio_pipeline.LABEL_RECOGNIZING,
    "waiting": LABEL_WAITING,
    "analyzing": audio_pipeline.LABEL_ANALYZING,
    "writing": audio_pipeline.LABEL_WRITING,
}
# Переходы только вперёд; waiting и analyzing — одна ступень (waiting стоит перед analyzing).
_RANK = {"queued": 0, "preparing": 1, "recognizing": 2, "analyzing": 3, "waiting": 3, "writing": 4}
_TERMINAL = ("done", "error", "cancelled")


class ResultEntry(NamedTuple):
    audio_json: Optional[Path]
    folder: Path


def normalize_options(raw: Any, base: Optional[dict] = None) -> dict:
    """Проверенные и дополненные значениями `base` опции. Ошибка — `PipelineError("E_OPTIONS")`."""
    base = base or DEFAULT_OPTIONS
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PipelineError("E_OPTIONS")
    mode = raw.get("mode", base["mode"])
    if mode not in ("text", "audio"):
        raise PipelineError("E_OPTIONS")

    def flags(key: str, names: tuple) -> dict:
        value = raw.get(key)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise PipelineError("E_OPTIONS")
        return {name: bool(value.get(name, base[key][name])) for name in names}

    formats = flags("formats", ("docx", "md", "txt"))
    report = flags("report", ("md", "txt"))
    if mode == "text" and not any(formats.values()):
        raise PipelineError("E_OPTIONS")
    return {"mode": mode, "formats": formats, "decoder": bool(raw.get("decoder", base["decoder"])),
            "report": report}


def _extension(path: Path) -> str:
    return path.suffix.lower().lstrip(".")


class _Job:
    def __init__(self, job_id: str, path: Path, options: dict):
        self.id = job_id
        self.path = path
        self.name = path.name
        self.options = options
        self.status = "queued"
        self.label = LABEL_QUEUED
        self.percent = 0
        self.indeterminate = False
        self.warnings: list[str] = []
        self.error: Optional[dict] = None
        self.result_id: Optional[str] = None
        self.files: list[str] = []
        self.isolation = "none"
        self.cancel = threading.Event()

    def view(self) -> dict:
        return {
            "id": self.id, "name": self.name, "mode": self.options["mode"], "status": self.status,
            "stage_label": self.label, "percent": self.percent, "indeterminate": self.indeterminate,
            "warnings": list(self.warnings),
            "error": dict(self.error) if self.error else None,
            "result_id": self.result_id, "files": list(self.files),
        }


class AudioJobQueue:
    def __init__(
        self,
        backend: Any,
        push: Optional[Callable[[dict], Any]] = None,
        *,
        runner: Optional[Callable[..., JobResult]] = None,
        open_folder: Optional[Callable[[Any], Any]] = None,
        options: Optional[dict] = None,
        throttle: float = PUSH_INTERVAL_SECONDS,
        gate_poll: float = GATE_POLL_SECONDS,
    ) -> None:
        self._backend = backend
        self._push = push
        self._runner = runner or audio_pipeline.run_job
        self._open_folder = open_folder
        self._throttle = throttle
        self._gate_poll = gate_poll
        self._options = normalize_options(options) if options else normalize_options({})
        self._cv = threading.Condition(threading.Lock())
        self._jobs: list[_Job] = []
        self._running: Optional[_Job] = None
        self._counter = 0
        self._thread: Optional[threading.Thread] = None
        self._stopping = False
        self._results: "collections.OrderedDict[str, ResultEntry]" = collections.OrderedDict()
        self._last_success_dir: Optional[Path] = None
        self._push_lock = threading.Lock()
        self._last_push = 0.0
        self._timer: Optional[threading.Timer] = None

    # ------------------------------------------------------------ опции

    def get_options(self) -> dict:
        with self._cv:
            return normalize_options(self._options)

    def set_options(self, options: Any) -> dict:
        with self._cv:
            self._options = normalize_options(options, self._options)
            return normalize_options(self._options)

    # -------------------------------------------------------- публичный API

    def enqueue(self, paths: Iterable[Any], options: Optional[dict] = None) -> list[str]:
        """Ставит файлы в очередь; неподдерживаемые, отсутствующие и каталоги пропускаются.
        Возвращает идентификаторы принятых заданий (сверх лимита задания не принимаются)."""
        with self._cv:
            effective = normalize_options(options, self._options) if options else normalize_options(self._options)
        accepted: list[str] = []
        with self._cv:
            if self._stopping:
                return []
            for raw in paths or []:
                try:
                    path = Path(raw)
                    usable = _extension(path) in AUDIO_EXTENSIONS and path.is_file()
                except (OSError, TypeError, ValueError):
                    continue
                if not usable:
                    continue
                if self._active_count() >= MAX_JOBS:
                    break
                self._counter += 1
                job = _Job(f"j{self._counter}", path, normalize_options(effective))
                if job.options["mode"] == "audio" and _extension(path) in VIDEO_EXTENSIONS:
                    job.warnings.append(WARNING_VIDEO)
                self._jobs.append(job)
                accepted.append(job.id)
            if accepted:
                self._ensure_worker()
                self._cv.notify_all()
        if accepted:
            self._notify()
        return accepted

    def cancel(self, job_id: Optional[str]) -> bool:
        with self._cv:
            if job_id is None:
                job = self._running
            else:
                job = next((j for j in self._jobs if j.id == job_id), None)
            if job is None or job.status in _TERMINAL:
                return False
            if job.status == "queued":
                self._finish_cancelled(job)
            else:
                job.cancel.set()
        self._notify()
        return True

    def state(self) -> dict:
        with self._cv:
            return {"running": self._running.id if self._running else None,
                    "jobs": [job.view() for job in self._jobs]}

    def resolve_result(self, result_id: Any) -> Optional[ResultEntry]:
        if not isinstance(result_id, str):
            return None
        with self._cv:
            return self._results.get(result_id)

    def register_protocol(self, audio_json: Any) -> str:
        path = Path(audio_json)
        with self._cv:
            return self._register(ResultEntry(path, path.parent))

    def startup_cleanup(self) -> int:
        """Чистка осиротевших work-папок (D12); ошибки не наружу."""
        try:
            return int(audio_pipeline.cleanup_orphan_work_dirs())
        except Exception as exc:
            logger.warning("Чистка рабочих папок аудио не выполнена (%s)", type(exc).__name__)
            return 0

    def startup(self) -> threading.Thread:
        thread = threading.Thread(target=self.startup_cleanup, name="audio-startup-cleanup", daemon=True)
        thread.start()
        return thread

    def shutdown(self) -> None:
        with self._cv:
            already = self._stopping
            self._stopping = True
            for job in self._jobs:
                if job.status == "queued":
                    self._finish_cancelled(job)
            if self._running is not None:
                self._running.cancel.set()
            thread = self._thread
            self._cv.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(SHUTDOWN_JOIN_SECONDS)
        with self._push_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        if not already:
            self._send()

    # ----------------------------------------------------------- внутреннее

    def _active_count(self) -> int:
        return sum(1 for job in self._jobs if job.status not in _TERMINAL)

    def _ensure_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, name="audio-job-queue", daemon=True)
            self._thread.start()

    def _register(self, entry: ResultEntry) -> str:
        for result_id, existing in self._results.items():
            if existing == entry:
                return result_id
        result_id = secrets.token_hex(8)
        self._results[result_id] = entry
        while len(self._results) > MAX_RESULTS:
            self._results.popitem(last=False)
        return result_id

    def _finish_cancelled(self, job: _Job) -> None:
        job.status = "cancelled"
        job.label = LABEL_CANCELLED
        job.indeterminate = False
        job.cancel.set()
        self._trim()

    def _trim(self) -> None:
        finished = [job for job in self._jobs if job.status in _TERMINAL]
        for job in finished[:max(0, len(finished) - MAX_FINISHED)]:
            self._jobs.remove(job)

    def _worker(self) -> None:
        while True:
            with self._cv:
                while not self._stopping and not any(j.status == "queued" for j in self._jobs):
                    self._cv.wait()
                if self._stopping:
                    return
                job = next(j for j in self._jobs if j.status == "queued")
                job.status = "preparing"
                job.label = _STAGE_LABELS["preparing"]
                self._running = job
            self._notify()
            self._execute(job)
            with self._cv:
                self._running = None
                drained = not any(j.status == "queued" for j in self._jobs)
                folder = self._last_success_dir if drained else None
                if drained:
                    self._last_success_dir = None
            self._notify()
            if folder is not None:
                self._open_result_folder(folder)

    def _open_result_folder(self, folder: Path) -> None:
        if not getattr(self._backend, "open_output_folder", True):
            return
        try:
            opener = self._open_folder
            if opener is None:
                import app_paths
                opener = app_paths.open_folder_in_file_manager
            opener(folder)
        except Exception as exc:
            logger.warning("Не удалось открыть папку результата (%s)", type(exc).__name__)

    def _execute(self, job: _Job) -> None:
        options = job.options
        audio_job = AudioJob(
            input_path=job.path, backend=self._backend, mode=options["mode"],
            formats=dict(options["formats"]), decoder=options["decoder"], report=dict(options["report"]),
            analysis_gate=self._gate)
        result: Optional[JobResult] = None
        failure: Optional[PipelineError] = None
        try:
            result = self._runner(audio_job, job.cancel, lambda *a, **k: self._report(job, *a, **k))
        except PipelineError as exc:
            failure = exc
        except Exception as exc:
            logger.warning("Внутренняя ошибка очереди аудио (%s)", type(exc).__name__)
            failure = PipelineError("E_INTERNAL")
        with self._cv:
            if failure is not None:
                if failure.code == "E_CANCELLED" or job.cancel.is_set():
                    self._finish_cancelled(job)
                else:
                    job.status = "error"
                    job.error = {"code": failure.code, "message": failure.user_message}
                    job.label = failure.user_message
                    job.indeterminate = False
                    self._trim()
            else:
                self._finish_done(job, result)

    def _finish_done(self, job: _Job, result: Optional[JobResult]) -> None:
        job.status = "done"
        job.label = LABEL_DONE
        job.percent = 100
        job.indeterminate = False
        if result is not None:
            job.files = [Path(p).name for p in result.files]
            for warning in result.warnings or []:
                if warning not in job.warnings:
                    job.warnings.append(warning)
            isolation = result.isolation or job.isolation
            if isolation == "none" and sys.platform == "win32" and WARNING_NO_ISOLATION not in job.warnings:
                job.warnings.append(WARNING_NO_ISOLATION)
            folder = Path(result.output_dir)
            audio_json = Path(result.audio_json) if result.audio_json else None
            job.result_id = self._register(ResultEntry(audio_json, folder))
            self._last_success_dir = folder
        self._trim()

    def _report(self, job: _Job, status: str, percent: Optional[int] = None, label: Optional[str] = None,
                **extra: Any) -> None:
        with self._cv:
            if job.status in _TERMINAL or status not in _RANK:
                return
            if _RANK[status] < _RANK.get(job.status, 0):
                return
            job.status = status
            job.label = label or _STAGE_LABELS.get(status, job.label)
            if isinstance(percent, int) and not isinstance(percent, bool):
                job.percent = max(job.percent, max(0, min(100, percent)))
                job.indeterminate = bool(extra.get("indeterminate"))
            elif "indeterminate" in extra:
                job.indeterminate = bool(extra["indeterminate"])
            if isinstance(extra.get("isolation"), str):
                job.isolation = extra["isolation"]
        self._notify()

    @contextlib.contextmanager
    def _gate(self, cancel: threading.Event, report: Callable[..., None]):
        """Токен операции на время обезличивания: ждёт освобождения (карточка `waiting`)."""
        manager = self._backend._ensure_op_manager()
        token = None
        waited = False
        try:
            while True:
                if cancel.is_set():
                    raise PipelineError("E_CANCELLED")
                token = manager.start_operation_token(OPERATION_TYPE, OPERATION_DESCRIPTION, notify=False)
                if token:
                    break
                if not waited:
                    waited = True
                    report("waiting", None, LABEL_WAITING)
                cancel.wait(self._gate_poll)
            yield
        except BaseException:
            if token:
                manager.finish_operation_token(token, "failed")
                token = None
            raise
        finally:
            if token:
                manager.finish_operation_token(token, "succeeded")

    # ---------------------------------------------------------------- push

    def _notify(self) -> None:
        if self._push is None:
            return
        with self._push_lock:
            now = time.monotonic()
            due = self._last_push + self._throttle
            if now < due:
                if self._timer is None:
                    self._timer = threading.Timer(due - now, self._fire)
                    self._timer.daemon = True
                    self._timer.start()
                return
            self._last_push = now
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        self._send()

    def _fire(self) -> None:
        with self._push_lock:
            self._timer = None
            self._last_push = time.monotonic()
        self._send()

    def _send(self) -> None:
        if self._push is None:
            return
        try:
            self._push(self.state())
        except Exception as exc:
            logger.debug("Push состояния аудио не доставлен (%s)", type(exc).__name__)


__all__ = ["AudioJobQueue", "AUDIO_EXTENSIONS", "VIDEO_EXTENSIONS", "ResultEntry", "normalize_options"]
