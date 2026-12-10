# -*- coding: utf-8 -*-
"""Обработка папки с записями на вкладке «Аудио» (по образцу папочного режима документов).

Результаты кладутся в подпапку «Обезличенные записи» внутри выбранной папки, структура
вложенных папок повторяется (имена обезличиваются так же, как в документах), исходные
файлы не меняются. Для протоколов в корне выбранной папки ведётся один общий
дешифратор: одни и те же сущности получают одни и те же метки во всех записях.
«Продолжить существующий комплект» берёт прежний дешифратор и пропускает записи, у которых
результат уже есть.

Модуль не знает про очередь и интерфейс: очередь создаёт `FolderRun`, конвейер задаёт
вопросы «куда писать» и «что уже готово», а после публикации группы вызывает `commit`.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

OUTPUT_DIR_NAME = "Обезличенные записи"
DECODER_NAME = "Дешифратор.json"
# Папка с результатами документов в записях не нужна, но её содержимое тоже обходить не надо.
_SKIPPED_DIR_NAMES = (OUTPUT_DIR_NAME.casefold(), "обезличенные документы")
MAX_DEPTH = 32

# Один замок на запись общего дешифратора и на переименование участников: и то и другое
# переписывает привязку документов к дешифратору.
DECODER_LOCK = threading.RLock()


class FolderError(Exception):
    """Папку нельзя обработать; текст показывается пользователю как есть."""


def collect_media_files(root: Path, extensions: Iterable[str]) -> list[Path]:
    """Записи и видео внутри `root` (с вложенными папками), без ссылок, скрытых и служебных."""
    allowed = {"." + ext.lower().lstrip(".") for ext in extensions}
    root = Path(root).resolve()
    found: list[Path] = []
    visited: set = set()

    def visit(directory: Path, depth: int) -> None:
        if depth > MAX_DEPTH:
            return
        try:
            stat = os.stat(directory, follow_symlinks=False)
            identity: Any = (stat.st_dev, stat.st_ino)
        except OSError:
            identity = str(directory)
        if identity in visited:
            return
        visited.add(identity)
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.casefold())
        except OSError as exc:
            logger.warning("Не удалось прочитать папку (%s)", type(exc).__name__)
            return
        for entry in entries:
            try:
                if entry.is_symlink() or entry.name.startswith((".", "~$")):
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if path.name.casefold() in _SKIPPED_DIR_NAMES or path.name.startswith(".docxdodyr-"):
                        continue
                    visit(path, depth + 1)
                elif entry.is_file(follow_symlinks=False) and path.suffix.lower() in allowed:
                    found.append(path)
            except OSError:
                continue

    visit(root, 0)
    return sorted(found, key=lambda p: str(p.relative_to(root)).casefold())


def _writable(folder: Path) -> bool:
    probe = folder / (".docxdodyr_write_test_" + uuid.uuid4().hex[:8])
    try:
        probe.touch()
        probe.unlink()
        return True
    except OSError:
        return False


def _decoder_candidates_exist(root: Path) -> bool:
    try:
        return any(p.suffix == ".json" and ("ешифратор" in p.name.casefold() or p.name.casefold().startswith("decoder"))
                   for p in root.iterdir() if p.is_file())
    except OSError:
        return False


class FolderRun:
    """Общее состояние одной обработки папки (живёт, пока идут её записи)."""

    def __init__(self, root: Path, files: list[Path], *, continue_existing: bool = False,
                 decoder_enabled: bool = True) -> None:
        self.root = Path(root).resolve()
        self.files = list(files)
        self.continue_existing = bool(continue_existing)
        self.decoder_enabled = bool(decoder_enabled)
        self.run_id = "audio-" + uuid.uuid4().hex[:16]
        self.mapping: dict = {}
        self.entity_seen: dict = {}
        self.state = {"mapping_dict": self.mapping, "entity_seen": self.entity_seen}
        self.documents: dict[Path, Any] = {}      # документ → формы (для привязки дешифратора)
        self.decoder_path: Optional[Path] = None
        self.writable = _writable(self.root)
        self._out_root: Optional[Path] = None
        self._safe_dirs: dict[Path, Path] = {Path("."): Path(".")}
        self._taken: set[str] = set()
        self.total_replacements = 0
        if self.continue_existing:
            self._load_continuation()

    # ------------------------------------------------------------ продолжение

    def _load_continuation(self) -> None:
        from folder_pipeline import _load_continuation_state
        try:
            mapping, entity_seen, decoder_path, meta = _load_continuation_state(self.root)
        except ValueError as exc:
            if _decoder_candidates_exist(self.root):
                raise FolderError(str(exc)) from None
            # Прежний запуск не оставил дешифратора (например, не нашлось персональных данных):
            # начинаем с пустых меток, готовые записи всё равно будут пропущены.
            logger.info("Прежнего дешифратора нет, метки начинаются с нуля")
            return
        self.mapping.update(mapping)
        self.entity_seen.update(entity_seen)
        self.decoder_path = Path(decoder_path)
        if isinstance(meta, dict):
            if isinstance(meta.get("run_id"), str):
                self.run_id = meta["run_id"]
            for record in meta.get("documents") or []:
                relative = record.get("path") if isinstance(record, dict) else None
                if isinstance(relative, str) and relative and ".." not in Path(relative).parts:
                    self.documents[(self.root / relative).resolve()] = record.get("forms")

    # --------------------------------------------------------------- пути

    @property
    def decoder_dir(self) -> Path:
        if self.writable:
            return self.root
        return Path.home() / "Downloads" / "DOCXdodyr_Output"

    @property
    def out_root(self) -> Path:
        """Папка результатов (создаётся при первой записи)."""
        if self._out_root is not None:
            return self._out_root
        return self.root / OUTPUT_DIR_NAME if self.writable else self.decoder_dir / OUTPUT_DIR_NAME

    def resolve_out_root(self, backend) -> Path:
        """Для папки, недоступной для записи, имя внешней папки обезличивается (как у документов)."""
        if self._out_root is not None:
            return self._out_root
        if self.writable:
            self._out_root = self.root / OUTPUT_DIR_NAME
        else:
            name = self.root.name
            namer = getattr(backend, "safe_output_dir_name", None)
            if callable(namer):
                try:
                    name, _ = namer(name, {}, {}, getattr(backend, "user_exclusions", set()),
                                    getattr(backend, "custom_replacements", set()), source_dir=self.root)
                except Exception as exc:
                    logger.warning("Имя папки заменено нейтральным (%s)", type(exc).__name__)
                    name = self.run_id[-8:]
            self._out_root = self.decoder_dir / f"{name}_{OUTPUT_DIR_NAME}"
            logger.warning("Выбранная папка недоступна для записи, результаты уйдут в Загрузки")
        return self._out_root

    def _safe_relative_dir(self, backend, relative: Path) -> Path:
        if relative in self._safe_dirs:
            return self._safe_dirs[relative]
        parent = self._safe_relative_dir(backend, relative.parent)
        name = relative.name
        namer = getattr(backend, "safe_output_dir_name", None)
        if callable(namer):
            name, replaced = namer(
                name, self.mapping, self.entity_seen, getattr(backend, "user_exclusions", set()),
                getattr(backend, "custom_replacements", set()), source_dir=self.root / relative)
            self.total_replacements += replaced
        candidate, number = parent / name, 1
        while str(candidate).casefold() in self._taken:
            number += 1
            candidate = parent / f"{name}_{number}"
        self._taken.add(str(candidate).casefold())
        self._safe_dirs[relative] = candidate
        return candidate

    def out_dir_for(self, backend, source: Path, create: bool = True) -> Path:
        """Папка результата для записи: зеркало её подпапки внутри «Обезличенные записи»."""
        out_root = self.resolve_out_root(backend)
        try:
            relative = Path(source).resolve().parent.relative_to(self.root)
        except ValueError:
            relative = Path(".")
        target = out_root / self._safe_relative_dir(backend, relative)
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return target

    def rel_dir_label(self, source: Path) -> str:
        """Подпапка записи относительно выбранной (для показа в списке); пустая — корень."""
        try:
            relative = Path(source).resolve().parent.relative_to(self.root)
        except ValueError:
            return ""
        return "" if str(relative) == "." else str(relative).replace("\\", "/")

    # ---------------------------------------------------------- готовые записи

    @staticmethod
    def has_result(out_dir: Path, stem: str, mode: str) -> bool:
        """Есть ли в `out_dir` результат для записи с обезличенным именем `stem`."""
        try:
            names = [p.name for p in Path(out_dir).iterdir()]
        except OSError:
            return False
        if mode == "text":
            return any(n.startswith(stem + " – протокол") and n.endswith(".audio.json") for n in names)
        return any(n.startswith(stem + " – запикано") and n.endswith(".wav") for n in names)

    # -------------------------------------------------------------- дешифратор

    def decoder_target(self) -> Path:
        """Куда будет записан общий дешифратор (имя выбирается один раз за запуск)."""
        if self.decoder_path is None:
            from folder_pipeline import _decoder_path_for_run
            self.decoder_path = _decoder_path_for_run(self.decoder_dir, self.mapping)
        return self.decoder_path

    def shared_descriptor(self, out_dir: Path) -> dict:
        """Запись для `.audio.json`: имя общего дешифратора и число уровней вверх от папки группы."""
        target = self.decoder_target()
        up = len(Path(os.path.relpath(Path(out_dir).resolve(), self.decoder_dir.resolve())).parts)
        return {"name": target.name, "up": up}

    def _has_entities(self) -> bool:
        return any(isinstance(v, (str, dict)) for k, v in self.mapping.items() if not str(k).startswith("__"))

    def commit(self, documents: list[Path], forms: Optional[dict]) -> None:
        """Записывает документы новой группы в общий дешифратор. Если запись не удалась,
        прежнее состояние сохраняется."""
        if not self.decoder_enabled:
            return
        from backend_api import save_decoder_atomic
        from decoder_binding import publish_binding
        added = {Path(p).resolve(): (dict(forms) if forms else None) for p in documents}
        with DECODER_LOCK:
            if not self._has_entities():
                self.documents.update(added)
                return
            combined = dict(self.documents)
            combined.update(added)
            target = self.decoder_target()
            save_decoder_atomic(target, self.mapping)
            existing = [p for p in combined if p.is_file()]
            publish_binding(target, existing, self.run_id,
                            document_forms={str(p): f for p, f in combined.items() if f and p in existing})
            self.documents = combined
