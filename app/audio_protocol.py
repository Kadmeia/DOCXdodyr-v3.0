# -*- coding: utf-8 -*-
"""Протокол разговора по ролям: сборка .docx/.md/.txt, файл `.audio.json`,
нумерация группы файлов, публикация без перезаписи и переименование участников
(разделы 6.4, 7.1, 7.2, 7.5)."""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Optional

from app_paths import atomic_write_json, temp_sibling
from audio_sidecar import user_message
from decoder_binding import publish_binding
from document_restorer import META_KEY

SCHEMA = "docxdodyr.audio-protocol/v1"
NOTE = ("Расшифровка сделана автоматически и может содержать ошибки. "
        "Имена, суммы, даты и номера проверьте по записи.")
UNDEFINED_NAME = "Не определён"
MAX_AUDIO_JSON_BYTES = 64 * 1024 * 1024
MAX_NAME_LENGTH = 80
DOCUMENT_EXTS = (".docx", ".md", ".txt")
DECODER_SUFFIX = "_Дешифратор.json"
# Файлы одной группы протокола (7.2): номер занят, если существует любой из них.
PROTOCOL_GROUP_EXTS = (".docx", ".md", ".txt", ".audio.json", DECODER_SUFFIX, "_дешифратор.json")

_ILLEGAL_XML = re.compile("[^\x09\x0a\x20-퟿-�\U00010000-\U0010ffff]")
_MD_ESCAPE = re.compile(r"([\\*_\[\]|<])")


class ProtocolError(Exception):
    """Ошибка работы с протоколом; `code` — E_PROTOCOL_FILE или E_NAMES (9.5)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

    @property
    def user_message(self) -> str:
        return user_message(self.code)


# ------------------------------------------------------------------ время и имена

def clock(ms: int) -> str:
    seconds = int(ms) // 1000
    hours, minutes, seconds = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return "%d:%02d:%02d" % (hours, minutes, seconds) if hours else "%02d:%02d" % (minutes, seconds)


def default_name(index: Optional[int]) -> str:
    return UNDEFINED_NAME if index is None else "Говорящий %d" % (index + 1)


def _name_for(index: Optional[int], names: Optional[dict]) -> str:
    if index is not None and names:
        value = names.get(index, names.get(str(index)))
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default_name(index)


def _participants(turns: list, names: Optional[dict]) -> list[tuple[str, int, int]]:
    """[(имя, время_мс, реплик)] в порядке первого появления участника."""
    seen: dict[Optional[int], list] = {}
    for turn in turns:
        entry = seen.setdefault(turn.get("speaker"), [0, 0])
        entry[0] += int(turn["to_ms"]) - int(turn["from_ms"])
        entry[1] += 1
    return [(_name_for(index, names), total, count) for index, (total, count) in seen.items()]


def _display_date(value: Any) -> str:
    try:
        return date.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


def _header(meta: dict, turns: list, names: Optional[dict]) -> list[str]:
    """Строки шапки: запись, дата, длительность, число участников."""
    return [
        "Запись: %s" % meta.get("source_label", ""),
        "Дата расшифровки: %s" % _display_date(meta.get("transcribed_on", "")),
        "Длительность: %s" % clock(meta.get("duration_ms", 0)),
        "Участников: %d" % len(_participants(turns, names)),
    ]


def _md_name(name: str) -> str:
    return _MD_ESCAPE.sub(r"\\\1", name)


# ---------------------------------------------------------------- сборка текста

def build_markdown(turns, speaker_names, meta) -> str:
    people = _participants(turns, speaker_names)
    lines = ["# Протокол разговора", ""]
    lines += ["- " + line for line in _header(meta, turns, speaker_names)]
    lines += ["", "| Участник | Говорил | Реплик |", "|---|---|---|"]
    lines += ["| %s | %s | %d |" % (_md_name(who), clock(total), count) for who, total, count in people]
    lines += ["", "## Расшифровка", ""]
    for turn in turns:
        who = _md_name(_name_for(turn.get("speaker"), speaker_names))
        # текст реплик не экранируется: иначе сломаются плейсхолдеры
        lines += ["**[%s] %s:** %s" % (clock(turn["from_ms"]), who, turn["text"]), ""]
    lines += ["_%s_" % NOTE, ""]
    return "\n".join(lines)


def build_txt(turns, speaker_names, meta) -> str:
    lines = ["Протокол разговора", ""]
    lines += _header(meta, turns, speaker_names)
    lines += ["", "Участники:"]
    lines += ["  %s: говорил %s, реплик %d" % (who, clock(total), count)
              for who, total, count in _participants(turns, speaker_names)]
    lines += ["", "Расшифровка", ""]
    for turn in turns:
        lines += ["[%s] %s: %s" % (clock(turn["from_ms"]), _name_for(turn.get("speaker"), speaker_names), turn["text"]), ""]
    lines += [NOTE, ""]
    return "\n".join(lines)


def build_docx(turns, speaker_names, meta, out) -> None:
    from docx import Document
    from docx.shared import Pt, Twips
    from privacy_audit import clean_file_metadata

    def clean(text: str) -> str:
        return _ILLEGAL_XML.sub("", str(text))

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Twips(11906), Twips(16838)
    section.top_margin, section.bottom_margin = Twips(1134), Twips(1134)
    section.right_margin, section.left_margin = Twips(850), Twips(1701)
    props = doc.core_properties
    props.author = props.last_modified_by = props.title = props.comments = props.keywords = ""

    def paragraph(text: str = "", *, bold=False, italic=False, size=11):
        item = doc.add_paragraph()
        item.paragraph_format.space_after = Twips(120)
        if text:
            run = item.add_run(clean(text))
            run.bold, run.italic, run.font.size = bold or None, italic or None, Pt(size)
        return item

    paragraph("Протокол разговора", bold=True, size=16)
    for line in _header(meta, turns, speaker_names):
        paragraph(line)
    people = _participants(turns, speaker_names)
    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    for cell, title in zip(table.rows[0].cells, ("Участник", "Говорил", "Реплик")):
        cell.paragraphs[0].add_run(title).bold = True
    for who, total, count in people:
        row = table.add_row().cells
        for cell, value in zip(row, (clean(who), clock(total), str(count))):
            cell.paragraphs[0].add_run(value)
    paragraph("Расшифровка", bold=True, size=14)
    for turn in turns:
        item = doc.add_paragraph()
        item.paragraph_format.space_after = Twips(120)
        prefix = "[%s] %s: " % (clock(turn["from_ms"]), _name_for(turn.get("speaker"), speaker_names))
        item.add_run(clean(prefix)).bold = True
        item.add_run(clean(turn["text"]))  # один run: плейсхолдер не разрывается
    paragraph(NOTE, italic=True, size=9)

    out = Path(out)
    raw = temp_sibling(out, ".docx")
    try:
        doc.save(str(raw))
        report = clean_file_metadata(raw, out)
        if report.error:
            raise RuntimeError("Не удалось очистить метаданные документа: " + report.error)
    finally:
        raw.unlink(missing_ok=True)


# ---------------------------------------------------------------- .audio.json

def write_audio_json(path, data) -> None:
    atomic_write_json(path, data)


def _fail() -> ProtocolError:
    return ProtocolError("E_PROTOCOL_FILE")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _bare_name(value: Any) -> bool:
    return (isinstance(value, str) and bool(value) and value not in (".", "..")
            and "/" not in value and "\\" not in value and "\0" not in value)


def read_audio_json(path) -> dict:
    """Читает и проверяет `.audio.json` (7.1); любое нарушение — E_PROTOCOL_FILE."""
    try:
        path = Path(path)
        if path.stat().st_size > MAX_AUDIO_JSON_BYTES:
            raise _fail()
        data = json.loads(path.read_bytes().decode("utf-8"))
    except ProtocolError:
        raise
    except (OSError, ValueError):
        raise _fail() from None
    _validate(data)
    return data


def _validate(data: Any) -> None:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise _fail()
    group = data.get("group")
    if not _bare_name(group):
        raise _fail()
    for key in ("source_label", "transcribed_on"):
        if not isinstance(data.get(key), str):
            raise _fail()
    if not _is_int(data.get("duration_ms")) or data["duration_ms"] < 0:
        raise _fail()
    documents = data.get("documents")
    if not isinstance(documents, list):
        raise _fail()
    for name in documents:
        if not _bare_name(name) or not any(name == group + ext for ext in DOCUMENT_EXTS):
            raise _fail()
    decoder = data.get("decoder")
    if decoder is not None and (not _bare_name(decoder) or decoder != group + DECODER_SUFFIX):
        raise _fail()
    shared = data.get("shared_decoder")
    if shared is not None:
        if (not isinstance(shared, dict) or not _bare_name(shared.get("name")) or not _is_int(shared.get("up"))
                or not 0 <= shared["up"] <= 64):
            raise _fail()
    speakers = data.get("speakers")
    if not isinstance(speakers, list):
        raise _fail()
    indexes: set = set()
    for speaker in speakers:
        if not isinstance(speaker, dict) or not isinstance(speaker.get("name"), str):
            raise _fail()
        index = speaker.get("index")
        if index is not None and (not _is_int(index) or index < 0):
            raise _fail()
        if index in indexes:
            raise _fail()
        indexes.add(index)
    turns = data.get("turns")
    if not isinstance(turns, list):
        raise _fail()
    for turn in turns:
        if (not isinstance(turn, dict) or not isinstance(turn.get("text"), str)
                or not _is_int(turn.get("from_ms")) or not _is_int(turn.get("to_ms"))):
            raise _fail()
        speaker = turn.get("speaker")
        if speaker is not None and (not _is_int(speaker) or speaker not in indexes):
            raise _fail()


# ------------------------------------------------------------ имена и публикация

def next_free_group(directory, stem: str, suffix: str, exts: Iterable[str] = PROTOCOL_GROUP_EXTS) -> str:
    """Общее имя группы без расширения: `<stem><suffix>[ N]`; N свободен, если
    не существует ни один файл группы."""
    directory = Path(directory)
    exts = tuple(exts)
    number = 1
    while True:
        base = f"{stem}{suffix}" if number == 1 else f"{stem}{suffix} {number}"
        if not any(os.path.lexists(directory / (base + ext)) for ext in exts):
            return base
        number += 1


def next_free_name(directory, stem: str, suffix: str, ext: str,
                   exts: Iterable[str] = PROTOCOL_GROUP_EXTS) -> Path:
    return Path(directory) / (next_free_group(directory, stem, suffix, exts) + ext)


def publish_no_overwrite(tmp, final) -> Path:
    """Переносит `tmp` в `final`, не заменяя существующий файл (иначе FileExistsError)."""
    tmp, final = Path(tmp), Path(final)
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(final):
            raise FileExistsError(str(final)) from None
        os.rename(tmp, final)  # на Windows rename сам не заменяет существующий файл
        return final
    tmp.unlink()
    return final


# ------------------------------------------------------------- подсказки по говорящему

def speaker_snippets(data: dict, index: int, limit: int = 2, max_chars: int = 140) -> list[str]:
    """Одна-две характерные реплики из уже обезличенного текста: самые длинные, по порядку записи."""
    own = [t for t in data.get("turns", []) if t.get("speaker") == index and str(t.get("text", "")).strip()]
    ranked = sorted(own, key=lambda t: len(t["text"]), reverse=True)[:limit]
    result = []
    for turn in sorted(ranked, key=lambda t: t["from_ms"]):
        text = " ".join(turn["text"].split())
        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"
        result.append(text)
    return result


def speaker_longest_turn(data: dict, index: int) -> Optional[tuple[int, int]]:
    """Границы самой длинной реплики говорящего (мс) для короткого фрагмента голоса."""
    own = [t for t in data.get("turns", []) if t.get("speaker") == index and t["to_ms"] > t["from_ms"]]
    if not own:
        return None
    best = max(own, key=lambda t: t["to_ms"] - t["from_ms"])
    return best["from_ms"], best["to_ms"]


# --------------------------------------------------------- переименование (7.5)

def _validated_names(data: dict, names: Any) -> dict[int, str]:
    """Итоговые имена всех участников (индекс → имя) или E_NAMES."""
    if not isinstance(names, dict):
        raise ProtocolError("E_NAMES")
    current = {s["index"]: s["name"] for s in data["speakers"] if s["index"] is not None}
    final = dict(current)
    for key, value in names.items():
        if _is_int(key):
            key = str(key)
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]+", key) or int(key) not in current:
            raise ProtocolError("E_NAMES")
        if not isinstance(value, str):
            raise ProtocolError("E_NAMES")
        index = int(key)
        name = value.strip() or default_name(index)
        if len(name) > MAX_NAME_LENGTH or any(unicodedata.category(c).startswith("C") for c in name):
            raise ProtocolError("E_NAMES")
        final[index] = name
    folded = [n.casefold() for n in final.values()]
    if len(set(folded)) != len(folded) or UNDEFINED_NAME.casefold() in folded:
        raise ProtocolError("E_NAMES")
    return final


def shared_decoder_path(directory: Path, data: dict) -> Optional[Path]:
    """Путь общего дешифратора папки (запись `shared_decoder` в `.audio.json`) или None."""
    shared = data.get("shared_decoder")
    if not isinstance(shared, dict):
        return None
    base = Path(directory).resolve()
    for _ in range(int(shared["up"])):
        base = base.parent
    return base / shared["name"]


def _rebind_shared(decoder: Path, outputs: list[Path]) -> None:
    """Общий дешифратор: обновляет контрольные суммы переименованных документов, остальные
    записи привязки не трогает."""
    from decoder_binding import _sha256
    data = json.loads(decoder.read_text(encoding="utf-8"))
    meta = data.get(META_KEY) if isinstance(data, dict) else None
    if not isinstance(meta, dict) or not isinstance(meta.get("documents"), list):
        return
    base = decoder.resolve().parent
    fresh = {}
    for output in outputs:
        try:
            fresh[str(output.resolve().relative_to(base))] = _sha256(output)
        except (OSError, ValueError):
            continue
    for record in meta["documents"]:
        if isinstance(record, dict) and record.get("path") in fresh:
            record["sha256"] = fresh[record["path"]]
    atomic_write_json(decoder, data)
    if os.name == "posix":
        try:
            os.chmod(decoder, 0o600)
        except OSError:
            pass


def _rebind_plan(directory: Path, data: dict):
    """(дешифратор, run_id, формы по именам файлов) или None, если перепривязывать нечего."""
    shared = shared_decoder_path(directory, data)
    if shared is not None:
        return (shared, None, {}) if shared.is_file() else None
    name = data.get("decoder")
    if not name:
        return None
    decoder = directory / name
    if not decoder.is_file():
        return None
    try:
        decoder_data = json.loads(decoder.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    meta = decoder_data.get(META_KEY) if isinstance(decoder_data, dict) else None
    if not isinstance(meta, dict) or not isinstance(meta.get("run_id"), str):
        return None
    forms: dict[str, Any] = {}
    for record in meta.get("documents") or []:
        if not isinstance(record, dict) or not record.get("forms"):
            continue
        filename = record.get("filename") or Path(str(record.get("path", ""))).name
        forms[filename] = record["forms"]
    return decoder, meta["run_id"], forms


def apply_speaker_names(audio_json_path, names) -> dict:
    """Переименовывает участников: пересобирает документы группы, обновляет
    `.audio.json` и перепривязывает дешифратор. При сбое всё возвращается назад."""
    from audio_folder import DECODER_LOCK
    with DECODER_LOCK:
        return _apply_speaker_names(audio_json_path, names)


def _apply_speaker_names(audio_json_path, names) -> dict:
    audio_json_path = Path(audio_json_path)
    data = read_audio_json(audio_json_path)
    final_names = _validated_names(data, names)
    directory = audio_json_path.parent
    plan = _rebind_plan(directory, data)

    new_data = json.loads(json.dumps(data))
    for speaker in new_data["speakers"]:
        if speaker["index"] is not None:
            speaker["name"] = final_names[speaker["index"]]
    meta = {key: data[key] for key in ("source_label", "transcribed_on", "duration_ms")}
    turns = data["turns"]

    builders = {
        ".docx": lambda target: build_docx(turns, final_names, meta, target),
        ".md": lambda target: Path(target).write_text(build_markdown(turns, final_names, meta), encoding="utf-8"),
        ".txt": lambda target: Path(target).write_text(build_txt(turns, final_names, meta), encoding="utf-8"),
    }
    cleanup: list[Path] = []
    backups: dict[Path, Optional[Path]] = {}
    try:
        staged: list[tuple[Path, Path]] = []
        for name in data["documents"]:
            final = directory / name
            tmp = temp_sibling(final)
            cleanup.append(tmp)
            builders[final.suffix](tmp)
            staged.append((tmp, final))

        targets = [final for _, final in staged] + [audio_json_path]
        if plan:
            targets.append(plan[0])
        for target in targets:
            if target.exists():
                backup = temp_sibling(target, ".bak")
                cleanup.append(backup)
                shutil.copy2(target, backup)
                backups[target] = backup
            else:
                backups[target] = None
    except BaseException:
        _discard(cleanup)
        raise

    try:
        for tmp, final in staged:
            os.replace(tmp, final)
        write_audio_json(audio_json_path, new_data)
        if plan:
            decoder, run_id, old_forms = plan
            outputs = [directory / name for name in data["documents"]]
            if run_id is None:
                _rebind_shared(decoder, outputs)
            else:
                document_forms = {str(path.resolve()): old_forms[path.name]
                                  for path in outputs if path.name in old_forms}
                publish_binding(decoder, outputs, run_id, document_forms=document_forms)
    except BaseException:
        _rollback(backups)
        raise
    finally:
        _discard(cleanup)
    return new_data


def _discard(paths: Iterable[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _rollback(backups: dict) -> None:
    """Возвращает файлы из временных копий; созданные заново — удаляет."""
    for target, backup in backups.items():
        try:
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                shutil.copy2(backup, target)
        except OSError:
            pass
