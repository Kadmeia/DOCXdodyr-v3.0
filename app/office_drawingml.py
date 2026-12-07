# -*- coding: utf-8 -*-
"""Обезличивание текста в XML-частях Office вне основного потока абзацев.

Общий код для DOCX и PPTX: абзацы DrawingML (``a:p``: фигуры, диаграммы,
SmartArt, макеты), строковые кэши диаграмм (``c:strCache``), замещающий
текст картинок и фигур (``descr``/``title``), коды полей Word
(``w:instrText``). Разбор идёт через lxml, поэтому префиксы пространств
имён и ``mc:Ignorable`` сохраняются как в исходнике.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, Optional, Tuple

from lxml import etree

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

# transform(text) -> (новый_текст, число_замен)
TextTransform = Callable[[str], Tuple[str, int]]

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, remove_blank_text=False)


def parse_xml(data: bytes) -> etree._Element:
    return etree.fromstring(data, parser=_PARSER)


def serialize_xml(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _local(tag) -> str:
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def _apply(transform: TextTransform, text: str) -> Tuple[str, int]:
    if not text or not text.strip():
        return text, 0
    new_text, count = transform(text)
    if new_text is None:
        return text, 0
    return new_text, int(count or 0)


# Служебные лексемы кода поля: имя поля, ключи (``\h``) и формат (``\* MERGEFORMAT``).
_FIELD_SYNTAX_RE = re.compile(
    r'''(^\s*[A-Za-z]+(?=\s|$|\\|")|(?<=\s)\\\*\s*[A-Za-z]+|(?<=\s)\\[A-Za-z!@#](?=\s|$|"))''')


def _apply_field(transform: TextTransform, instruction: str) -> Tuple[str, int]:
    """Обезличивает только аргументы кода поля: иначе ``MERGEFORMAT`` или
    ``NUMPAGES`` принимаются за реквизит и поле ломается."""
    pieces = _FIELD_SYNTAX_RE.split(instruction)
    total = 0
    for index in range(0, len(pieces), 2):
        pieces[index], count = _apply(transform, pieces[index])
        total += count
    return "".join(pieces), total


def anonymize_drawingml_paragraphs(root: etree._Element, transform: TextTransform) -> int:
    """``a:p``: текст склеивается по абзацу и пишется в первый ``a:t``."""
    total = 0
    for paragraph in root.iter(f"{{{A_NS}}}p"):
        nodes = list(paragraph.iter(f"{{{A_NS}}}t"))
        if not nodes:
            continue
        original = "".join(node.text or "" for node in nodes)
        cleaned, count = _apply(transform, original)
        if cleaned != original:
            nodes[0].text = cleaned
            for extra in nodes[1:]:
                extra.text = ""
            total += max(count, 1)
    return total


def anonymize_word_paragraphs(root: etree._Element, transform: TextTransform) -> int:
    """``w:p`` вне основного документа (сноски, примечания): текст абзаца
    склеивается и пишется в первый ``w:t``; вложенные абзацы обрабатываются сами."""
    total = 0
    w_p, w_t = f"{{{W_NS}}}p", f"{{{W_NS}}}t"
    for paragraph in root.iter(w_p):
        nodes = [node for node in paragraph.iter(w_t)
                 if next(node.iterancestors(w_p), None) is paragraph]
        if not nodes:
            continue
        original = "".join(node.text or "" for node in nodes)
        cleaned, count = _apply(transform, original)
        if cleaned != original:
            nodes[0].text = cleaned
            nodes[0].set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            for extra in nodes[1:]:
                extra.text = ""
            total += max(count, 1)
    return total


_NUMERIC_CHART_CONTAINERS = {"numCache", "numLit", "numRef", "numDim"}
_CHART_TEXT_LEAVES = {"v", "pt"}


def _inside_numeric(element) -> bool:
    parent = element.getparent()
    while parent is not None:
        if _local(parent.tag) in _NUMERIC_CHART_CONTAINERS:
            return True
        parent = parent.getparent()
    return False


def anonymize_chart_string_cache(root: etree._Element, transform: TextTransform) -> int:
    """Строковые значения диаграммы во всех кэшах и расширениях.

    Обрабатываются листовые ``*:v``/``*:pt`` любого пространства имён
    диаграмм (``c``, ``c15``, ``cx``), кроме числовых кэшей: подписи рядов,
    категорий (в т. ч. многоуровневых), подписи данных из ячеек, chartEx.
    """
    total = 0
    for element in root.iter():
        local = _local(element.tag)
        if len(element) or local not in _CHART_TEXT_LEAVES | {"f"}:
            continue
        text = element.text or ""
        # Строковый кэш из одних цифр (телефон, ИНН) тоже проходит детектор;
        # числовые ряды отсекаются по контейнеру.
        if not text.strip():
            continue
        # Формулы ``c:f`` (ссылки на листы встроенной книги, которая
        # удаляется) обрабатываются и в числовых рядах: имя листа может быть ПДн.
        if local != "f" and _inside_numeric(element):
            continue
        cleaned, count = _apply(transform, text)
        if cleaned != text:
            element.text = cleaned
            total += max(count, 1)
    return total


O_NS = "urn:schemas-microsoft-com:office:office"
# (владелец, атрибут) по локальным именам: текст, видимый пользователю или
# хранящий подпись — alt-text, VML, подсказки ссылок, имена слайдов,
# разделов и фигур, теги, элементы управления содержимым, переменные документа,
# авторы в people.xml.
_TEXT_ATTRS = {
    ("cNvPr", "descr"), ("cNvPr", "title"), ("cNvPr", "name"),
    ("docPr", "descr"), ("docPr", "title"), ("docPr", "name"),
    ("hlinkClick", "tooltip"), ("hlinkHover", "tooltip"), ("hlinkMouseOver", "tooltip"),
    ("hyperlink", "tooltip"),
    ("cSld", "name"), ("section", "name"), ("tag", "val"), ("alias", "val"),
    ("docVar", "val"), ("person", "author"), ("presenceInfo", "userId"),
    ("fldSimple", "instr"),
    # Раскрывающиеся списки и поля форм Word, произвольные показы PowerPoint.
    ("listItem", "displayText"), ("listItem", "value"), ("listEntry", "val"),
    ("statusText", "val"), ("helpText", "val"), ("default", "val"), ("custShow", "name"),
}
_ANY_OWNER_ATTRS = {"alt", f"{{{O_NS}}}title"}


def anonymize_alt_text(root: etree._Element, transform: TextTransform) -> int:
    """Текст в атрибутах: alt-text фигур и картинок (DrawingML и VML), подсказки,
    имена слайдов и разделов, теги, переменные документа, простые поля."""
    total = 0
    for element in root.iter():
        owner = _local(element.tag)
        if not owner:
            continue
        for attr, value in list(element.attrib.items()):
            if not value or not value.strip():
                continue
            if attr not in _ANY_OWNER_ATTRS and (owner, _local(attr)) not in _TEXT_ATTRS:
                continue
            apply = _apply_field if (owner, _local(attr)) == ("fldSimple", "instr") else _apply
            cleaned, count = apply(transform, value)
            if cleaned != value:
                element.set(attr, cleaned)
                total += max(count, 1)
    return total


def _field_instruction_groups(root: etree._Element):
    """Группы ``w:instrText`` одного поля: от ``begin`` до ``separate``/``end``."""
    stack: list = []
    groups: list = []
    for element in root.iter(f"{{{W_NS}}}fldChar", f"{{{W_NS}}}instrText"):
        if _local(element.tag) == "fldChar":
            kind = element.get(f"{{{W_NS}}}fldCharType")
            if kind == "begin":
                stack.append([])
            elif kind in ("separate", "end") and stack:
                group = stack.pop()
                if group:
                    groups.append(group)
        elif stack:
            stack[-1].append(element)
        else:
            groups.append([element])
    groups.extend(group for group in stack if group)
    return groups


def anonymize_field_codes(root: etree._Element, transform: TextTransform) -> int:
    """Коды полей Word: ``w:instrText`` (склеиваются по полю, даже если код
    разбит на несколько прогонов) и ``w:fldSimple/@w:instr``."""
    total = 0
    for nodes in _field_instruction_groups(root):
        original = "".join(node.text or "" for node in nodes)
        cleaned, count = _apply_field(transform, original)
        if cleaned != original:
            nodes[0].text = cleaned
            for extra in nodes[1:]:
                extra.text = ""
            total += max(count, 1)
    return total


def remove_chart_external_data(root: etree._Element) -> Optional[str]:
    """Убирает ссылку диаграммы на встроенную книгу (``c:``/``cx:externalData``);
    возвращает её r:id."""
    rel_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    for element in list(root.iter()):
        if _local(element.tag) != "externalData":
            continue
        rel_id = element.get(rel_attr)
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)
        return rel_id
    return None


def anonymize_xml_part(
    data: bytes,
    transform: TextTransform,
) -> Tuple[bytes, int, Optional[str]]:
    """Обезличивает одну XML-часть. Возвращает (данные, число_замен, r:id книги диаграммы)."""
    root = parse_xml(data)
    total = anonymize_drawingml_paragraphs(root, transform)
    total += anonymize_alt_text(root, transform)
    total += anonymize_field_codes(root, transform)
    removed_rel = None
    if _local(root.tag) == "chartSpace":
        total += anonymize_chart_string_cache(root, transform)
        removed_rel = remove_chart_external_data(root)
    if not total and removed_rel is None:
        return data, 0, None
    return serialize_xml(root), total, removed_rel


def rels_path_for(part_name: str) -> str:
    folder, _, base = part_name.rpartition("/")
    return f"{folder}/_rels/{base}.rels" if folder else f"_rels/{base}.rels"


def resolve_target(part_name: str, target: str) -> str:
    """Абсолютное имя части пакета по относительному Target связи."""
    if target.startswith("/"):
        return target.lstrip("/")
    folder = part_name.rpartition("/")[0]
    parts = [p for p in folder.split("/") if p] if folder else []
    for piece in target.split("/"):
        if piece == "..":
            if parts:
                parts.pop()
        elif piece and piece != ".":
            parts.append(piece)
    return "/".join(parts)


def drop_relationship(rels_data: bytes, rel_id: str) -> Tuple[bytes, Optional[str]]:
    """Удаляет связь по Id; возвращает (новые_данные, Target удалённой связи)."""
    root = parse_xml(rels_data)
    removed_target = None
    for rel in list(root):
        if rel.get("Id") == rel_id:
            removed_target = rel.get("Target")
            root.remove(rel)
    return serialize_xml(root), removed_target


def strip_content_type_overrides(data: bytes, removed_parts: Iterable[str]) -> bytes:
    removed = {"/" + name.lstrip("/") for name in removed_parts}
    if not removed:
        return data
    root = parse_xml(data)
    for child in list(root):
        if child.get("PartName") in removed:
            root.remove(child)
    return serialize_xml(root)


_R_ATTR_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_HYPERLINK_TAGS = {"hlinkClick", "hlinkHover", "hlinkMouseOver"}
_OBJECT_CONTAINERS = {"graphicFrame", "pic", "sp", "cxnSp", "grpSp"}


def relationship_ids(rels_data: bytes) -> set:
    try:
        return {rel.get("Id") for rel in parse_xml(rels_data) if rel.get("Id")}
    except etree.XMLSyntaxError:
        return set()


def drop_dangling_relationship_refs(data: bytes, valid_ids: set) -> Tuple[bytes, int]:
    """Убирает ссылки ``r:*`` на удалённые связи (внешние ссылки, OLE, вложения).

    Гиперссылка удаляется целиком (текст остаётся), объект — вместе с его
    фигурой: иначе PowerPoint считает файл повреждённым.
    """
    root = parse_xml(data)
    removed = 0
    for element in list(root.iter()):
        if not isinstance(element.tag, str) or element.getparent() is None and element is not root:
            continue
        dangling = [
            key for key, value in element.attrib.items()
            if key.startswith("{" + _R_ATTR_NS + "}") and value and value not in valid_ids
        ]
        if not dangling:
            continue
        target = element
        if _local(element.tag) not in _HYPERLINK_TAGS:
            node = element
            while node is not None and _local(node.tag) not in _OBJECT_CONTAINERS:
                node = node.getparent()
            if node is not None and node is not root:
                target = node
        parent = target.getparent()
        if parent is not None:
            parent.remove(target)
            removed += 1
    if not removed:
        return data, 0
    return serialize_xml(root), removed
