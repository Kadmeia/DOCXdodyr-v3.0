# -*- coding: utf-8 -*-
"""Запуск сайдкара docxdodyr-audio и разбор его событий (раздел 6.2 ТЗ).

Контракт: каждая строка stdout сайдкара — JSON-объект с полем ``event``. Неизвестные поля и
события игнорируются, невалидные строки отбрасываются без записи содержимого в журнал.
stdin сайдкара остаётся открытым всё время работы: строка ``cancel`` — отмена, EOF —
«родитель умер» (сайдкар завершается с кодом 8), поэтому Python не закрывает stdin до конца.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import app_paths
from log_sanitizer import sanitize_log_text

logger = logging.getLogger(__name__)

PROTOCOL = 1
SIDECAR_NAME = "docxdodyr-audio"
KILL_AFTER_SECONDS = 3.0
POLL_SECONDS = 0.05

KNOWN_EVENTS = frozenset({"progress", "stage", "isolation", "prepared", "result", "done", "error"})
FINAL_EVENTS = frozenset({"prepared", "result", "done"})

EXIT_CODES = {
    2: "E_USAGE",
    3: "E_INPUT_MISSING",
    4: "E_DECODE",
    5: "E_NO_AUDIO",
    6: "E_NO_SPEECH",
    7: "E_ASR_FAILED",
    8: "E_CANCELLED",
    9: "E_ASSETS",
    10: "E_OUT_WRITE",
    70: "E_INTERNAL",
}

_INTERNAL_TEXT = "Внутренняя ошибка. Подробности в журнале."
USER_MESSAGES = {
    "E_INPUT_MISSING": "Файл не найден или недоступен.",
    "E_DECODE": "Не удалось прочитать запись. Попробуйте другой формат.",
    "E_NO_AUDIO": "В файле нет звуковой дорожки.",
    "E_NO_SPEECH": "Речь в записи не найдена.",
    "E_ASR_FAILED": "Не удалось распознать речь. Подробности в журнале.",
    "E_ASSETS": "Компоненты распознавания не найдены. Переустановите приложение.",
    "E_ISOLATION": "Не удалось включить сетевую изоляцию, запуск отменён.",
    "E_NO_SPACE": "Не хватает места на диске.",
    "E_OUT_WRITE": "Не удалось записать результат.",
    "E_TOO_LONG": "Запись слишком длинная: результат превышает 4 ГБ.",
    "E_PULLENTI": "Не удалось обезличить текст.",
    "E_PROTOCOL_FILE": "Файл не является протоколом DOCXdodyr или повреждён.",
    "E_NAMES": "Имена участников должны быть разными и не длиннее 80 символов.",
    "E_OPTIONS": "Выберите хотя бы один формат.",
    "E_CANCELLED": "Отменено.",
    "E_INTERNAL": _INTERNAL_TEXT,
}
USER_MESSAGES_BY_REASON = {
    ("E_ASSETS", "media_foundation"): (
        "В этой редакции Windows нет компонентов мультимедиа. "
        "Установите Media Feature Pack из параметров Windows."
    ),
    ("E_ASSETS", "non_ascii_path"): (
        "Путь к временной папке или приложению содержит символы, которые не поддерживает модуль "
        "распознавания. Установите приложение в папку с латинскими буквами в пути."
    ),
    ("E_ASR_FAILED", "dll_not_found"): (
        "Не найдены системные библиотеки распознавания речи (Microsoft Visual C++ Redistributable x64). "
        "Переустановите приложение или установите пакет VC++ Redistributable."
    ),
    ("E_ASR_FAILED", "dll_init_failed"): (
        "Не удалось инициализировать модуль распознавания речи в среде Windows. "
        "Подробности в журнале."
    ),
    ("E_ASR_FAILED", "access_violation"): (
        "Модуль распознавания речи завершился аварийно (сбой библиотек C++ Runtime или памяти). "
        "Обновите Microsoft Visual C++ Redistributable x64 и перезапустите приложение."
    ),
    ("E_ASR_FAILED", "bad_image"): (
        "Повреждена или несовместима библиотека модуля распознавания речи. Переустановите приложение."
    ),
    ("E_ASR_FAILED", "illegal_instruction"): (
        "Процессор не поддерживает инструкции, требуемые модулем распознавания речи."
    ),
    ("E_ASR_FAILED", "access_denied"): (
        "Операционная система заблокировала запуск модуля распознавания речи. Подробности в журнале."
    ),
}


def user_message(code: str, reason: Optional[str] = None) -> str:
    """Русский текст для UI по коду (раздел 9.5). E_USAGE и неизвестные коды — как E_INTERNAL."""
    if (code, reason) in USER_MESSAGES_BY_REASON:
        return USER_MESSAGES_BY_REASON[(code, reason)]
    return USER_MESSAGES.get(code, _INTERNAL_TEXT)


_ABS_PATH_RE = re.compile(r"(?<![\w.])(?:[A-Za-z]:[\\/]|/)[^\s\"'<>|]*")


def sanitize_log_tail(text: Any) -> str:
    """Журнал crispasr в `log_tail` может содержать пути (в т. ч. профиль пользователя): пути вырезаются."""
    if not isinstance(text, str):
        return ""
    cleaned = sanitize_log_text(text)
    return _ABS_PATH_RE.sub("[PATH]", cleaned)


class SidecarError(Exception):
    """Ошибка сайдкара. `code` — код из 5.5, `message` — английский текст события,
    `log_tail` — очищенный от путей хвост журнала (для диагностики, не для показа как есть)."""

    def __init__(self, code: str, message: str = "", log_tail: str = "", reason: Optional[str] = None):
        super().__init__(code)
        self.code = code
        self.message = message
        self.log_tail = sanitize_log_tail(log_tail)
        self.reason = reason

    @property
    def display_code(self) -> str:
        """E_USAGE — ошибка программы, пользователю показывается как E_INTERNAL."""
        return "E_INTERNAL" if self.code == "E_USAGE" or self.code not in USER_MESSAGES else self.code

    @property
    def user_message(self) -> str:
        return user_message(self.code, self.reason)

    def __str__(self) -> str:  # без путей и без речи
        return f"{self.code}: {self.message}" if self.message else self.code


def _base_command() -> list[str]:
    path = app_paths.get_audio_sidecar_path()
    if path is None:
        raise SidecarError("E_ASSETS", "sidecar executable not found")
    return [str(path)]


def _sidecar_env(work: Optional[os.PathLike[str] | str]) -> dict[str, str]:
    """Минимальное окружение сайдкара (раздел 5): не наследуем окружение приложения."""
    tmp = None
    if work is not None:
        tmp = Path(work) / "tmp"
        try:
            tmp.mkdir(parents=True, exist_ok=True)
        except OSError:
            tmp = None
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
        env = {
            "SystemRoot": system_root,
            "SystemDrive": os.environ.get("SystemDrive", system_root[:2]),
            "windir": system_root,
            "PATH": str(Path(system_root) / "System32"),
        }
        if tmp is not None:
            env["TEMP"] = env["TMP"] = str(tmp)
        return env
    env = {"PATH": "/usr/bin:/bin", "LANG": "ru_RU.UTF-8"}
    if tmp is not None:
        env["TMPDIR"] = str(tmp)
    return env


class SidecarRun:
    """Один запуск сайдкара: читает события, обрабатывает отмену, возвращает итоговое событие."""

    def __init__(
        self,
        cmd: Sequence[str],
        cancel_event: Optional[threading.Event],
        on_event: Optional[Callable[[dict], None]],
        *,
        env: Optional[dict[str, str]] = None,
        kill_after: float = KILL_AFTER_SECONDS,
    ):
        self.cmd = [str(part) for part in cmd]
        self.cancel_event = cancel_event or threading.Event()
        self.on_event = on_event
        self.env = env
        self.kill_after = kill_after
        self._final: Optional[dict] = None
        self._error: Optional[dict] = None

    # -- чтение stdout ----------------------------------------------------
    def _handle_line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return
        try:
            event = json.loads(text)
        except ValueError:
            logger.debug("Строка вывода сайдкара не является JSON и пропущена")
            return
        if not isinstance(event, dict) or event.get("event") not in KNOWN_EVENTS:
            return
        kind = event["event"]
        if kind == "error":
            self._error = event
        elif kind in FINAL_EVENTS:
            self._final = event
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception as exc:  # обработчик UI не должен ронять запуск
                logger.warning("Обработчик события сайдкара завершился ошибкой: %s", type(exc).__name__)

    def _reader(self, stream) -> None:
        try:
            for raw in stream:
                self._handle_line(raw)
        except (OSError, ValueError):
            pass

    # -- управление процессом --------------------------------------------
    def _popen(self) -> subprocess.Popen:
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            kwargs["start_new_session"] = True
        try:
            return subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
                **kwargs,
            )
        except OSError as exc:
            raise SidecarError("E_ASSETS", f"cannot start sidecar ({type(exc).__name__})") from exc

    def _send_cancel(self, proc: subprocess.Popen) -> None:
        try:
            proc.stdin.write(b"cancel\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def _kill_tree(self, proc: subprocess.Popen) -> None:
        if sys.platform == "win32":
            try:
                proc.kill()  # TerminateProcess: дерево умирает вместе с Job сайдкара
            except OSError:
                pass
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass

    def run(self) -> dict:
        proc = self._popen()
        reader = threading.Thread(target=self._reader, args=(proc.stdout,), daemon=True)
        reader.start()
        cancel_sent_at: Optional[float] = None
        killed = False
        try:
            while proc.poll() is None:
                if self.cancel_event.is_set():
                    now = time.monotonic()
                    if cancel_sent_at is None:
                        cancel_sent_at = now
                        self._send_cancel(proc)
                    elif not killed and now - cancel_sent_at >= self.kill_after:
                        self._kill_tree(proc)
                        killed = True
                try:
                    proc.wait(timeout=POLL_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            reader.join(timeout=5)
        finally:
            if proc.poll() is None:
                self._kill_tree(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if cancel_sent_at is not None or killed:
                self._kill_tree(proc)  # добить возможных потомков в группе
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        return self._result(proc.returncode, cancelled=self.cancel_event.is_set())

    def _result(self, returncode: int, *, cancelled: bool) -> dict:
        if self._error is not None:
            err = self._error
            raise SidecarError(
                str(err.get("code") or "E_INTERNAL"),
                str(err.get("message") or ""),
                err.get("log_tail") or "",
                err.get("reason") if isinstance(err.get("reason"), str) else None,
            )
        if returncode != 0:
            if cancelled:
                raise SidecarError("E_CANCELLED", "cancelled")
            raise SidecarError(EXIT_CODES.get(returncode, "E_INTERNAL"), f"sidecar exited with code {returncode}")
        if cancelled and self._final is None:
            raise SidecarError("E_CANCELLED", "cancelled")
        if self._final is None:
            raise SidecarError("E_INTERNAL", "sidecar finished without a final event")
        return self._final


# -- публичные операции ---------------------------------------------------


def hidden_window_kwargs() -> dict:
    """Аргументы subprocess: на Windows без консольного окна у оконного приложения."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _assets_args() -> list[str]:
    return ["--assets", str(app_paths.get_audio_dir())]


def _run(args: Sequence[str], work: Optional[os.PathLike[str] | str], cancel, on_event) -> dict:
    cmd = [*_base_command(), *args]
    return SidecarRun(cmd, cancel, on_event, env=_sidecar_env(work)).run()


def check_sidecar() -> dict:
    """`--version`, protocol == 1, наличие и целостность ассетов. Иначе SidecarError(E_ASSETS)."""
    cmd = [*_base_command(), "--version"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=15, check=False, stdin=subprocess.DEVNULL, env=_sidecar_env(None),
            **hidden_window_kwargs(),
        )
        info = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise SidecarError("E_ASSETS", f"cannot query sidecar version ({type(exc).__name__})") from exc
    if not isinstance(info, dict) or info.get("name") != SIDECAR_NAME or info.get("protocol") != PROTOCOL:
        raise SidecarError("E_ASSETS", "unsupported sidecar protocol")
    try:
        app_paths.verify_audio_manifest()
    except app_paths.AudioManifestError as exc:
        raise SidecarError("E_ASSETS", str(exc)) from exc
    except OSError as exc:
        raise SidecarError("E_ASSETS", f"assets unreadable ({type(exc).__name__})") from exc
    return info


def prepare(input, work, on_event=None, cancel=None, force_decoder: Optional[str] = None) -> dict:
    args = ["prepare", "--input", str(input), "--work", str(work), *_assets_args()]
    if force_decoder:
        args += ["--force-decoder", force_decoder]
    return _run(args, work, cancel, on_event)


def transcribe(work, on_event=None, cancel=None, language: str = "ru", threads: Optional[int] = None) -> dict:
    args = ["transcribe", "--work", str(work), *_assets_args(), "--language", language]
    if threads:
        args += ["--threads", str(int(threads))]
    return _run(args, work, cancel, on_event)


def turns(work) -> dict:
    return _run(["turns", "--work", str(work)], work, None, None)


def bleep(input, intervals, out, work, decoder, on_event=None, cancel=None) -> dict:
    args = [
        "bleep", "--input", str(input), "--intervals", str(intervals), "--out", str(out),
        "--work", str(work), *_assets_args(), "--force-decoder", str(decoder),
    ]
    return _run(args, work, cancel, on_event)
