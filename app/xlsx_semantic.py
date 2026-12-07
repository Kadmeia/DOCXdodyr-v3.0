"""Deterministic, header-aware privacy rules for spreadsheets.

Free-form NER is useful in prose, but columnar workbooks already declare the
meaning of a value in their headers.  These helpers keep inventory/business
registries stable and mask short numeric identifiers that an NER model cannot
classify reliably when it sees the value alone.
"""

from __future__ import annotations

import re
from pathlib import Path


_DATE = re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[.](?:0?[1-9]|1[0-2])[.](?:19|20)\d{2}(?!\d)")
_ACCOUNT = re.compile(r"(?<!\d)(?:\d[ \u00a0]*){20}(?!\d)")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])", re.I)
_PHONE = re.compile(r"(?<!\d)(?:\+?7|8|9)[\s\u00a0()\-–—‒]*(?:\d[\s\u00a0()\-–—‒]*){9,11}(?!\d)")
_DOC_AFTER_NUMBER = re.compile(r"(?i)(?P<prefix>\b(?:сч[её]т(?:у|а)?|сч\.?|счету)\s*№\s*)(?P<value>[A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9./\-]*)")


def _norm(value) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def sheet_profile(rows, title: str = "") -> str:
    first = [_norm(v) for row in rows[:3] for v in row]
    joined = " | ".join(first)
    top = " | ".join(_norm(v) for row in rows[:12] for v in row)
    if "инвентарный номер" in joined or _norm(title) in {"мц", "ос", "ано осв"}:
        return "inventory"
    if "полное наименование фсо" in joined:
        return "public_org_registry"
    if "полное наименование ип" in joined:
        return "sole_trader_registry"
    if "назначение платежа" in joined and ("вх.номер" in joined or "контрагент" in joined):
        return "payment_register"
    if "назначение платежа" in joined and "номер документа" in joined:
        return "bank_operations"
    if "владелец счета" in joined or "владелец счёта" in joined:
        return "simple_bank_statement"
    if _norm(title).startswith("выписка"):
        return "bank_statement"
    if "образец заполнения платежного поручения" in top:
        return "payment_order"
    if "организация" in joined and "телефон" in joined and "сайт" in joined:
        return "supplier_directory"
    return "generic"


def header_map(rows):
    """Return the most useful top-row header for each column."""
    result = {}
    for row in rows[:12]:
        for col, value in enumerate(row):
            n = _norm(value)
            if n and col not in result:
                result[col] = n
        if len(result) >= max((len(r) for r in rows[:12]), default=0):
            break
    return result


def mask_filename(name: str, placeholder) -> str:
    def safe(label, value):
        return placeholder(label, value).replace("/", "-")

    stem, suffix = Path(name).stem, Path(name).suffix
    stem = _ACCOUNT.sub(lambda m: safe("RU_ACCOUNT", m.group(0)), stem)
    stem = re.sub(r"(?i)(\b(?:бик\s*)?)(\d{9})(?!\d)",
                  lambda m: m.group(1) + safe("BIK", m.group(2)), stem)
    stem = _DATE.sub(lambda m: safe("DATE", m.group(0)), stem)
    stem = re.sub(r"(?i)(\bсч[её]т\s*№\s*)([\w./-]+)",
                  lambda m: m.group(1) + safe("DOCUMENT_NUMBER", m.group(2)), stem)
    return stem + suffix


def mask_sheet_title(title: str, placeholder) -> str:
    def safe(label, original):
        return placeholder(label, original).replace("[", "(").replace("]", ")").replace("/", "-")

    value = _ACCOUNT.sub(lambda m: safe("RU_ACCOUNT", m.group(0)), title)
    return value[:31]


_SHEET_FORBIDDEN = re.compile(r"[\\/*?:]")


# Плейсхолдер в «косых» скобках: ``/ФИО_1/``.
_SLASH_TOKEN = re.compile(r"/([^\W\d_][^/()\[\]]{0,40}_\d+)/")


def sheet_token(text: str) -> str:
    """Допустимое имя листа: ``[ТОКЕН]`` → ``(ТОКЕН)``, запрещённые символы → ``-``, ≤ 31."""
    value = _SLASH_TOKEN.sub(r"(\1)", str(text)).replace("[", "(").replace("]", ")")
    value = _SHEET_FORBIDDEN.sub("-", value)
    value = re.sub(r"\s+", " ", value).strip().strip("'")
    return (value[:31].rstrip() or "Лист")


def restore_sheet_title(title: str, mapping, apply_replacements) -> str:
    """Обратное к :func:`sheet_token`: ``(ТОКЕН)`` → значение из дешифратора.

    Скобки заменяются только для токенов, которые есть в ``mapping``, поэтому
    обычные скобочные названия листов не меняются.
    """
    def bracket(match):
        for key in (f"[{match.group(1)}]", f"/{match.group(1)}/"):
            if key in mapping:
                return key
        return match.group(0)

    candidate = re.sub(r"\(([^()\[\]]+)\)", bracket, title)
    if candidate == title:
        return title
    restored = apply_replacements(candidate)
    restored = _SHEET_FORBIDDEN.sub("-", restored).replace("[", "(").replace("]", ")").strip().strip("'")
    return restored[:31].rstrip() or title


def _quote_sheet(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def _rewrite_chart_formulas(obj, rewrite, seen) -> int:
    """Ссылки рядов диаграммы openpyxl (``*.f``) на переименованные листы."""
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    changed = 0
    for key, value in list(vars(obj).items()):
        if key == "f" and isinstance(value, str):
            new_value = rewrite(value)
            if new_value != value:
                setattr(obj, key, new_value)
                changed += 1
        elif isinstance(value, (list, tuple)):
            for item in value:
                if type(item).__module__.startswith("openpyxl."):
                    changed += _rewrite_chart_formulas(item, rewrite, seen)
        elif type(value).__module__.startswith("openpyxl.") and hasattr(value, "__dict__"):
            changed += _rewrite_chart_formulas(value, rewrite, seen)
    return changed


def anonymize_workbook_chart_text(ws, transform) -> int:
    """Преобразует строковые кэши и литеральные подписи диаграмм листа
    (``StrVal``, ``SeriesLabel.v``) — при обезличивании и восстановлении;
    числовые ряды (``NumVal``) не меняются."""
    from openpyxl.chart.data_source import StrVal
    from openpyxl.chart.series import SeriesLabel

    seen: set[int] = set()
    total = 0

    def walk(obj):
        nonlocal total
        if id(obj) in seen:
            return
        seen.add(id(obj))
        if isinstance(obj, (StrVal, SeriesLabel)) and isinstance(obj.v, str) and obj.v.strip():
            cleaned, count = transform(obj.v)
            if cleaned != obj.v:
                obj.v = cleaned
                total += max(count, 1)
        for value in list(vars(obj).values()):
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if type(item).__module__.startswith("openpyxl.") and hasattr(item, "__dict__"):
                    walk(item)

    for chart in getattr(ws, "_charts", []) or []:
        walk(chart)
    return total


def rename_sheet_references(wb, title_changes) -> int:
    """Переписывает ссылки ``'Лист'!A1``/``Лист!A1`` в формулах, именованных
    диапазонах, внутренних гиперссылках, проверке данных и условном форматировании."""
    if not title_changes:
        return 0
    patterns = []
    for old, new in title_changes.items():
        quoted = re.escape(_quote_sheet(old)) + "!"
        bare = r"(?<![\w.'])" + re.escape(old) + "!" if re.fullmatch(r"[^\W\d]\w*", old) else None
        regex = re.compile(quoted + ("|" + bare if bare else ""))
        patterns.append((regex, _quote_sheet(new) + "!"))

    def rewrite(text):
        for regex, replacement in patterns:
            text = regex.sub(lambda _m, r=replacement: r, text)
        return text

    changed = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, str) and value.startswith("="):
                    new_value = rewrite(value)
                    if new_value != value:
                        cell.value = new_value
                        changed += 1
    for defined in wb.defined_names.values():
        text = getattr(defined, "attr_text", None)
        if text:
            new_text = rewrite(text)
            if new_text != text:
                defined.attr_text = new_text
                changed += 1
    def rewrite_attr(obj, attr):
        text = getattr(obj, attr, None)
        if isinstance(text, str) and text:
            new_text = rewrite(text)
            if new_text != text:
                setattr(obj, attr, new_text)
                return 1
        return 0

    for ws in wb.worksheets:
        for defined in getattr(ws, "defined_names", {}).values():
            changed += rewrite_attr(defined, "attr_text")
        # Внутренние гиперссылки, проверка данных и условное форматирование
        # тоже ссылаются на лист по имени.
        for link in getattr(ws, "_hyperlinks", []) or []:
            changed += rewrite_attr(link, "location")
        for row in ws.iter_rows():
            for cell in row:
                if cell.hyperlink is not None:
                    changed += rewrite_attr(cell.hyperlink, "location")
        validations = getattr(getattr(ws, "data_validations", None), "dataValidation", []) or []
        for validation in validations:
            changed += rewrite_attr(validation, "formula1")
            changed += rewrite_attr(validation, "formula2")
        for chart in getattr(ws, "_charts", []) or []:
            changed += _rewrite_chart_formulas(chart, rewrite, set())
        formatting = getattr(ws, "conditional_formatting", None)
        for cf_range in (formatting or []):
            for rule in getattr(cf_range, "rules", []) or []:
                formulas = list(getattr(rule, "formula", None) or [])
                new_formulas = [rewrite(f) if isinstance(f, str) else f for f in formulas]
                if new_formulas != formulas:
                    rule.formula = new_formulas
                    changed += 1
    return changed


def targeted_cell(text: str, profile: str, row: int, col: int, headers, placeholder):
    """Return ``(value, count, handled)`` for a semantically declared cell."""
    if not text.strip():
        return text, 0, profile != "generic"
    header = headers.get(col, "")
    header_rows = {
        "public_org_registry": {0}, "sole_trader_registry": {0},
        "payment_register": {0}, "supplier_directory": {0},
        "bank_operations": {1},
    }
    if row in header_rows.get(profile, set()):
        return text, 0, True

    if profile == "inventory":
        return text, 0, True

    if profile == "public_org_registry":
        if "контакт" not in header:
            return text, 0, True
        result, count = text, 0
        result, n = _EMAIL.subn(lambda m: placeholder("EMAIL", m.group(0)), result); count += n
        # Already-redacted/template telephone fragments contain X and stay intact.
        result, n = _PHONE.subn(lambda m: placeholder("PHONE_NUMBER", m.group(0)), result); count += n
        return result, count, True

    if profile == "sole_trader_registry":
        label = None
        if "полное наименование ип" in header or "сокращенное наименование ип" in header:
            prefix = re.match(r"(?i)^\s*(?:индивидуальный\s+предприниматель|ип)\s+", text)
            start = prefix.end() if prefix else 0
            return text[:start] + placeholder("PER", text[start:].strip()), 1, True
        if header == "инн": label = "INN"
        elif header in {"огрн", "огрнип"}: label = "OGRNIP"
        elif "адрес" in header: label = "ADDRESS"
        if label:
            return placeholder(label, text.strip()), 1, True
        if "контакт" in header:
            result, count = text, 0
            result, n = _EMAIL.subn(lambda m: placeholder("EMAIL", m.group(0)), result); count += n
            result, n = _PHONE.subn(lambda m: placeholder("PHONE_NUMBER", m.group(0)), result); count += n
            return result, count, True
        return text, 0, True

    if profile in {"payment_register", "bank_operations"}:
        if "дата" in header:
            result, n = _DATE.subn(lambda m: placeholder("DATE", m.group(0)), text)
            # ISO-looking spreadsheet dates are identifiers too.
            if not n and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:\s+00:00:00)?", text.strip()):
                return placeholder("DATE", text.strip()), 1, True
            return result, n, True
        if "номер" in header:
            return placeholder("DOCUMENT_NUMBER", text.strip()), 1, True
        if "назначение платежа" in header:
            result, count = _DOC_AFTER_NUMBER.subn(
                lambda m: m.group("prefix") + placeholder("DOCUMENT_NUMBER", m.group("value")), text
            )
            result, n = _DATE.subn(lambda m: placeholder("DATE", m.group(0)), result); count += n
            return result, count, True
        if profile == "payment_register" and "контрагент" in header:
            return placeholder("ORG", text.strip()), 1, True
        return text, 0, profile == "payment_register"

    if profile == "bank_statement":
        result, count = text, 0
        if col == 1 and row >= 17 and re.fullmatch(r"\d+", text.strip()):
            return placeholder("DOCUMENT_NUMBER", text.strip()), 1, True
        if col == 2 and row >= 17 and not text.casefold().startswith("контрагент"):
            return placeholder("ORG", text.strip()), 1, True
        if col == 3:
            rules = ((r"(?i)(БИК\s*:\s*)(\d{9})", "BIK"),
                     (r"(?i)(ИНН\s*:\s*)(\d{10,12})", "INN"),
                     (r"(?i)(Р\s*/\s*С\s*:\s*)((?:\d\s*){20})", "RU_ACCOUNT"))
            for pattern, label in rules:
                result, n = re.subn(pattern, lambda m: m.group(1)+placeholder(label,m.group(2)), result)
                count += n
            return result, count, True
        if col == 5:
            result, count = _DOC_AFTER_NUMBER.subn(lambda m: m.group("prefix")+placeholder("DOCUMENT_NUMBER",m.group("value")), result)
            result, n = _DATE.subn(lambda m: placeholder("DATE",m.group(0)), result); count += n
            return result, count, True
        result, n = _DATE.subn(lambda m: placeholder("DATE",m.group(0)), result); count += n
        result, n = _ACCOUNT.subn(lambda m: placeholder("RU_ACCOUNT",m.group(0)), result); count += n
        result, n = re.subn(r'(?i)(ИНН\s*:\s*)(\d{10,12})',lambda m:m.group(1)+placeholder('INN',m.group(2)),result); count += n
        if "клиент:" in result.casefold():
            prefix, value = result.split(":",1)
            result = prefix+': '+placeholder('ORG',value.strip()); count += 1
        return result, count, True

    if profile == "simple_bank_statement":
        if row == 0 and col == 1: return placeholder("RU_ACCOUNT", text.strip()), 1, True
        if row == 1 and col == 1:
            result,n=_DATE.subn(lambda m:placeholder('DATE',m.group(0)),text); return result,n,True
        if row == 2 and col == 1:
            suffix=' (ИП)' if text.strip().endswith('(ИП)') else ''
            core=text.strip()[:-4].strip() if suffix else text.strip()
            return placeholder('PER',core)+suffix,1,True
        if row == 3 and col == 1: return placeholder('INN',text.strip()),1,True
        if row == 4 and col == 1: return placeholder('BIK',text.strip()),1,True
        if row >= 12 and col == 0:
            result,n=_DATE.subn(lambda m:placeholder('DATE',m.group(0)),text); return result,n,True
        if row >= 12 and col == 1: return placeholder('DOCUMENT_NUMBER',text.strip()),1,True
        if row >= 12 and col == 3:
            prefix=re.match(r'(?i)^\s*(?:ООО|ОБЩЕСТВО\s+С\s+ОГРАНИЧЕННОЙ\s+ОТВЕТСТВЕННОСТЬЮ|ИНДИВИДУАЛЬНЫЙ\s+ПРЕДПРИНИМАТЕЛЬ)\s+',text)
            if prefix and 'предприниматель' in prefix.group(0).casefold():
                return prefix.group(0)+placeholder('PER',text[prefix.end():].strip()),1,True
            return placeholder('ORG',text.strip()),1,True
        return text,0,True

    if profile == "payment_order":
        positions={(5,17):'BIK',(6,17):'RU_ACCOUNT',(8,0):'INN',(8,8):'KPP',(8,17):'RU_ACCOUNT'}
        if (row,col) in positions:
            return placeholder(positions[(row,col)],text.strip()),1,True
        return text,0,False

    if profile == "supplier_directory":
        if header == "организация":
            return placeholder("ORG", text.strip()), 1, True
        if header == "сайт":
            suffix = "*" if text.endswith("*") else ""
            core = text[:-1] if suffix else text
            return placeholder("WEBSITE", core) + suffix, 1, True
        if header == "телефон":
            if "x" in text.casefold() or "х" in text.casefold():
                return text, 0, True
            return placeholder("PHONE_NUMBER", text.strip()), 1, True
        return text, 0, True

    return text, 0, False


def generic_numeric_fallback(text: str, label: str | None, placeholder):
    """Mask short identifiers whose semantics comes from an adjacent label."""
    key = _norm(label)
    direct = {
        "инн": "INN", "кпп": "KPP", "бик": "BIK", "огрн": "OGRN",
        "огрнип": "OGRNIP", "расчетный счет": "RU_ACCOUNT",
        "лицевой счет": "RU_ACCOUNT", "номер счета": "RU_ACCOUNT",
        "номер карты счета": "RU_ACCOUNT", "номер карты / счета": "RU_ACCOUNT",
        "счет": "RU_ACCOUNT", "банковский счет": "RU_ACCOUNT",
        "номер документа": "DOCUMENT_NUMBER",
    }
    if key in direct and re.fullmatch(r"[\d \u00a0./-]+", text.strip()):
        return placeholder(direct[key], text.strip()), 1
    if re.fullmatch(r"\d{20}", text.strip()) and any(w in key for w in ("счет", "счёт", "карт", "account", "р/с")):
        return placeholder("RU_ACCOUNT", text.strip()), 1
    result, count = _DOC_AFTER_NUMBER.subn(
        lambda m: m.group("prefix") + placeholder("DOCUMENT_NUMBER", m.group("value")), text
    )
    return result, count


def close_workbook(workbook):
    """Release both the workbook reader and openpyxl's separate VBA archive."""
    try:
        workbook.close()
    finally:
        archive = getattr(workbook, "vba_archive", None)
        if archive is not None:
            archive.close()
