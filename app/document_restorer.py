# -*- coding: utf-8 -*-
"""Класс DocumentRestorer для восстановления данных из обезличенных документов."""
from __future__ import annotations
import json
import logging
from pathlib import Path
import re
import hashlib
import os
import tempfile
import zipfile
from xml.etree import ElementTree as ET

from app_paths import temp_sibling
from placeholders import BRACKET_TYPES

from entity_inflection import ContextCaseResolver, EntityInflector

logger = logging.getLogger(__name__)


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


META_KEY = "__docxdodyr_meta__"
BINDING_SCHEMA_V2 = "docxdodyr.decoder-binding/v2"
DECODER_SCHEMA_V2 = "docxdodyr.decoder/v2"

_EDITED_SUFFIX_PATTERN = re.compile(
    r"(?:[\s_\-\.]*(?:"
    r"\(\d+\)|\(\s*копия(?:\s*\d+)?\s*\)|-\s*копия(?:\s*\d+)?|"
    r"cleaned(?:[_\-]?\d+)?|чистовик(?:[_\-]?\d+)?|правки?(?:[_\-]?\d+)?|исправлен(?:ный|ная|ное|ые)?(?:[_\-]?\d+)?|отредактирован(?:ный|ная|ное|ые)?(?:[_\-]?\d+)?|"
    r"изменен(?:ный|ная|ное|ые|о)?(?:[_\-]?\d+)?|восстановлен(?:ный|ная|ное|ые|о)?(?:[_\-]?\d+)?|пдн(?:[_\-]?\d+)?|копия(?:[_\-]?\d+)?|"
    r"ред(?:акция)?(?:[_\-]?\d+)?|версия(?:[_\-]?\d+)?|v\d+|new|draft|final|"
    r"edited?|mod(?:ified)?|rev(?:ised|ision)?(?:[_\-]?\d+)?|output|result|"
    r"llm|ai|chatgpt|gpt(?:[_\-]?\d+)?|claude(?:[_\-]?\d+)?|qwen(?:[_\-]?\d+)?|deepseek(?:[_\-]?\d+)?|gemini(?:[_\-]?\d+)?|copilot(?:[_\-]?\d+)?"
    r")[\s_\-\.]*)+$",
    re.IGNORECASE,
)


def normalize_document_stem(stem: str) -> str:
    """Удаляет из имени документа технические суффиксы обезличивания, правок, чистовиков и версий."""
    if not stem:
        return ""
    curr = stem
    prev = None
    while prev != curr:
        prev = curr
        curr = _EDITED_SUFFIX_PATTERN.sub("", curr).strip(" _-.")
    return curr or stem


def is_edited_document_stem(stem: str) -> bool:
    """Определяет, содержит ли имя документа суффиксы правок, чистовика, LLM или редакций."""
    norm = normalize_document_stem(stem)
    if norm.casefold() == stem.casefold():
        return False
    stem_lower = stem.lower()
    edit_markers = (
        "правк", "чистовик", "исправлен", "отредактирован", "изменен",
        "ред", "пдн", "копия", "llm", "claude", "chatgpt", "gpt",
        "qwen", "deepseek", "gemini", "copilot", "ai", "edit", "rev", "draft", "v",
    )
    if any(marker in stem_lower for marker in edit_markers):
        return True
    if re.search(r"\(\d+\)$", stem.strip()):
        return True
    return False



def save_docm_preserving_vba(source_path, document, output_path):
    """Save a python-docx document while preserving the DOCM macro package.

    python-docx deliberately writes a DOCX package and drops vbaProject.bin.
    Build the edited package privately, transplant only the macro parts and
    their OOXML declarations, then validate before publishing atomically.
    """
    source_path = Path(source_path).resolve(strict=True)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".docm-base-", suffix=".docx", dir=output_path.parent)
    os.close(fd)
    temp_docx = Path(temp_name)
    fd, temp_name = tempfile.mkstemp(prefix=".docm-final-", suffix=".docm", dir=output_path.parent)
    os.close(fd)
    temp_output = Path(temp_name)
    try:
        document.save(str(temp_docx))
        with zipfile.ZipFile(source_path, "r") as source_zip, zipfile.ZipFile(temp_docx, "r") as generated_zip:
            from hidden_data import validate_safe_zip_archive
            validate_safe_zip_archive(source_zip)
            source_names = set(source_zip.namelist())
            macro_names = {
                name for name in source_names
                if name.casefold().endswith("vbaproject.bin") or name.casefold().startswith("customui/")
            }
            if not any(name.casefold().endswith("vbaproject.bin") for name in macro_names):
                # A macro-free file carrying a .docm suffix needs no macro
                # transplant; retain the historical DOCX-compatible output.
                document.save(str(output_path))
                return
            generated = {name: generated_zip.read(name) for name in generated_zip.namelist()}

        rels_name = "word/_rels/document.xml.rels"
        content_types_name = "[Content_Types].xml"
        with zipfile.ZipFile(source_path, "r") as source_zip:
            source_rels = source_zip.read(rels_name)
            source_types = source_zip.read(content_types_name)
            for name in macro_names:
                generated[name] = source_zip.read(name)

        rel_root = ET.fromstring(generated.get(rels_name, b""))
        src_rel_root = ET.fromstring(source_rels)
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        rel_tag = "{" + rel_ns + "}Relationship"
        have_vba = any(
            str(node.attrib.get("Type", "")).casefold().endswith("/vbaproject")
            for node in rel_root.findall(rel_tag)
        )
        if not have_vba:
            vba_rels = [
                node for node in src_rel_root.findall(rel_tag)
                if str(node.attrib.get("Type", "")).casefold().endswith("/vbaproject")
            ]
            if not vba_rels:
                raise ValueError("DOCM relationship для vbaProject.bin отсутствует")
            rel_root.append(vba_rels[0])
        generated[rels_name] = ET.tostring(rel_root, encoding="utf-8", xml_declaration=True)

        types_root = ET.fromstring(generated.get(content_types_name, b""))
        src_types_root = ET.fromstring(source_types)
        ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
        override_tag = "{" + ct_ns + "}Override"
        src_main = next(
            (node for node in src_types_root.findall(override_tag)
             if node.attrib.get("PartName") == "/word/document.xml"), None
        )
        main = next(
            (node for node in types_root.findall(override_tag)
             if node.attrib.get("PartName") == "/word/document.xml"), None
        )
        if src_main is None or main is None or "macroEnabled" not in src_main.attrib.get("ContentType", ""):
            raise ValueError("DOCM macroEnabled content type отсутствует")
        main.set("ContentType", src_main.attrib["ContentType"])
        source_defaults = {node.attrib.get("Extension"): node for node in src_types_root}
        for node in src_types_root:
            ext = node.attrib.get("Extension", "").casefold()
            if ext == "bin" and not any(
                existing.attrib.get("Extension", "").casefold() == "bin"
                for existing in types_root
            ):
                types_root.append(node)
        generated[content_types_name] = ET.tostring(types_root, encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(temp_output, "w", zipfile.ZIP_DEFLATED) as out_zip:
            for name, data in generated.items():
                out_zip.writestr(name, data)
        with zipfile.ZipFile(temp_output, "r") as check_zip:
            check_names = set(check_zip.namelist())
            if not any(name.casefold().endswith("vbaproject.bin") for name in check_names):
                raise ValueError("Сохранённый DOCM не содержит vbaProject.bin")
            check_types = check_zip.read(content_types_name).decode("utf-8", "replace")
            check_rels = check_zip.read(rels_name).decode("utf-8", "replace")
            if "macroEnabled" not in check_types or "vbaProject" not in check_rels:
                raise ValueError("Проверка OOXML DOCM macro relationship/content type не пройдена")
        os.replace(temp_output, output_path)
    finally:
        temp_docx.unlink(missing_ok=True)
        temp_output.unlink(missing_ok=True)


def _docm_as_docx_for_reading(source_path):
    """Create a private DOCX-view of a DOCM so python-docx can read it."""
    from hidden_data import validate_safe_zip_archive

    fd, temp_name = tempfile.mkstemp(prefix=".docm-read-", suffix=".docx")
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(source_path, "r") as source_zip, zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as out_zip:
            validate_safe_zip_archive(source_zip)
            for item in source_zip.infolist():
                data = source_zip.read(item.filename)
                if item.filename == "[Content_Types].xml":
                    data = data.replace(
                        b"application/vnd.ms-word.document.macroEnabled.main+xml",
                        b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                    )
                out_zip.writestr(item, data)
        return temp_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def extract_decoder_mapping(data: dict) -> dict:
    """Возвращает очищенный словарь токенов из структуры дешифратора, исключая метаданные привязки."""
    if not isinstance(data, dict):
        return {}
    if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) and isinstance(data.get("mapping"), dict):
        return dict(data["mapping"])
    return {
        k: v for k, v in data.items()
        if k not in (META_KEY, "__binding__", "schema", "run_id", "documents")
    }


def _bound_decoder_for_document(document, allow_edited: bool = False):
    """Resolve the exact decoder cryptographically bound to an output file."""
    document = Path(document).resolve(strict=True)

    sidecar = document.with_name(document.name + ".provenance.json")
    if sidecar.is_symlink():
        raise ValueError("Нарушена безопасная привязка дешифратора: provenance является ссылкой")
    if sidecar.exists():
        if not sidecar.is_file():
            raise ValueError("Нарушена безопасная привязка дешифратора: provenance недоступен")
        try:
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            if payload.get("schema") != "docxdodyr.decoder-binding/v1":
                raise ValueError("неверная схема provenance")
            expected_output = str(payload.get("output_sha256", ""))
            if not re.fullmatch(r"[0-9a-f]{64}", expected_output) or _sha256(document) != expected_output:
                raise ValueError("Хеш документа не совпадает с файлом привязки")
            if not isinstance(payload.get("run_id"), str) or not payload["run_id"].strip():
                raise ValueError("Идентификатор задания отсутствует")
            decoder = sidecar.parent / str(payload["decoder_path"])
            if decoder.is_symlink() or not decoder.is_file():
                raise ValueError("Привязанный дешифратор недоступен")
            decoder = decoder.resolve(strict=True)
            decoder_hash = _sha256(decoder)
            if decoder_hash != str(payload.get("decoder_sha256", "")):
                raise ValueError("Хеш дешифратора не совпадает с файлом привязки")
            # A decoder referenced by a sidecar is trusted only when a complete
            # batch manifest in the decoder's own directory binds the same run,
            # path and hash.  This prevents ``../../arbitrary.json`` bindings and
            # eliminates fallback to an unrelated newest decoder.
            if decoder.parent not in sidecar.parents:
                raise ValueError("Дешифратор находится вне корня задания")
            manifest_bound = False
            for manifest_path in decoder.parent.glob("*.manifest.json"):
                if manifest_path.is_symlink() or not manifest_path.is_file():
                    continue
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    info = manifest.get("decoder") or {}
                    manifest_decoder = (decoder.parent / str(info.get("path", ""))).resolve(strict=True)
                except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                    continue
                if (
                    manifest.get("schema") == "docxdodyr.batch-manifest/v1"
                    and manifest.get("complete") is True
                    and not manifest.get("errors")
                    and str(manifest.get("run_id", "")) == str(payload.get("run_id", ""))
                    and manifest_decoder == decoder
                    and str(info.get("sha256", "")) == decoder_hash
                    and any(
                        (decoder.parent / str(output.get("path", ""))).resolve() == document.resolve()
                        and output.get("sha256") == expected_output
                        for record in manifest.get("documents", []) + manifest.get("derived_documents", [])
                        for output in record.get("outputs", [])
                    )
                ):
                    manifest_bound = True
                    break
            if not manifest_bound:
                raise ValueError("Дешифратор не подтверждён завершённым manifest")
            data = json.loads(decoder.read_text(encoding="utf-8"))
            if not is_valid_decoder_structure(data):
                raise ValueError("Привязанный дешифратор имеет неверную структуру")
            return decoder
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Нарушена безопасная привязка дешифратора: {exc}") from exc

    # Если обнаружен legacy-манифест, привязывающий этот документ, но provenance отсутствует:
    check_dir = document.parent
    for _ in range(5):
        for m_path in check_dir.glob("*.manifest.json"):
            if m_path.is_file() and not m_path.is_symlink():
                try:
                    m_data = json.loads(m_path.read_text(encoding="utf-8"))
                    for rec in m_data.get("documents", []) + m_data.get("derived_documents", []):
                        for out in rec.get("outputs", []):
                            out_p = out.get("path", "")
                            if (m_path.parent / out_p).resolve() == document.resolve():
                                raise ValueError("Нарушена безопасная привязка дешифратора: provenance отсутствует")
                except ValueError:
                    raise
                except Exception:
                    pass
        if check_dir.parent == check_dir:
            break
        check_dir = check_dir.parent

    # Новый механизм: поиск дешифратора с криптографической привязкой __docxdodyr_meta__ без sidecar-файлов
    doc_hash = _sha256(document)
    is_edited = allow_edited or is_edited_document_stem(document.stem)
    base = normalize_document_stem(document.stem)
    current_dir = document.parent
    max_parent_levels = 4
    candidates = []
    level = 0
    while current_dir and level <= max_parent_levels:
        level_candidates = [
            current_dir / f"{base}_Дешифратор.json",
            current_dir / f"{base}_дешифратор.json",
            current_dir / f"{document.stem}_Дешифратор.json",
            current_dir / f"{document.stem}_дешифратор.json",
            current_dir / "Дешифратор.json",
            current_dir / "дешифратор.json",
        ]
        try:
            for p in sorted(current_dir.glob("*[Дд]ешифратор*.json"), reverse=True)[:50]:
                if p not in level_candidates:
                    level_candidates.append(p)
            for p in sorted(current_dir.glob("*Дешифратор*.json"), reverse=True)[:50]:
                if p not in level_candidates:
                    level_candidates.append(p)
            for p in sorted(current_dir.glob("*дешифратор*.json"), reverse=True)[:50]:
                if p not in level_candidates:
                    level_candidates.append(p)
            for p in sorted(current_dir.glob("*decoder*.json"), reverse=True)[:50]:
                if p not in level_candidates:
                    level_candidates.append(p)
            for p in sorted(current_dir.glob("*.json"))[:50]:
                if p not in level_candidates:
                    level_candidates.append(p)
        except OSError:
            pass
        for c in level_candidates:
            if c not in candidates and c.is_file() and not c.is_symlink():
                candidates.append(c)
        if current_dir.parent == current_dir:
            break
        current_dir = current_dir.parent
        level += 1

    matched_decoders = []
    edited_matched_decoders = []
    for candidate in candidates:
        if candidate.stat().st_size > 10 * 1024 * 1024:
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        meta = data.get(META_KEY) or (data if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) else None)
        if not meta or not isinstance(meta, dict):
            continue
        if meta.get("schema") not in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2):
            continue
        if meta.get("complete") is not True:
            continue
        run_id = meta.get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            continue
        docs = meta.get("documents", [])
        if not isinstance(docs, list) or not docs:
            continue

        doc_matched = False
        doc_edited_matched = False
        batch_folder_matched = False
        is_batch_decoder = bool(re.fullmatch(r"(?:дешифратор|decoder)(?:_\d+)?", candidate.stem.lower()))
        for doc_entry in docs:
            if not isinstance(doc_entry, dict):
                continue
            entry_path = doc_entry.get("path")
            if not isinstance(entry_path, str) or not entry_path.strip():
                continue
            rel_p = Path(entry_path)
            if rel_p.is_absolute() or ".." in rel_p.parts:
                continue
            try:
                cand_doc_resolved = (candidate.parent / rel_p).resolve()
                exact_path = (cand_doc_resolved == document.resolve())
                norm_doc_stem = normalize_document_stem(document.stem).casefold()
                norm_entry_stem = normalize_document_stem(rel_p.stem).casefold()
                stem_match = (
                    norm_doc_stem == norm_entry_stem
                    and (document.parent == candidate.parent or candidate.parent in document.parents or document.parent in candidate.parents)
                )

                if exact_path:
                    expected_sha = doc_entry.get("sha256")
                    if expected_sha and expected_sha == doc_hash:
                        if not is_valid_decoder_structure(data):
                            raise ValueError("Привязанный дешифратор имеет неверную структуру")
                        doc_matched = True
                        break
                    else:
                        if is_edited:
                            if not is_valid_decoder_structure(data):
                                raise ValueError("Привязанный дешифратор имеет неверную структуру")
                            doc_edited_matched = True
                            break
                        else:
                            raise ValueError(f"Хеш документа не совпадает с дешифратором: файл был изменён ({document.name})")
                elif stem_match and is_edited:
                    if not is_valid_decoder_structure(data):
                        raise ValueError("Привязанный дешифратор имеет неверную структуру")
                    doc_edited_matched = True
                    break
                elif is_batch_decoder and (cand_doc_resolved.parent == document.parent.resolve() or candidate.parent == document.parent.resolve()):
                    batch_folder_matched = True
            except ValueError:
                raise
            except Exception:
                pass

        if not doc_matched and not doc_edited_matched and batch_folder_matched and is_batch_decoder:
            if is_valid_decoder_structure(data):
                doc_edited_matched = True

        if doc_matched:
            cand_res = candidate.resolve()
            if cand_res not in matched_decoders:
                matched_decoders.append(cand_res)
        elif doc_edited_matched:
            cand_res = candidate.resolve()
            if cand_res not in edited_matched_decoders:
                edited_matched_decoders.append(cand_res)

    target_decoders = matched_decoders if matched_decoders else edited_matched_decoders

    if len(target_decoders) > 1:
        exact_doc_dec = (document.parent / f"{base}_Дешифратор.json").resolve()
        if exact_doc_dec not in target_decoders:
            exact_doc_dec = (document.parent / f"{base}_дешифратор.json").resolve()
        if exact_doc_dec in target_decoders:
            filtered = []
            for cand in target_decoders:
                if cand == exact_doc_dec:
                    filtered.append(cand)
                else:
                    cand_stem = cand.stem
                    cand_stem_lower = cand_stem.lower()
                    if cand_stem_lower.endswith("_дешифратор"):
                        other_stem = cand_stem[:-11]
                        has_other_doc = any(
                            p.name.startswith(other_stem) and p != document
                            for p in document.parent.iterdir()
                            if p.is_file() and not p.name.endswith(".json")
                        )
                        if has_other_doc:
                            continue
                    filtered.append(cand)
            if len(filtered) == 1:
                return filtered[0]
            target_decoders = filtered

        # A batch intentionally writes one adjacent decoder per source file,
        # and each of those decoders contains the same final batch-wide map and
        # binding.  A derived document can therefore be validly referenced by
        # several byte-for-byte equivalent decoders.  This is not an
        # ambiguity: restoring with any of them produces the same result.
        # Keep failing closed when the mappings differ.
        equivalent_mapping = None
        equivalent = True
        for decoder_path in target_decoders:
            try:
                decoder_data = json.loads(decoder_path.read_text(encoding="utf-8"))
                decoder_mapping = extract_decoder_mapping(decoder_data)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                equivalent = False
                break
            if equivalent_mapping is None:
                equivalent_mapping = decoder_mapping
            elif decoder_mapping != equivalent_mapping:
                equivalent = False
                break
        if equivalent:
            return target_decoders[0]

        raise ValueError(
            f"Неоднозначность: найдено {len(target_decoders)} подходящих дешифраторов для документа {document.name}"
        )

    if target_decoders:
        return target_decoders[0]

    if not target_decoders and is_edited:
        # Fallback единственного дешифратора: если в каталоге самого документа
        # существует ровно один привязанный дешифратор, связываем его без
        # требования совпадения стема. Родительские каталоги не просматриваются.
        try:
            curr_dir = document.parent
            for _ in range(1):
                found_at_level = []
                for p in curr_dir.glob("*.json"):
                    if p.is_file() and not p.is_symlink() and p.stat().st_size <= 10 * 1024 * 1024:
                        try:
                            c_data = json.loads(p.read_text(encoding="utf-8"))
                            if is_valid_decoder_structure(c_data) and _is_bound_decoder_payload(c_data):
                                found_at_level.append(p.resolve())
                        except Exception:
                            pass
                if len(found_at_level) == 1:
                    return found_at_level[0]
                elif len(found_at_level) > 1:
                    # В папке несколько разных дешифраторов - неоднозначность, не угадываем во избежание подмены ПДн
                    break
                if curr_dir.parent == curr_dir:
                    break
                curr_dir = curr_dir.parent
        except OSError:
            pass

    raise ValueError("Нарушена безопасная привязка дешифратора: отсутствует привязка к документу")


def _is_bound_decoder_payload(data) -> bool:
    """Дешифратор с завершённой привязкой к документам (v2), а не произвольный JSON.

    Правило «единственного дешифратора в папке» применяется только к таким
    файлам: посторонний или устаревший JSON без привязки не угадывается.
    """
    if not isinstance(data, dict):
        return False
    meta = data.get(META_KEY) or (data if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) else None)
    return (
        isinstance(meta, dict)
        and meta.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2)
        and meta.get("complete") is True
        and bool(meta.get("documents"))
    )


def _unbound_sibling_decoder(document: Path) -> Path | None:
    """Дешифратор без привязки (прежние версии, пакет с ошибками) принимается
    только из папки документа и только с именем этого документа."""
    if document.with_name(document.name + ".provenance.json").exists():
        return None
    stems = dict.fromkeys((document.stem, normalize_document_stem(document.stem)))
    for stem in stems:
        for label in ("Дешифратор", "дешифратор"):
            candidate = document.parent / f"{stem}_{label}.json"
            if not candidate.is_file() or candidate.is_symlink():
                continue
            # Манифест означает, что привязка была: её нарушение не обходится.
            if candidate.with_name(candidate.stem + ".manifest.json").exists():
                return None
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            unbound = is_valid_decoder_structure(data) and META_KEY not in data and "schema" not in data
            return candidate.resolve() if unbound else None
    return None


def is_valid_decoder_structure(data):
    """Проверяет, что JSON имеет правильную структуру словаря дешифратора."""
    if not isinstance(data, dict):
        return False
    # Enveloped V2 format
    if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) and "mapping" in data:
        mapping = data.get("mapping")
        if not isinstance(mapping, dict):
            return False
        for k, v in mapping.items():
            if not isinstance(k, str) or not isinstance(v, (str, dict)):
                return False
            if isinstance(v, dict) and not isinstance(v.get("original"), str):
                return False
            if not _is_placeholder_token(k):
                return False
        return True

    # Flat mapping or mapping with __docxdodyr_meta__
    tokens_found = 0
    for k, v in data.items():
        if k in (META_KEY, "__binding__"):
            if not isinstance(v, dict):
                return False
            continue
        if not isinstance(k, str) or not isinstance(v, (str, dict)):
            return False
        if isinstance(v, dict) and not isinstance(v.get("original"), str):
            return False
        if not _is_placeholder_token(k):
            return False
        tokens_found += 1
    return True


def _is_placeholder_token(value):
    """Accept every configured placeholder bracket style, not arbitrary JSON."""

    if not isinstance(value, str) or "\n" in value or len(value) > 160:
        return False
    for left, right in BRACKET_TYPES.values():
        if value.startswith(left) and value.endswith(right):
            body = value[len(left):len(value) - len(right) if right else None]
            return bool(body and re.fullmatch(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9 _.:/\-]{0,119}", body))
    return False


def find_decoder_near_document(doc_path, *, max_parent_levels=4, max_decoder_bytes=10 * 1024 * 1024, allow_edited: bool = False):
    """Безопасно ищет дешифратор рядом с документом и у его родителей.

    Поиск ограничен четырьмя уровнями вверх, не следует симлинкам и принимает
    только JSON с валидной структурой. Приоритет у точной привязки,
    затем у дешифратора по нормализованному имени и у общего дешифратора в папке.
    """
    raw_path = Path(doc_path).expanduser()
    if raw_path.is_symlink():
        return None
    p = raw_path.resolve(strict=False)
    if not p.exists() or not p.is_file():
        return None
    is_edited = allow_edited or is_edited_document_stem(p.stem)
    try:
        res = _bound_decoder_for_document(p, allow_edited=is_edited)
        if res and res.is_file():
            return res
    except ValueError as exc:
        if (
            str(exc) != "Нарушена безопасная привязка дешифратора: отсутствует привязка к документу"
            and not (is_edited and "файл был изменён" in str(exc))
        ):
            raise
    except (OSError, json.JSONDecodeError):
        pass

    # Интеллектуальный fallback: поиск дешифратора в папке документа и в родительских папках
    base = normalize_document_stem(p.stem)
    curr = p.parent
    for level in range(max_parent_levels + 1):
        candidates = [
            curr / f"{base}_Дешифратор.json",
            curr / f"{base}_дешифратор.json",
            curr / f"{p.stem}_Дешифратор.json",
            curr / f"{p.stem}_дешифратор.json",
            curr / "Дешифратор.json",
            curr / "дешифратор.json",
        ]
        # Также проверяем файлы *[Дд]ешифратор*.json в этой папке
        try:
            for globbed in sorted(curr.glob("*[Дд]ешифратор*.json"))[:50]:
                if globbed not in candidates:
                    candidates.append(globbed)
        except OSError:
            pass

        for cand in candidates:
            if cand.is_file() and not cand.is_symlink():
                try:
                    if cand.stat().st_size <= max_decoder_bytes:
                        data = json.loads(cand.read_text(encoding="utf-8"))
                        if is_valid_decoder_structure(data):
                            meta = data.get(META_KEY) or (data if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) else None)
                            if meta and isinstance(meta, dict) and meta.get("documents"):
                                docs = meta.get("documents", [])
                                norm_doc = normalize_document_stem(p.stem).casefold()
                                has_doc = any(
                                    normalize_document_stem(Path(d.get("path", "")).stem).casefold() == norm_doc
                                    for d in docs if isinstance(d, dict)
                                )
                                in_output_dir = any(
                                    (cand.parent / Path(d.get("path", ""))).parent.resolve() == p.parent.resolve()
                                    for d in docs if isinstance(d, dict)
                                )
                                is_batch = cand.stem.lower() in ("дешифратор", "decoder")
                                if not has_doc and not (is_batch and in_output_dir):
                                    continue
                            return cand.resolve()
                except Exception:
                    pass

        if is_edited and level == 0:
            level_decoders = []
            try:
                for j_file in curr.glob("*.json"):
                    if j_file.is_file() and not j_file.is_symlink() and j_file.stat().st_size <= max_decoder_bytes:
                        try:
                            j_data = json.loads(j_file.read_text(encoding="utf-8"))
                            if is_valid_decoder_structure(j_data) and _is_bound_decoder_payload(j_data):
                                level_decoders.append(j_file.resolve())
                        except Exception:
                            pass
            except OSError:
                pass
            if len(level_decoders) == 1:
                return level_decoders[0]
            elif len(level_decoders) > 1:
                return None

        if curr.parent == curr:
            break
        curr = curr.parent

    return None


RESTORED_SUFFIX = "_восстановлено"


def restored_output_path(document: Path, extension: str | None = None) -> Path:
    """Свободное имя ``<stem>_восстановлено[_N]<ext>``: прежний результат не перезаписывается."""
    document = Path(document)
    extension = extension or document.suffix
    candidate = document.with_name(f"{document.stem}{RESTORED_SUFFIX}{extension}")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        if counter > 9999:
            raise RuntimeError("Нет свободного имени для восстановленного файла")
        candidate = document.with_name(f"{document.stem}{RESTORED_SUFFIX}_{counter}{extension}")
        counter += 1
    return candidate


def _write_atomically(target: Path, writer) -> None:
    """``writer(tmp_path)`` пишет во временный файл рядом; затем ``os.replace``."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = temp_sibling(target, ".tmp" + target.suffix)
    try:
        writer(temp)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


class DocumentRestorer:
    """Восстанавливает исходные данные в обезличенном документе по JSON-дешифратору."""

    def __init__(self, mapping_dict, log_callback=None, allow_edited: bool = False, bound_decoder_path: Path | None = None):
        """
        Args:
            mapping_dict: {"[ФИО_1]": "Иванов И.И.", "[Наименование_1]": "ООО Ромашка", ...}
            log_callback: optional callable(str) для логирования
            allow_edited: разрешить восстановление документа с правками/измененным хешем
            bound_decoder_path: опциональный явно связанный путь к файлу-дешифратору
        """
        self.mapping_dict = extract_decoder_mapping(mapping_dict or {})
        meta = (mapping_dict or {}).get(META_KEY) if isinstance(mapping_dict, dict) else None
        self._bound_documents = [
            entry for entry in ((meta or {}).get("documents") or [])
            if isinstance(entry, dict)
        ] if isinstance(meta, dict) else []
        self._document_forms = {}
        self.log = log_callback or (lambda s: None)
        self.case_resolver = ContextCaseResolver()
        self.inflector = EntityInflector()
        self.allow_edited = allow_edited
        self.bound_decoder_path = Path(bound_decoder_path).resolve(strict=True) if bound_decoder_path else None

    def _select_document_forms(self, path_obj):
        """Pick the exact surfaces this document used (see collect_document_forms)."""
        self._document_forms = {}
        if not self._bound_documents:
            return
        try:
            doc_hash = _sha256(path_obj)
        except OSError:
            return
        entry = next((e for e in self._bound_documents if e.get("sha256") == doc_hash), None)
        if entry is None:
            stem = normalize_document_stem(path_obj.stem).casefold()
            named = [
                e for e in self._bound_documents
                if normalize_document_stem(Path(str(e.get("path", ""))).stem).casefold() == stem
            ]
            entry = named[0] if len(named) == 1 else None
        forms = entry.get("forms") if entry else None
        if isinstance(forms, dict):
            self._document_forms = {
                key: value for key, value in forms.items()
                if isinstance(value, dict) and value
                and all(isinstance(c, str) and isinstance(v, str) for c, v in value.items())
            }

    def _restored_value(self, placeholder, text, start):
        value = self.mapping_dict[placeholder]
        if isinstance(value, str):
            return value
        own = self._document_forms.get(placeholder)
        fallback = next(iter(own)) if own else value.get("case", "NOMINATIVE")
        target_case = self.case_resolver.resolve(text, start, fallback)
        if own:
            if target_case in own:
                return own[target_case]
            first_case, surface = next(iter(own.items()))
            record = dict(value, original=surface, case=first_case, forms=dict(own))
            return self.inflector.inflect(record, target_case)
        return self.inflector.inflect(value, target_case)

    def _verify_document(self, path):
        path_obj = Path(path).resolve(strict=True)
        self._select_document_forms(path_obj)
        if self.bound_decoder_path is not None:
            # Явный выбор пользователя. Если дешифратор содержит привязку к
            # документам, документ обязан в ней быть (по sha256, а для
            # правленого документа — по имени); иначе это чужой дешифратор.
            raw_mapping = json.loads(self.bound_decoder_path.read_text(encoding="utf-8"))
            mapping = extract_decoder_mapping(raw_mapping)
            if mapping != self.mapping_dict:
                raise ValueError("Выбранный дешифратор не принадлежит документу")
            meta = raw_mapping.get(META_KEY) if isinstance(raw_mapping, dict) else None
            if meta is None and isinstance(raw_mapping, dict) and raw_mapping.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2):
                meta = raw_mapping
            entries = [d for d in (meta or {}).get("documents", []) if isinstance(d, dict)] if isinstance(meta, dict) else []
            if not entries:
                self.log("Внимание: дешифратор без привязки к документу; использован по явному выбору пользователя")
                return
            doc_hash = _sha256(path_obj)
            if any(entry.get("sha256") == doc_hash for entry in entries):
                return
            is_edited = self.allow_edited or is_edited_document_stem(path_obj.stem)
            norm_doc = normalize_document_stem(path_obj.stem).casefold()
            if is_edited and any(
                normalize_document_stem(Path(str(entry.get("path", ""))).stem).casefold() == norm_doc
                for entry in entries
            ):
                return
            is_batch = bool(re.fullmatch(r"(?:дешифратор|decoder)(?:_\d+)?", self.bound_decoder_path.stem.lower()))
            if is_edited and is_batch and self.bound_decoder_path.parent == path_obj.parent:
                return
            raise ValueError("Выбранный дешифратор не принадлежит документу")

        is_edited = self.allow_edited or is_edited_document_stem(path_obj.stem)
        try:
            decoder = _bound_decoder_for_document(path_obj, allow_edited=is_edited)
        except ValueError:
            decoder = _unbound_sibling_decoder(path_obj)
            if decoder is None:
                raise
            self.log("Внимание: дешифратор без привязки к документу; выбран по имени в папке документа")
        raw_mapping = json.loads(decoder.read_text(encoding="utf-8"))
        mapping = extract_decoder_mapping(raw_mapping)
        if mapping != self.mapping_dict:
            raise ValueError("Выбранный дешифратор не принадлежит документу")

    def apply_replacements(self, text):
        """Применяет замены по маппингу. Сортирует ключи по длине (длинные сначала)."""
        if not text or not self.mapping_dict:
            return text
        keys = sorted(self.mapping_dict.keys(), key=len, reverse=True)
        pattern = re.compile("|".join(re.escape(key) for key in keys))

        def replace(match):
            return self._restored_value(match.group(0), text, match.start())

        return pattern.sub(replace, text)

    def _restore_paragraph(self, paragraph):
        """Restore tokens in OOXML text nodes without flattening run styles.

        Placeholders may be split across Word runs.  Replacing from right to
        left lets us keep hyperlinks, fields, content-control wrappers and all
        unaffected run formatting; only the first text node of a token receives
        the restored value.
        """

        try:
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            nodes = list(paragraph._p.xpath(".//w:t | .//w:instrText", namespaces=ns))
        except Exception:
            from docx.oxml.ns import qn
            nodes = list(paragraph._p.iter(qn("w:t")))
        if not nodes:
            return 0
        keys = sorted(self.mapping_dict, key=len, reverse=True)
        if not keys:
            return 0
        pattern = re.compile("|".join(re.escape(key) for key in keys))
        changes = 0
        _MAX_RESTORE_PASSES = 500
        while True:
            if changes >= _MAX_RESTORE_PASSES:
                logger.error(
                    "Превышен лимит итераций (%d) при восстановлении параграфа; "
                    "возможна рекурсивная замена в маппинге дешифратора",
                    _MAX_RESTORE_PASSES,
                )
                break
            current = "".join(node.text or "" for node in nodes)
            matches = list(pattern.finditer(current))
            if not matches:
                return changes
            match = matches[-1]
            replacement = self._restored_value(match.group(0), current, match.start())

            offsets = []
            cursor = 0
            for node in nodes:
                length = len(node.text or "")
                offsets.append((cursor, cursor + length, node))
                cursor += length
            touched = [item for item in offsets if item[0] < match.end() and match.start() < item[1]]
            if not touched:
                return changes
            first_start, _first_end, first_node = touched[0]
            last_start, _last_end, last_node = touched[-1]
            first_text = first_node.text or ""
            last_text = last_node.text or ""
            prefix = first_text[: match.start() - first_start]
            suffix = last_text[match.end() - last_start :]
            if first_node is last_node:
                first_node.text = prefix + replacement + suffix
            else:
                first_node.text = prefix + replacement
                for _start, _end, node in touched[1:-1]:
                    node.text = ""
                last_node.text = suffix
            changes += 1

    def restore_docx(self, doc_path, output_path=None):
        """
        Восстанавливает DOCX: обходит параграфы, таблицы, колонтитулы, врезки и SDT.
        Возвращает (success: bool, message: str).
        """
        self._verify_document(doc_path)
        try:
            from docx import Document
            from docx.text.paragraph import Paragraph
        except ImportError:
            return False, "Библиотека python-docx не установлена"

        doc_path = Path(doc_path)
        if output_path is None:
            output_path = restored_output_path(doc_path, ".docm" if doc_path.suffix.casefold() == ".docm" else ".docx")
        else:
            output_path = Path(output_path)

        read_path = None
        try:
            read_path = _docm_as_docx_for_reading(doc_path) if doc_path.suffix.casefold() == ".docm" else doc_path
            doc = Document(str(read_path))
        except Exception as e:
            logger.warning("Ошибка открытия DOCX: %s", e)
            return False, f"Не удалось открыть документ: {e}"
        finally:
            if read_path is not None and read_path != doc_path:
                read_path.unlink(missing_ok=True)

        total_replacements = 0
        processed_elements = set()

        # 1. Основной текст
        for i, para in enumerate(doc.paragraphs):
            try:
                processed_elements.add(para._p)
                if para.text and self.mapping_dict:
                    total_replacements += self._restore_paragraph(para)
            except Exception as e:
                logger.warning("Ошибка при обработке параграфа %s: %s", i, e)
                self.log(f"[Пар.{i}] Пропущен (ошибка): {e}")

        # 2. Таблицы
        for t_idx, table in enumerate(doc.tables):
            try:
                for r_idx, row in enumerate(table.rows):
                    try:
                        for c_idx, cell in enumerate(row.cells):
                            try:
                                for para in cell.paragraphs:
                                    try:
                                        processed_elements.add(para._p)
                                        if para.text and self.mapping_dict:
                                            total_replacements += self._restore_paragraph(para)
                                    except Exception as e:
                                        logger.warning("Ошибка параграфа в ячейке: %s", e)
                            except Exception as e:
                                logger.warning("Ошибка ячейки Таб.%s Р.%s Я.%s: %s", t_idx, r_idx, c_idx, e)
                                self.log(f"[Таб.{t_idx} Р.{r_idx} Я.{c_idx}] Пропущена: {e}")
                    except Exception as e:
                        logger.warning("Ошибка строки таблицы: %s", e)
            except Exception as e:
                logger.warning("Ошибка таблицы %s: %s", t_idx, e)

        # 3. Колонтитулы (параграфы и таблицы)
        for s_idx, section in enumerate(doc.sections):
            try:
                for block, name in [(section.header, "header"), (section.footer, "footer")]:
                    try:
                        for para in block.paragraphs:
                            try:
                                processed_elements.add(para._p)
                                if para.text and self.mapping_dict:
                                    total_replacements += self._restore_paragraph(para)
                            except Exception as e:
                                logger.warning("Ошибка параграфа в %s: %s", name, e)
                        for tbl in getattr(block, 'tables', []) or []:
                            try:
                                for row in tbl.rows:
                                    try:
                                        for cell in row.cells:
                                            try:
                                                for para in cell.paragraphs:
                                                    try:
                                                        processed_elements.add(para._p)
                                                        if para.text and self.mapping_dict:
                                                            total_replacements += self._restore_paragraph(para)
                                                    except Exception as e:
                                                        logger.warning("Ошибка параграфа в ячейке %s: %s", name, e)
                                            except Exception as e:
                                                logger.warning("Ошибка ячейки в %s: %s", name, e)
                                    except Exception as e:
                                        logger.warning("Ошибка строки в %s: %s", name, e)
                            except Exception as e:
                                logger.warning("Ошибка таблицы в %s: %s", name, e)
                    except Exception as e:
                        logger.warning("Ошибка блока %s секции %s: %s", name, s_idx, e)
            except Exception as e:
                logger.warning("Ошибка секции %s: %s", s_idx, e)

        # 4. Текстовые врезки (Text Boxes: w:txbxContent)
        try:
            for p_elm in doc.element.xpath(".//w:txbxContent//w:p"):
                if p_elm not in processed_elements:
                    processed_elements.add(p_elm)
                    try:
                        total_replacements += self._restore_paragraph(Paragraph(p_elm, doc))
                    except Exception as e:
                        logger.warning("Ошибка восстановления текстовой врезки: %s", e)
        except Exception as e:
            logger.warning("Ошибка обхода TextBoxes: %s", e)

        # 5. Элементы управления содержимым (SDT: Structured Document Tags)
        try:
            for p_elm in doc.element.xpath(".//w:sdt//w:sdtContent//w:p"):
                if p_elm not in processed_elements:
                    processed_elements.add(p_elm)
                    try:
                        total_replacements += self._restore_paragraph(Paragraph(p_elm, doc))
                    except Exception as e:
                        logger.warning("Ошибка восстановления SDT: %s", e)
        except Exception as e:
            logger.warning("Ошибка обхода SDT: %s", e)

        # 6. Остальные абзацы любой глубины (вложенные таблицы, врезки и SDT
        # в колонтитулах) — симметрично обходу при обезличивании.
        stories = [(doc.element.body, doc)]
        seen_stories = set()
        for section in doc.sections:
            for block in (section.header, section.first_page_header, section.even_page_header,
                          section.footer, section.first_page_footer, section.even_page_footer):
                try:
                    if block.is_linked_to_previous:
                        continue
                    element = block._element
                except Exception:
                    continue
                if element not in seen_stories:
                    seen_stories.add(element)
                    stories.append((element, block))
        for story_root, story_parent in stories:
            for p_elm in story_root.xpath(".//w:p"):
                if p_elm in processed_elements:
                    continue
                processed_elements.add(p_elm)
                try:
                    total_replacements += self._restore_paragraph(Paragraph(p_elm, story_parent))
                except Exception as e:
                    logger.warning("Ошибка восстановления вложенного абзаца: %s", e)

        # 7. Всё, что обезличивается вне абзацев: атрибуты (alt-text, поля форм,
        # переменные), диаграммы, SmartArt, сноски и примечания.
        total_replacements += self._restore_side_parts(doc)

        def _save(temp_path):
            if doc_path.suffix.casefold() == ".docm" and Path(output_path).suffix.casefold() == ".docm":
                save_docm_preserving_vba(doc_path, doc, temp_path)
            else:
                doc.save(str(temp_path))

        try:
            _write_atomically(output_path, _save)
        except Exception as e:
            return False, f"Ошибка сохранения: {e}"

        self.log(f"Восстановлено замен: {total_replacements}")
        return True, f"Сохранено: {output_path}"

    def _restore_side_parts(self, doc) -> int:
        if not self.mapping_dict:
            return 0
        from docx.opc.part import XmlPart
        from lxml import etree
        from office_drawingml import parse_xml, serialize_xml

        # У элементов python-docx ``.text`` — свойство абзаца или прогона,
        # а не текстовый узел XML, поэтому берётся дескриптор самого lxml.
        node_text = etree._Element.text

        def restore_tree(root) -> int:
            changed = 0
            for element in root.iter():
                if not isinstance(element.tag, str):
                    continue
                text = node_text.__get__(element)
                if text:
                    value = self.apply_replacements(text)
                    if value != text:
                        node_text.__set__(element, value)
                        changed += 1
                for attr, old in list(element.attrib.items()):
                    value = self.apply_replacements(old)
                    if value != old:
                        element.set(attr, value)
                        changed += 1
            return changed

        total = 0
        for part in list(doc.part.package.iter_parts()):
            name = str(part.partname).lower()
            if not (name.startswith("/word/") and name.endswith(".xml")):
                continue
            try:
                if isinstance(part, XmlPart):
                    total += restore_tree(part.element)
                    continue
                root = parse_xml(part.blob)
                changed = restore_tree(root)
                if changed:
                    part._blob = serialize_xml(root)
                    total += changed
            except Exception as e:
                logger.warning("Ошибка восстановления части %s: %s", name, e)
        return total

    def restore_excel(self, xlsx_path, output_path=None):
        """Восстанавливает Excel. Возвращает (success, message)."""
        self._verify_document(xlsx_path)
        try:
            from openpyxl import load_workbook
        except ImportError:
            return False, "Библиотека openpyxl не установлена"

        xlsx_path = Path(xlsx_path)
        if xlsx_path.suffix.lower() == ".xls":
            return False, "Устаревший бинарный формат .xls не поддерживается. Сохраните файл как .xlsx в Excel."
        if output_path is None:
            out_ext = ".xlsm" if xlsx_path.suffix.lower() == ".xlsm" else ".xlsx"
            output_path = restored_output_path(xlsx_path, out_ext)
        else:
            output_path = Path(output_path)

        try:
            wb = load_workbook(str(xlsx_path), keep_vba=(xlsx_path.suffix.lower() == ".xlsm"))
        except Exception as e:
            return False, f"Не удалось открыть Excel: {e}"

        from xlsx_semantic import (
            close_workbook, rename_sheet_references, restore_sheet_title,
        )
        try:
            total_replacements = 0
            # Названия листов: «(ФИО_1)» → исходное значение, затем ссылки формул.
            title_changes = {}
            if self.mapping_dict:
                for ws in wb.worksheets:
                    restored_title = restore_sheet_title(ws.title, self.mapping_dict, self.apply_replacements)
                    if restored_title == ws.title:
                        continue
                    taken = {s.title.lower() for s in wb.worksheets if s is not ws}
                    if restored_title.lower() in taken:
                        self.log(f"Название листа не восстановлено: имя уже занято ({ws.title})")
                        continue
                    title_changes[ws.title] = restored_title
                    ws.title = restored_title
                    total_replacements += 1
                rename_sheet_references(wb, title_changes)
            for ws in wb.worksheets:
                try:
                    for row in ws.iter_rows():
                        for cell in row:
                            try:
                                if isinstance(cell.value, str) and cell.value and self.mapping_dict:
                                    new_val = self.apply_replacements(cell.value)
                                    if new_val != cell.value:
                                        cell.value = new_val
                                        total_replacements += 1
                            except Exception as e:
                                logger.warning("Ошибка ячейки Excel %s: %s", cell.coordinate, e)
                except Exception as e:
                    logger.warning("Ошибка листа %s: %s", ws.title, e)

            if self.mapping_dict:
                from xlsx_surfaces import transform_workbook_surfaces

                def _restore(text):
                    restored_text = self.apply_replacements(text)
                    return restored_text, int(restored_text != text)

                total_replacements += transform_workbook_surfaces(wb, _restore)

            try:
                _write_atomically(output_path, lambda temp_path: wb.save(str(temp_path)))
            except Exception as e:
                return False, f"Ошибка сохранения Excel: {e}"

            self.log(f"Восстановлено замен в Excel: {total_replacements}")
            return True, f"Сохранено: {output_path}"
        finally:
            close_workbook(wb)


    def restore_markdown(self, md_path, output_path=None):
        """Восстанавливает Markdown-документ (.md). Возвращает (success, message)."""
        self._verify_document(md_path)
        md_path = Path(md_path)
        if output_path is None:
            output_path = restored_output_path(md_path, ".md")
        else:
            output_path = Path(output_path)

        try:
            text = md_path.read_text(encoding="utf-8")
        except Exception as e:
            return False, f"Не удалось прочитать Markdown: {e}"

        total_replacements = 0
        if self.mapping_dict and text:
            keys = sorted(self.mapping_dict.keys(), key=len, reverse=True)
            pattern = re.compile("|".join(re.escape(k) for k in keys))

            def replace(match):
                return self._restored_value(match.group(0), text, match.start())

            restored, total_replacements = pattern.subn(replace, text)
        else:
            restored = text

        try:
            _write_atomically(output_path, lambda temp_path: temp_path.write_text(restored, encoding="utf-8"))
        except Exception as e:
            return False, f"Ошибка сохранения Markdown: {e}"

        self.log(f"Восстановлено замен в Markdown: {total_replacements}")
        return True, f"Сохранено: {output_path}"

    def restore_text(self, text_path, output_path=None):
        """Восстанавливает текстовый документ (.txt, .log, .csv, .json). Возвращает (success, message)."""
        self._verify_document(text_path)
        text_path = Path(text_path)
        if output_path is None:
            output_path = restored_output_path(text_path)
        else:
            output_path = Path(output_path)

        encoding = "utf-8"
        try:
            raw_bytes = text_path.read_bytes()
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text = raw_bytes.decode("cp1251", errors="replace")
                encoding = "cp1251"
        except Exception as e:
            return False, f"Не удалось прочитать текстовый файл: {e}"

        total_replacements = 0
        if self.mapping_dict and text:
            keys = sorted(self.mapping_dict.keys(), key=len, reverse=True)
            pattern = re.compile("|".join(re.escape(k) for k in keys))

            def replace(match):
                return self._restored_value(match.group(0), text, match.start())

            restored, total_replacements = pattern.subn(replace, text)
        else:
            restored = text

        try:
            _write_atomically(output_path, lambda temp_path: temp_path.write_text(restored, encoding=encoding))
        except Exception as e:
            return False, f"Ошибка сохранения текстового файла: {e}"

        self.log(f"Восстановлено замен в тексте: {total_replacements}")
        return True, f"Сохранено: {output_path}"

    def restore_pptx(self, pptx_path, output_path=None):
        """Восстанавливает презентацию PowerPoint (.pptx, .pptm). Возвращает (success, message)."""
        self._verify_document(pptx_path)
        from presentation_anonymizer import restore_pptx
        pptx_path = Path(pptx_path)
        if output_path is None:
            output_path = restored_output_path(pptx_path)
        else:
            output_path = Path(output_path)
        return restore_pptx(pptx_path, output_path, self.mapping_dict)


def _same_file(first: str | Path, second: Path) -> bool:
    """Тот же файл с учётом регистронезависимых ФС и жёстких ссылок."""
    first = Path(first)
    try:
        return os.path.samefile(first, second)
    except OSError:
        return first.resolve() == second


def restore_document(
    doc_path: str | Path,
    decoder_path: str | Path | None = None,
    output_path: str | Path | None = None,
    allow_edited: bool = False,
) -> Path:
    """Восстанавливает обезличенный документ (.docx/.xlsx/.pptx/.md/.txt) с криптографической проверкой привязки дешифратора."""
    doc_p = Path(doc_path).resolve(strict=True)
    if output_path is not None and _same_file(output_path, doc_p):
        raise ValueError("Путь результата совпадает с восстанавливаемым документом")
    is_edited = allow_edited or is_edited_document_stem(doc_p.stem)
    if decoder_path is None:
        dec_p = find_decoder_near_document(doc_p, allow_edited=is_edited)
        if dec_p is None:
            raise ValueError("Нарушена безопасная привязка дешифратора: отсутствует привязка к документу")
    else:
        dec_raw = Path(decoder_path)
        if dec_raw.is_symlink():
            raise ValueError("Выбранный дешифратор является символической ссылкой")
        dec_p = dec_raw.resolve(strict=True)
        # An explicitly selected decoder is still required to be the exact
        # cryptographically bound decoder for this output if provenance sidecar exists.
        sidecar = doc_p.with_name(doc_p.name + ".provenance.json")
        if sidecar.exists():
            bound = find_decoder_near_document(doc_p, allow_edited=False)
            if bound is None or bound != dec_p:
                raise ValueError("Выбранный дешифратор не привязан к документу")
        else:
            data = json.loads(dec_p.read_text(encoding="utf-8"))
            if not is_valid_decoder_structure(data):
                raise ValueError("Выбранный дешифратор имеет неверную структуру")
            meta = data.get(META_KEY) or (data if data.get("schema") in (BINDING_SCHEMA_V2, DECODER_SCHEMA_V2) else None)
            if meta and isinstance(meta, dict) and meta.get("documents"):
                norm_doc = normalize_document_stem(doc_p.stem).casefold()
                doc_entries = meta.get("documents", [])
                has_matching_stem = any(
                    normalize_document_stem(Path(e.get("path", "")).stem).casefold() == norm_doc
                    for e in doc_entries if isinstance(e, dict)
                )
                in_batch_output = any(
                    (dec_p.parent / Path(e.get("path", ""))).parent.resolve() == doc_p.parent.resolve()
                    or dec_p.parent.resolve() == doc_p.parent.resolve()
                    for e in doc_entries if isinstance(e, dict)
                )
                if not has_matching_stem and not is_edited and not in_batch_output:
                    bound = find_decoder_near_document(doc_p, allow_edited=False)
                    if bound is not None and bound != dec_p:
                        raise ValueError("Выбранный дешифратор не привязан к документу")
    if output_path is not None and _same_file(output_path, dec_p):
        raise ValueError("Путь результата совпадает с дешифратором")
    bound_path = dec_p if decoder_path is not None else None
    data = json.loads(dec_p.read_text(encoding="utf-8"))
    restorer = DocumentRestorer(data, allow_edited=is_edited, bound_decoder_path=bound_path)
    suffix = doc_p.suffix.lower()
    if suffix in {".docx", ".docm"}:
        target_out = Path(output_path) if output_path else restored_output_path(doc_p)
        ok, msg = restorer.restore_docx(doc_p, target_out)
    elif suffix in {".xlsx", ".xlsm"}:
        target_out = Path(output_path) if output_path else restored_output_path(doc_p)
        ok, msg = restorer.restore_excel(doc_p, target_out)
    elif suffix in {".pptx", ".pptm"}:
        target_out = Path(output_path) if output_path else restored_output_path(doc_p)
        ok, msg = restorer.restore_pptx(doc_p, target_out)
    elif suffix == ".md":
        target_out = Path(output_path) if output_path else restored_output_path(doc_p)
        ok, msg = restorer.restore_markdown(doc_p, target_out)
    elif suffix in {".txt", ".log", ".csv", ".json"}:
        target_out = Path(output_path) if output_path else restored_output_path(doc_p)
        ok, msg = restorer.restore_text(doc_p, target_out)
    elif suffix == ".pdf":
        raise ValueError("Восстановление PDF не поддерживается: формат является необратимым")
    else:
        raise ValueError(f"Неподдерживаемый формат для восстановления: {doc_p.suffix}")
    if not ok:
        raise RuntimeError(f"Ошибка восстановления: {msg}")
    return target_out
