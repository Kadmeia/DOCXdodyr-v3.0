# -*- coding: utf-8 -*-
"""Конвейер одной задачи вкладки «Аудио» (раздел 6.5 ТЗ).

prepare → transcribe → turns → обезличивание → режим «Текст» (протокол, `.audio.json`,
дешифратор) или режим «Аудио» (интервалы → bleep → отчёт). Рабочая папка задачи — закрытый
каталог с `owner.lock`; удаляется в `finally`. Журнал не содержит текста речи, значений
замен и путей: только коды, стадии и числа.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

import app_paths
import audio_protocol
import audio_redaction
import audio_sidecar
from app_paths import temp_sibling
from audio_sidecar import SidecarError, user_message
from decoder_binding import publish_binding
from entity_registry import collect_document_forms

logger = logging.getLogger(__name__)

WORK_PREFIX = "docxdodyr-audio-"
LOCK_NAME = "owner.lock"
REMOVE_ATTEMPTS = 3
REMOVE_DELAY_SECONDS = 0.2
# Папка без owner.lock (сбой между созданием и блокировкой) считается осиротевшей не сразу.
LOCKLESS_ORPHAN_AGE_SECONDS = 600
PUBLISH_ATTEMPTS = 5
MAX_TURNS_BYTES = 512 * 1024 * 1024
MAX_SPEAKERS_WITHOUT_WARNING = 8
LONG_RECORDING_MS = 2 * 3600 * 1000

LABEL_PREPARING = "Подготовка звука"
LABEL_RECOGNIZING = "Распознавание речи"
LABEL_DIARIZING = "Разделение по говорящим"
LABEL_ANALYZING = "Поиск персональных данных"
LABEL_WRITING = "Сохранение результата"
LABEL_BLEEPING = "Замена участков звука"

WARNING_MANY_SPEAKERS = "Обнаружено больше 8 говорящих, разметка может быть неточной."
WARNING_LONG = "Запись длиннее двух часов, обработка займёт время."
REPORT_WARNING = ("Распознанный текст может содержать ошибки; часть персональных данных может быть "
                  "не найдена. Проверьте результат.")

Report = Callable[..., None]


class PipelineError(Exception):
    """Ошибка задачи: `code` из 9.5 (E_USAGE сайдкара показывается как E_INTERNAL)."""

    def __init__(self, code: str, reason: Optional[str] = None):
        super().__init__(code)
        self.code = code
        self.reason = reason

    @property
    def user_message(self) -> str:
        return user_message(self.code, self.reason)


@dataclass
class AudioJob:
    input_path: Path
    backend: Any
    mode: str = "text"
    formats: dict = field(default_factory=lambda: {"docx": True, "md": True, "txt": False})
    decoder: bool = True
    report: dict = field(default_factory=lambda: {"md": True, "txt": False})
    output_dir: Optional[Path] = None
    language: str = "ru"
    # Контекст-менеджер вокруг стадии обезличивания (очередь берёт здесь токен операции).
    analysis_gate: Optional[Callable[[threading.Event, Report], Any]] = None
    # Запуск обработки папки (audio_folder.FolderRun): общие метки, подпапка результата, общий дешифратор.
    folder: Any = None


@dataclass
class JobResult:
    mode: str
    output_dir: Path
    files: list = field(default_factory=list)
    group: Optional[str] = None
    audio_json: Optional[Path] = None
    entities_replaced: int = 0
    intervals: int = 0
    isolation: str = "none"
    warnings: list = field(default_factory=list)
    skipped: bool = False


# ------------------------------------------------------------ work и owner.lock

def _lock_file(handle) -> None:
    """Эксклюзивная блокировка без ожидания; занято → OSError."""
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_UN)
    except OSError:
        pass


class _Work:
    """Рабочая папка задачи (0700) с удерживаемым `owner.lock`."""

    def __init__(self) -> None:
        self.path = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
        self._lock = None
        try:
            if os.name == "posix":
                os.chmod(self.path, 0o700)
            handle = open(self.path / LOCK_NAME, "wb")
            handle.write(b"0")
            handle.flush()
            _lock_file(handle)
            self._lock = handle
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._lock is not None:
            _unlock_file(self._lock)
            with contextlib.suppress(OSError):
                self._lock.close()
            self._lock = None
        _remove_tree(self.path)


def _remove_tree(path: Path) -> bool:
    """`rmtree` с повторами: на Windows handle убитого процесса освобождается не сразу."""
    for attempt in range(REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < REMOVE_ATTEMPTS:
                time.sleep(REMOVE_DELAY_SECONDS)
    logger.warning("Не удалось удалить рабочую папку аудио-задачи")
    return False


def cleanup_orphan_work_dirs() -> int:
    """Удаляет осиротевшие `docxdodyr-audio-*` во временном каталоге (D12): блокировку
    `owner.lock` удалось взять без ожидания — хозяина нет. Возвращает число удалённых."""
    removed = 0
    base = Path(tempfile.gettempdir())
    try:
        candidates = [p for p in base.iterdir() if p.name.startswith(WORK_PREFIX)]
    except OSError:
        return 0
    for folder in candidates:
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            lock_path = folder / LOCK_NAME
            if not lock_path.exists():
                if time.time() - folder.stat().st_mtime < LOCKLESS_ORPHAN_AGE_SECONDS:
                    continue
                if _remove_tree(folder):
                    removed += 1
                continue
            with open(lock_path, "r+b") as handle:
                try:
                    _lock_file(handle)
                except OSError:
                    continue  # хозяин жив
                _unlock_file(handle)
            if _remove_tree(folder):
                removed += 1
        except OSError:
            continue
    return removed


# ------------------------------------------------------------------- вспомогательное

def _from_sidecar(exc: SidecarError) -> PipelineError:
    safe_msg = audio_sidecar.sanitize_log_tail(exc.message) if exc.message else ""
    logger.warning(
        "Сайдкар вернул ошибку %s (%s)%s",
        exc.code,
        exc.reason or "-",
        f": {safe_msg}" if safe_msg else "",
    )
    if exc.log_tail:
        logger.warning("Хвост журнала сайдкара: %s", exc.log_tail)
    return PipelineError(exc.display_code, exc.reason)


def _check_cancel(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise PipelineError("E_CANCELLED")


def _scaled(report: Report, status: str, low: int, high: int, label: Optional[str] = None):
    """Событие `progress` сайдкара → общий процент карточки в диапазоне [low, high]."""

    def handler(event: dict) -> None:
        if event.get("event") != "progress":
            return
        percent = event.get("percent")
        if isinstance(percent, bool) or not isinstance(percent, int):
            report(status, low, label, indeterminate=True)
            return
        percent = max(0, min(100, percent))
        report(status, low + (high - low) * percent // 100, label)

    return handler


def _ms(value: Any, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _load_turns(work: Path) -> dict:
    path = work / "turns.json"
    try:
        if path.stat().st_size > MAX_TURNS_BYTES:
            raise ValueError("turns.json too large")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Не удалось прочитать turns.json (%s)", type(exc).__name__)
        raise PipelineError("E_INTERNAL") from None
    if not isinstance(data, dict) or not isinstance(data.get("turns"), list):
        raise PipelineError("E_INTERNAL")
    clean = []
    for turn in data["turns"]:
        if (not isinstance(turn, dict) or not isinstance(turn.get("text"), str)
                or not isinstance(turn.get("from_ms"), int) or not isinstance(turn.get("to_ms"), int)):
            raise PipelineError("E_INTERNAL")
        speaker = turn.get("speaker")
        clean.append({
            "speaker": speaker if isinstance(speaker, int) and not isinstance(speaker, bool) else None,
            "from_ms": turn["from_ms"], "to_ms": turn["to_ms"], "text": turn["text"],
            "words": [w for w in (turn.get("words") or []) if isinstance(w, dict)],
        })
    return {"duration_ms": _ms(data.get("duration_ms")), "turns": clean}


def _warnings(source: Path, turns: list, duration_ms: int) -> list[str]:
    result = []
    if len({t["speaker"] for t in turns if t["speaker"] is not None}) > MAX_SPEAKERS_WITHOUT_WARNING:
        result.append(WARNING_MANY_SPEAKERS)
    if duration_ms > LONG_RECORDING_MS:
        result.append(WARNING_LONG)
    return result


def _speakers_summary(turns: list) -> list[dict]:
    """Участники по индексу; запись `index: None` — последней и только если такие реплики есть."""
    totals: dict = {}
    for turn in turns:
        entry = totals.setdefault(turn["speaker"], [0, 0])
        entry[0] += turn["to_ms"] - turn["from_ms"]
        entry[1] += 1
    indexes = sorted(i for i in totals if i is not None)
    if None in totals:
        indexes.append(None)
    return [{"index": i, "name": audio_protocol.default_name(i), "spoke_ms": totals[i][0], "turns": totals[i][1]}
            for i in indexes]


# --------------------------------------------------------------- обезличивание

def _anonymize(backend, text: str, state: dict):
    try:
        return backend.anonymize_transcript_text(text, state)
    except PipelineError:
        raise
    except Exception as exc:
        logger.warning("Сбой движка обезличивания (%s)", type(exc).__name__)
        raise PipelineError("E_PULLENTI") from None


def _safe_stem(backend, source: Path, state: dict) -> tuple[str, int]:
    try:
        return backend._safe_output_stem(
            source, state["mapping_dict"], state["entity_seen"], None, None, record_review=False)
    except Exception as exc:
        logger.warning("Сбой движка обезличивания имени файла (%s)", type(exc).__name__)
        raise PipelineError("E_PULLENTI") from None


def _init_engine(backend) -> None:
    try:
        ready = backend.init_pullenti()
    except Exception as exc:
        logger.warning("Не удалось инициализировать движок обезличивания (%s)", type(exc).__name__)
        raise PipelineError("E_PULLENTI") from None
    if not ready:
        raise PipelineError("E_PULLENTI")


# ------------------------------------------------------------------ публикация

class _Published:
    """Опубликованные файлы группы: при ошибке или отмене группа убирается целиком."""

    def __init__(self) -> None:
        self.paths: list[tuple[Path, Optional[Path]]] = []

    def add(self, path: Path, staged: Optional[Path] = None) -> None:
        self.paths.append((path, staged))

    def rollback(self) -> None:
        """Файлы с временной копией возвращаются на её место (для повторной попытки с другим
        номером), остальные удаляются."""
        for path, staged in reversed(self.paths):
            try:
                if staged is not None and not os.path.lexists(staged):
                    os.rename(path, staged)
                else:
                    path.unlink()
            except OSError:
                with contextlib.suppress(OSError):
                    path.unlink()
        self.paths.clear()


def _publish(tmp: Path, final: Path, published: _Published) -> Path:
    result = audio_protocol.publish_no_overwrite(tmp, final)
    published.add(result, tmp)
    return result


def _discard(paths) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            Path(path).unlink()


def _build_documents(job: AudioJob, turns: list, meta: dict, out_dir: Path, staging: list) -> list[tuple[str, Path]]:
    """Документы протокола во временных файлах рядом с результатом: [(расширение, tmp)]."""
    names = {}
    built = []
    for ext, enabled in ((".docx", job.formats.get("docx")), (".md", job.formats.get("md")),
                         (".txt", job.formats.get("txt"))):
        if not enabled:
            continue
        tmp = temp_sibling(out_dir / ("protocol" + ext), ext)
        staging.append(tmp)
        if ext == ".docx":
            audio_protocol.build_docx(turns, names, meta, tmp)
        elif ext == ".md":
            tmp.write_text(audio_protocol.build_markdown(turns, names, meta), encoding="utf-8")
        else:
            tmp.write_text(audio_protocol.build_txt(turns, names, meta), encoding="utf-8")
        built.append((ext, tmp))
    return built


def _publish_text_group(job, cancel, out_dir, stem, documents, audio_data, mapping_dict, forms,
                        entities, published, report) -> tuple[str, list[Path], Path]:
    folder = job.folder
    """Публикует группу «Текст»; при гонке имён повторяет с новым номером."""
    for _ in range(PUBLISH_ATTEMPTS):
        group = audio_protocol.next_free_group(out_dir, stem, " – протокол")
        doc_paths: list[Path] = []
        try:
            for ext, tmp in documents:
                _check_cancel(cancel)
                doc_paths.append(_publish(Path(tmp), out_dir / (group + ext), published))
            decoder_name = None
            if folder is not None:
                pass  # общий дешифратор ведёт запуск папки (commit ниже)
            elif job.decoder and entities > 0:
                _check_cancel(cancel)
                decoder_path = out_dir / (group + audio_protocol.DECODER_SUFFIX)
                if os.path.lexists(decoder_path):
                    raise FileExistsError(str(decoder_path))
                from backend_api import save_decoder_atomic
                save_decoder_atomic(decoder_path, mapping_dict)
                published.add(decoder_path)
                run_id = "audio-" + uuid.uuid4().hex[:16]
                document_forms = {str(p.resolve()): forms for p in doc_paths}
                publish_binding(decoder_path, doc_paths, run_id, document_forms=document_forms)
                decoder_name = decoder_path.name
            _check_cancel(cancel)
            data = dict(audio_data, group=group, documents=[p.name for p in doc_paths], decoder=decoder_name)
            if folder is not None and job.decoder:
                data["shared_decoder"] = folder.shared_descriptor(out_dir)
            audio_path = out_dir / (group + ".audio.json")
            if os.path.lexists(audio_path):
                raise FileExistsError(str(audio_path))
            audio_protocol.write_audio_json(audio_path, data)
            published.add(audio_path)
            audio_protocol.read_audio_json(audio_path)
            if folder is not None and job.decoder:
                _check_cancel(cancel)
                folder.commit(doc_paths, forms)
            files = doc_paths + ([out_dir / decoder_name] if decoder_name else []) + [audio_path]
            return group, files, audio_path
        except FileExistsError:
            published.rollback()
            continue
    raise PipelineError("E_OUT_WRITE")


# ------------------------------------------------------------------ режим «Аудио»

def _clock_ms(ms: int) -> str:
    seconds, millis = divmod(int(ms), 1000)
    hours, minutes, seconds = seconds // 3600, seconds % 3600 // 60, seconds % 60
    base = "%d:%02d:%02d" % (hours, minutes, seconds) if hours else "%02d:%02d" % (minutes, seconds)
    return "%s.%03d" % (base, millis)


def build_report(intervals: list, isolation: str, app_version: str, as_markdown: bool) -> str:
    """Отчёт без текста и ПДн: таблица интервалов, итоги, версия, изоляция, предупреждение."""
    total = sum(i.to_ms - i.from_ms for i in intervals)
    rows = [("№", "Начало", "Конец", "Длительность, мс", "Категория", "Точность")]
    for number, item in enumerate(intervals, 1):
        rows.append((str(number), _clock_ms(item.from_ms), _clock_ms(item.to_ms), str(item.to_ms - item.from_ms),
                     item.category, "точно" if item.exact else "весь отрезок"))
    footer = [
        "Интервалов: %d" % len(intervals),
        "Запикано всего: %s" % _clock_ms(total),
        "Версия приложения: %s" % app_version,
        "Сетевая изоляция: %s" % isolation,
        REPORT_WARNING,
    ]
    if as_markdown:
        lines = ["# Отчёт о запикивании", "", "| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
        lines += ["| " + " | ".join(row) + " |" for row in rows[1:]]
        lines += [""] + ["- " + line for line in footer[:-1]] + ["", "_%s_" % footer[-1], ""]
    else:
        lines = ["Отчёт о запикивании", ""]
        lines += ["\t".join(row) for row in rows]
        lines += [""] + footer + [""]
    return "\n".join(lines)


def _next_audio_names(out_dir: Path, stem: str, report_exts: list[str]) -> tuple[str, str]:
    """Общий номер группы для `<stem> – запикано[ N].wav` и `<stem> – отчёт[ N].md|txt`."""
    number = 1
    while True:
        suffix = "" if number == 1 else " %d" % number
        names = [f"{stem} – запикано{suffix}.wav"] + [f"{stem} – отчёт{suffix}{ext}" for ext in (".md", ".txt")]
        if not any(os.path.lexists(out_dir / name) for name in names):
            return f"{stem} – запикано{suffix}", f"{stem} – отчёт{suffix}"
        number += 1


def _publish_audio_group(cancel, out_dir, stem, wav_tmp, reports, published) -> list[Path]:
    for _ in range(PUBLISH_ATTEMPTS):
        wav_base, report_base = _next_audio_names(out_dir, stem, [])
        files: list[Path] = []
        try:
            _check_cancel(cancel)
            files.append(_publish(Path(wav_tmp), out_dir / (wav_base + ".wav"), published))
            for ext, tmp in reports:
                _check_cancel(cancel)
                files.append(_publish(Path(tmp), out_dir / (report_base + ext), published))
            return files
        except FileExistsError:
            published.rollback()
            continue
    raise PipelineError("E_OUT_WRITE")


# ------------------------------------------------------------------------ задача

def run_job(job: AudioJob, cancel_event: Optional[threading.Event], report: Optional[Report]) -> JobResult:
    """Выполняет одну задачу; ошибки — `PipelineError` (в т. ч. `E_CANCELLED`).

    `report(status, percent=None, label=None, **extra)`: статус по 9.2, процент общей карточки
    (`None` — не менять), `indeterminate=True` при неизвестном прогрессе, `isolation` — режим
    изоляции из события сайдкара."""
    cancel = cancel_event or threading.Event()
    if report is None:
        def report(*_args, **_kwargs):
            return None
    source = Path(job.input_path)
    if job.mode not in ("text", "audio"):
        raise PipelineError("E_INTERNAL")
    if job.mode == "text" and not any((job.formats or {}).get(k) for k in ("docx", "md", "txt")):
        raise PipelineError("E_OPTIONS")
    _check_cancel(cancel)
    if not source.is_file():
        raise PipelineError("E_INPUT_MISSING")

    published = _Published()
    staging: list[Path] = []
    work: Optional[_Work] = None
    succeeded = False
    try:
        folder = job.folder
        out_dir = None
        if folder is None:
            out_dir = Path(job.output_dir) if job.output_dir else app_paths.resolve_audio_output_dir(source)
            out_dir.mkdir(parents=True, exist_ok=True)
        report("preparing", 0, LABEL_PREPARING)
        audio_sidecar.check_sidecar()
        if folder is not None and folder.continue_existing:
            # «Продолжить комплект»: готовая запись пропускается до распознавания.
            with (job.analysis_gate(cancel, report) if job.analysis_gate else contextlib.nullcontext()):
                _check_cancel(cancel)
                _init_engine(job.backend)
                skip_dir = folder.out_dir_for(job.backend, source, create=False)
                stem, _ = _safe_stem(job.backend, source, folder.state)
                if folder.has_result(skip_dir, stem, job.mode):
                    report("done", 100, "Готово")
                    succeeded = True
                    return JobResult(mode=job.mode, output_dir=skip_dir, skipped=True)
        cleanup_orphan_work_dirs()
        work = _Work()
        wdir = work.path
        logger.info("Аудио-задача: режим %s", job.mode)

        prepared = audio_sidecar.prepare(source, wdir, _scaled(report, "preparing", 0, 5, LABEL_PREPARING), cancel)
        decoder = prepared.get("decoder") if prepared.get("decoder") in ("native", "ffmpeg") else "native"
        _check_cancel(cancel)

        isolation = {"mode": "none"}
        label = {"value": LABEL_RECOGNIZING}

        def on_transcribe(event: dict) -> None:
            kind = event.get("event")
            if kind == "isolation" and isinstance(event.get("mode"), str):
                isolation["mode"] = event["mode"]
                report("recognizing", None, label["value"], isolation=event["mode"])
            elif kind == "stage":
                label["value"] = LABEL_DIARIZING if event.get("name") == "diarize" else LABEL_RECOGNIZING
                report("recognizing", None, label["value"])
            elif kind == "progress":
                percent = event.get("percent")
                if isinstance(percent, bool) or not isinstance(percent, int):
                    report("recognizing", 5, label["value"], indeterminate=True)
                else:
                    report("recognizing", 5 + 75 * max(0, min(100, percent)) // 100, label["value"])

        report("recognizing", 5, LABEL_RECOGNIZING)
        audio_sidecar.transcribe(wdir, on_transcribe, cancel, language=job.language)
        _check_cancel(cancel)

        audio_sidecar.turns(wdir)
        transcript = _load_turns(wdir)
        turns = transcript["turns"]
        duration_ms = _ms(prepared.get("duration_ms")) or transcript["duration_ms"]
        if job.mode != "text" and duration_ms <= 0:
            logger.warning("Длительность записи неизвестна")
            raise PipelineError("E_INTERNAL")
        report("analyzing", 80, LABEL_ANALYZING)
        _check_cancel(cancel)

        gate = job.analysis_gate(cancel, report) if job.analysis_gate else contextlib.nullcontext()
        with gate:
            _check_cancel(cancel)
            report("analyzing", 82, LABEL_ANALYZING)
            _init_engine(job.backend)
            if folder is not None:
                out_dir = folder.out_dir_for(job.backend, source)
            result = _analyze_and_write(
                job, cancel, report, source, out_dir, wdir, turns, duration_ms, decoder,
                isolation["mode"], published, staging)
        result.warnings = _warnings(source, turns, duration_ms)
        result.isolation = isolation["mode"]
        report("done", 100, "Готово")
        succeeded = True
        return result
    except PipelineError:
        raise
    except SidecarError as exc:
        raise _from_sidecar(exc) from None
    except audio_protocol.ProtocolError as exc:
        logger.warning("Ошибка протокола: %s", exc.code)
        raise PipelineError("E_INTERNAL") from None
    except OSError as exc:
        logger.warning("Ошибка файловой системы (%s)", type(exc).__name__)
        raise PipelineError("E_NO_SPACE" if getattr(exc, "errno", None) == 28 else "E_OUT_WRITE") from None
    except Exception as exc:
        logger.warning("Внутренняя ошибка аудио-задачи (%s)", type(exc).__name__)
        raise PipelineError("E_INTERNAL") from None
    finally:
        if not succeeded:
            published.rollback()
        _discard(staging)
        if work is not None:
            work.close()


def _analyze_and_write(job, cancel, report, source, out_dir, wdir, turns, duration_ms, decoder,
                       isolation, published, staging) -> JobResult:
    backend = job.backend
    if job.folder is not None:
        state = job.folder.state
        mapping_dict, entity_seen = state["mapping_dict"], state["entity_seen"]
    else:
        mapping_dict: dict = {}
        entity_seen: dict = {}
        state = {"mapping_dict": mapping_dict, "entity_seen": entity_seen}
    total = max(1, len(turns))
    text_mode = job.mode == "text"
    intervals: list = []
    new_turns: list = []
    replaced = 0
    turn_replaced = 0

    with collect_document_forms() as forms:
        stem, name_count = _safe_stem(backend, source, state)
        replaced += name_count
        for number, turn in enumerate(turns):
            _check_cancel(cancel)
            report("analyzing", 82 + 13 * number // total, LABEL_ANALYZING)
            if text_mode:
                text, captures = _anonymize(backend, turn["text"], state)
                replaced += len(captures)
                new_turns.append({"speaker": turn["speaker"], "from_ms": turn["from_ms"],
                                  "to_ms": turn["to_ms"], "text": text})
                continue
            words_text, _spans = audio_redaction.turn_text_and_index(turn)
            _, captures = _anonymize(backend, words_text, state)
            turn_replaced += len(captures)
            try:
                intervals += audio_redaction.captures_to_intervals(turn, captures, mapping_dict, duration_ms)
                if audio_redaction.is_mixed_turn(turn):
                    _, full = _anonymize(backend, turn["text"], state)
                    turn_replaced += len(full)
                    whole = audio_redaction.whole_turn_interval(turn, full, mapping_dict, duration_ms)
                    if whole is not None:
                        intervals.append(whole)
            except audio_redaction.UnbleepableError:
                # часть ПДн остаётся без запикивания — WAV публиковать нельзя
                logger.warning("Замена вне длительности записи")
                raise PipelineError("E_INTERNAL") from None
    report("analyzing", 95, LABEL_ANALYZING)
    _check_cancel(cancel)

    import version
    if text_mode:
        report("writing", 95, LABEL_WRITING)
        meta = {"source_label": stem, "transcribed_on": date.today().isoformat(), "duration_ms": duration_ms}
        documents = _build_documents(job, new_turns, meta, out_dir, staging)
        audio_data = {
            "schema": audio_protocol.SCHEMA, "app_version": version.APP_VERSION,
            "source_label": stem, "transcribed_on": meta["transcribed_on"], "duration_ms": duration_ms,
            "language": job.language, "mode": "text", "group": "", "speakers": _speakers_summary(new_turns),
            "turns": new_turns, "documents": [], "decoder": None, "isolation": isolation,
            "entities_replaced": replaced,
        }
        group, files, audio_path = _publish_text_group(
            job, cancel, out_dir, stem, documents, audio_data, mapping_dict, dict(forms), replaced,
            published, report)
        return JobResult(mode="text", output_dir=out_dir.resolve(), files=files, group=group,
                         audio_json=audio_path, entities_replaced=replaced)

    merged = audio_redaction.merge_intervals(intervals)
    if turn_replaced and not merged:
        # замены найдены, а запикивать нечего — WAV с неприкрытыми ПДн публиковать нельзя
        logger.warning("Замены найдены, но интервалов запикивания нет")
        raise PipelineError("E_INTERNAL")
    intervals_path = wdir / "intervals.json"
    intervals_path.write_text(
        json.dumps([{"from_ms": i.from_ms, "to_ms": i.to_ms} for i in merged]), encoding="utf-8")
    report("writing", 95, LABEL_BLEEPING)
    wav_tmp = temp_sibling(out_dir / "bleeped.wav", ".wav")
    staging.append(wav_tmp)
    audio_sidecar.bleep(source, intervals_path, wav_tmp, wdir, decoder,
                        _scaled(report, "writing", 95, 99, LABEL_BLEEPING), cancel)
    _check_cancel(cancel)
    reports = []
    for ext, enabled, as_md in ((".md", job.report.get("md"), True), (".txt", job.report.get("txt"), False)):
        if enabled:
            tmp = temp_sibling(out_dir / ("report" + ext), ext)
            staging.append(tmp)
            tmp.write_text(build_report(merged, isolation, version.APP_VERSION, as_md), encoding="utf-8")
            reports.append((ext, tmp))
    files = _publish_audio_group(cancel, out_dir, stem, wav_tmp, reports, published)
    return JobResult(mode="audio", output_dir=out_dir.resolve(), files=files, intervals=len(merged),
                     entities_replaced=replaced)
