# -*- coding: utf-8 -*-
"""Модуль анонимизации, извлечения текста и восстановления презентаций PowerPoint (.pptx, .pptm).

Поддерживает работу с форматом OpenXML:
- Текстовые блоки, фигуры и заголовки на слайдах (ppt/slides/slide*.xml)
- Заметки докладчика (ppt/notesSlides/notesSlide*.xml)
- Таблицы на слайдах
- Комментарии обоих форматов и их авторы
- Макеты, образцы слайдов, диаграммы, SmartArt, замещающий текст
- Сохранение разметки, темы и стилей оформления
- Экспорт слайдов в чистый текст (.txt) и Markdown (.md)
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

from lxml import etree

from app_paths import temp_sibling

# Пространства имен OpenXML PresentationML & DrawingML
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

# Регистрируем стандартные префиксы пространств имен для корректной сериализации
ET.register_namespace("a", A_NS)
ET.register_namespace("p", P_NS)
ET.register_namespace("r", R_NS)

NAMESPACES = {"a": A_NS, "p": P_NS, "r": R_NS}


def _natural_slide_sort_key(filename: str) -> int:
    """Извлекает номер слайда для сортировки (например, slide2.xml -> 2)."""
    match = re.search(r"slide(\d+)\.xml", filename, re.IGNORECASE)
    return int(match.group(1)) if match else 999999


def extract_pptx_slides(pptx_path: Path | str) -> List[Dict[str, Any]]:
    """Извлекает структурированный текст слайдов из архива PPTX/PPTM."""
    pptx_p = Path(pptx_path)
    if not pptx_p.exists():
        raise FileNotFoundError(f"Файл презентации не найден: {pptx_p}")

    slides_data: List[Dict[str, Any]] = []

    with zipfile.ZipFile(pptx_p, "r") as zf:
        slide_files = [
            f for f in zf.namelist()
            if re.match(r"^ppt/slides/slide\d+\.xml$", f, re.IGNORECASE)
        ]
        slide_files.sort(key=_natural_slide_sort_key)

        for idx, slide_file in enumerate(slide_files, start=1):
            slide_xml_content = zf.read(slide_file)
            root = ET.fromstring(slide_xml_content)

            paragraphs: List[str] = []
            title: str = ""

            # Ищем абзацы на слайде
            for p_elem in root.findall(".//a:p", NAMESPACES):
                t_nodes = p_elem.findall(".//a:t", NAMESPACES)
                p_text = "".join(t.text or "" for t in t_nodes).strip()
                if p_text:
                    if not title and len(p_text) < 120 and not p_text.startswith(("-", "•", "*")):
                        title = p_text
                    paragraphs.append(p_text)

            # Проверяем наличие заметок докладчика
            notes_file = f"ppt/notesSlides/notesSlide{idx}.xml"
            notes_text: List[str] = []
            if notes_file in zf.namelist():
                try:
                    notes_root = ET.fromstring(zf.read(notes_file))
                    for p_elem in notes_root.findall(".//a:p", NAMESPACES):
                        t_nodes = p_elem.findall(".//a:t", NAMESPACES)
                        nt = "".join(t.text or "" for t in t_nodes).strip()
                        if nt and not re.match(r"^\d+$", nt):  # пропускаем номер слайда в колонтитуле
                            notes_text.append(nt)
                except Exception:
                    pass

            slides_data.append({
                "slide_number": idx,
                "title": title or f"Слайд {idx}",
                "paragraphs": paragraphs,
                "notes": notes_text,
            })

    return slides_data


def pptx_to_text(slides: Sequence[Dict[str, Any]]) -> str:
    """Форматирует слайды презентации в чистый структурированный текст."""
    lines: List[str] = []
    for s in slides:
        num = s.get("slide_number", 1)
        title = s.get("title", f"Слайд {num}")
        lines.append(f"=== Слайд {num}: {title} ===")
        for p in s.get("paragraphs", []):
            lines.append(p)
        if s.get("notes"):
            lines.append("[Заметки:]")
            for n in s.get("notes", []):
                lines.append(f"  * {n}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def pptx_to_markdown(slides: Sequence[Dict[str, Any]]) -> str:
    """Форматирует слайды презентации в стандартный Markdown."""
    lines: List[str] = []
    for s in slides:
        num = s.get("slide_number", 1)
        title = s.get("title", f"Слайд {num}")
        lines.append(f"## Слайд {num}: {title}\n")
        for p in s.get("paragraphs", []):
            if re.match(r"^[-•*]\s+", p):
                lines.append(p)
            else:
                lines.append(f"{p}\n")
        if s.get("notes"):
            lines.append("\n> **Заметки докладчика:**")
            for n in s.get("notes", []):
                lines.append(f"> - {n}")
            lines.append("")
        lines.append("---\n")
    return "\n".join(lines).strip() + "\n"


_UNTOUCHED_PART_RE = re.compile(
    r"^(?:\[Content_Types\]\.xml|.*\.rels|ppt/theme/.*|ppt/(?:presProps|viewProps|tableStyles)\.xml"
    r"|ppt/fonts/.*|docProps/.*|customXml/.*)$",
    re.IGNORECASE,
)
_SLIDE_RE = re.compile(r"^ppt/slides/slide\d+\.xml$", re.IGNORECASE)
_NOTES_RE = re.compile(r"^ppt/notesSlides/notesSlide\d+\.xml$", re.IGNORECASE)
_P188_NS = "http://schemas.microsoft.com/office/powerpoint/2018/8/main"


def _part_label(name: str) -> str:
    low = name.lower()
    for prefix, label in (
        ("ppt/slides/", "Слайд"), ("ppt/notesslides/", "Заметки"), ("ppt/comments/", "Комментарий"),
        ("ppt/slidelayouts/", "Макет"), ("ppt/slidemasters/", "Образец слайдов"),
        ("ppt/notesmasters/", "Образец заметок"), ("ppt/handoutmasters/", "Образец выдач"),
        ("ppt/charts/", "Диаграмма"), ("ppt/diagrams/", "SmartArt"),
    ):
        if low.startswith(prefix):
            return label
    return "Часть"


def _neutralize_comment_authors(name: str, data: bytes) -> Tuple[bytes, bool]:
    """Имена авторов комментариев заменяются нейтральными «Автор N»."""
    from office_drawingml import parse_xml, serialize_xml

    low = name.lower()
    if low not in {"ppt/commentauthors.xml", "ppt/authors.xml"}:
        return data, False
    root = parse_xml(data)
    changed = False
    for index, author in enumerate(
        (el for el in root.iter() if isinstance(el.tag, str) and el.tag.rsplit("}", 1)[-1] in {"cmAuthor", "author"}),
        start=1,
    ):
        for attr, value in (("name", f"Автор {index}"), ("initials", f"А{index}"), ("userId", ""), ("providerId", "None")):
            if author.get(attr) is not None and author.get(attr) != value:
                author.set(attr, value)
                changed = True
    return (serialize_xml(root) if changed else data), changed


def _paragraph_texts(root) -> List[str]:
    from office_drawingml import A_NS

    result = []
    for p_elem in root.iter(f"{{{A_NS}}}p"):
        text = "".join(t.text or "" for t in p_elem.iter(f"{{{A_NS}}}t")).strip()
        if text:
            result.append(text)
    return result


def anonymize_pptx(
    pptx_path: Path | str,
    output_path: Path | str,
    anonymize_fn: Callable[[str], Tuple[str, int, List[str]]],
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Tuple[int, List[str], str]:
    """Анонимизирует PPTX/PPTM презентацию с сохранением всех стилей и структуры.

    Обрабатываются все XML-части пакета с текстом (слайды, заметки, макеты,
    образцы, комментарии обоих форматов, диаграммы, SmartArt, alt-text),
    кроме заведомо нетекстовых (темы, свойства показа, связи). Встроенные
    книги диаграмм удаляются вместе со ссылкой: их нельзя обезличить на месте.

    Возвращает (total_replacements, log_data, cleaned_full_text).
    """
    from hidden_data import validate_safe_zip_archive
    from office_drawingml import (
        anonymize_xml_part,
        drop_relationship,
        parse_xml,
        rels_path_for,
        resolve_target,
        serialize_xml,
        strip_content_type_overrides,
    )

    src_p = Path(pptx_path)
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    total_replacements = 0
    all_logs: List[str] = []

    with zipfile.ZipFile(src_p, "r") as zin:
        validate_safe_zip_archive(zin)
        infos = zin.infolist()
        parts: Dict[str, bytes] = {info.filename: zin.read(info.filename) for info in infos}

    # .vml — старые рисунки (подписи и alt-text фигур, элементов управления).
    xml_names = [n for n in parts if n.lower().endswith((".xml", ".vml")) and not _UNTOUCHED_PART_RE.match(n)]
    slides = sorted((n for n in xml_names if _SLIDE_RE.match(n)), key=_natural_slide_sort_key)
    notes = sorted((n for n in xml_names if _NOTES_RE.match(n)), key=_natural_slide_sort_key)
    others = sorted(n for n in xml_names if n not in set(slides) | set(notes))
    ordered = slides + notes + others
    total_steps = max(len(ordered), 1)
    removed_parts: set[str] = set()

    def _transform_for(label: str):
        def _transform(text: str) -> Tuple[str, int]:
            cleaned, count, logs = anonymize_fn(text)
            if count:
                all_logs.extend(f"[{label}] {line}" for line in logs)
            return cleaned, count
        return _transform

    for step, name in enumerate(ordered, start=1):
        label = _part_label(name)
        if progress_callback and (name in slides or name in notes):
            try:
                progress_callback(step, total_steps, f"{label} {_natural_slide_sort_key(name)}")
            except Exception:
                pass
        data, authors_changed = _neutralize_comment_authors(name, parts[name])
        if authors_changed:
            all_logs.append("[Авторы комментариев] Имена заменены нейтральными")
        try:
            new_data, count, chart_rel = anonymize_xml_part(data, _transform_for(label))
        except etree.XMLSyntaxError:
            if not name.lower().endswith(".vml"):
                raise
            # Нестрогий VML (HTML-подобная разметка) не разбирается как XML:
            # часть удаляется, чтобы не вынести исходный текст.
            removed_parts.add(name)
            all_logs.append(f"[{label}] Нечитаемая VML-часть удалена")
            continue
        root = None
        # Старые комментарии PowerPoint хранят текст в p:text, а не в a:p.
        if name.lower().startswith("ppt/comments/") and b"text" in new_data:
            root = parse_xml(new_data)
            for text_elem in root.iter(f"{{{P_NS}}}text"):
                raw = text_elem.text or ""
                if raw.strip():
                    cleaned, repl, logs = anonymize_fn(raw)
                    if cleaned != raw:
                        text_elem.text = cleaned
                        count += max(repl, 1)
                        all_logs.extend(f"[Комментарий] {ln}" for ln in logs)
            if count:
                new_data = serialize_xml(root)
        total_replacements += count
        parts[name] = new_data
        # r:id книги возвращается только для корня chartSpace, при любом имени части.
        if chart_rel:
            rels_name = rels_path_for(name)
            if rels_name in parts:
                parts[rels_name], target = drop_relationship(parts[rels_name], chart_rel)
                if target:
                    embedded = resolve_target(name, target)
                    if embedded in parts:
                        removed_parts.add(embedded)
                        all_logs.append(f"[{label}] Встроенная книга диаграммы удалена")

    for name in removed_parts:
        parts.pop(name, None)
    if removed_parts and "[Content_Types].xml" in parts:
        parts["[Content_Types].xml"] = strip_content_type_overrides(parts["[Content_Types].xml"], removed_parts)

    temp_out = temp_sibling(out_p)
    try:
        with zipfile.ZipFile(temp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in infos:
                if info.filename in parts:
                    zout.writestr(info.filename, parts[info.filename])
        temp_out.replace(out_p)
    finally:
        temp_out.unlink(missing_ok=True)

    slides_for_export: List[Dict[str, Any]] = []
    for idx, name in enumerate(slides, start=1):
        paragraphs = _paragraph_texts(parse_xml(parts[name]))
        title = next((p for p in paragraphs if len(p) < 120 and not p.startswith(("-", "•", "*"))), "")
        slides_for_export.append({"slide_number": idx, "title": title or f"Слайд {idx}",
                                  "paragraphs": paragraphs, "notes": []})
    for n_idx, name in enumerate(notes, start=1):
        if n_idx <= len(slides_for_export):
            slides_for_export[n_idx - 1]["notes"].extend(
                t for t in _paragraph_texts(parse_xml(parts[name])) if not re.match(r"^\d+$", t)
            )

    cleaned_full_text = pptx_to_text(slides_for_export)
    return total_replacements, all_logs, cleaned_full_text


def restore_pptx(
    pptx_path: Path | str,
    output_path: Path | str,
    mapping_dict: Dict[str, str],
) -> Tuple[bool, str]:
    """Восстанавливает исходные данные в PPTX/PPTM презентации по дешифратору.

    Подстановка идёт в разобранное XML-дерево (текст узлов и атрибуты), поэтому
    значения с ``&``, ``<``, ``"`` экранируются сериализатором. Результат
    выдаётся только если каждая XML-часть разбирается и архив цел.
    """
    from office_drawingml import parse_xml, serialize_xml

    src_p = Path(pptx_path)
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    if not mapping_dict:
        return False, "Дешифратор пуст или не содержит соответствий"

    keys = sorted(mapping_dict.keys(), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in keys))

    def _replace_match(m: re.Match) -> str:
        val = mapping_dict.get(m.group(0), m.group(0))
        if isinstance(val, dict):
            return str(val.get("original", ""))
        return str(val)

    def _sub(value):
        if value and pattern.search(value):
            return pattern.sub(_replace_match, value), True
        return value, False

    temp_out = temp_sibling(out_p)
    try:
        from hidden_data import validate_safe_zip_archive

        with zipfile.ZipFile(src_p, "r") as zin:
            validate_safe_zip_archive(zin)
            infos = zin.infolist()
            parts = {info.filename: zin.read(info.filename) for info in infos}

        for name, data in parts.items():
            if not name.lower().endswith(".xml") or not pattern.search(data.decode("utf-8", errors="ignore")):
                continue
            root = parse_xml(data)
            changed = False
            for element in root.iter():
                if not isinstance(element.tag, str):
                    continue
                element.text, hit_text = _sub(element.text)
                element.tail, hit_tail = _sub(element.tail)
                changed = changed or hit_text or hit_tail
                for attr, value in list(element.attrib.items()):
                    new_value, hit = _sub(value)
                    if hit:
                        element.set(attr, new_value)
                        changed = True
            if changed:
                parts[name] = serialize_xml(root)

        with zipfile.ZipFile(temp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in infos:
                zout.writestr(info.filename, parts[info.filename])
        with zipfile.ZipFile(temp_out, "r") as check:
            if check.testzip() is not None:
                raise ValueError("архив повреждён после восстановления")
            for name in check.namelist():
                if name.lower().endswith((".xml", ".rels")):
                    parse_xml(check.read(name))
        temp_out.replace(out_p)
        return True, "Презентация успешно восстановлена"
    except Exception as exc:
        return False, f"Ошибка восстановления PPTX: {type(exc).__name__}: {exc}"
    finally:
        temp_out.unlink(missing_ok=True)
