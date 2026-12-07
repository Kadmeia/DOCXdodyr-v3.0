# -*- coding: utf-8 -*-
"""Детектор органов государственной власти и судов.

Модуль не зависит от Pullenti: границы органов строятся детерминированной
грамматикой «ядро + ведомство + страна + номер + территория». Категории
``GOV_AUTHORITY`` и ``COURT`` по умолчанию выключены; бэкенд вызывает
детектор только для включённых меток.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Callable, Iterable, Optional

GOV_AUTHORITY_LABEL = "GOV_AUTHORITY"
COURT_LABEL = "COURT"
PUBLIC_AUTHORITY_LABELS = frozenset({GOV_AUTHORITY_LABEL, COURT_LABEL})

# ---------------------------------------------------------------------------
# Строительные блоки
# ---------------------------------------------------------------------------

# Пробелы внутри названия; допускается один перенос строки (PDF/OCR).
SP = r"(?:[ \t  ]+|[ \t  ]*\n[ \t  ]*)"
_L = r"(?<![А-Яа-яЁёA-Za-z0-9])"
_R = r"(?![А-Яа-яЁёA-Za-z0-9])"
CAPW = r"[А-ЯЁ][А-ЯЁа-яё]*(?:-[А-ЯЁа-яё]+)*"
RF = r"(?:(?i:российск\w*)" + SP + r"(?i:федераци\w*)|РФ|(?i:россии))"
NUM = r"(?:№|N|No)[  ]?\d+[А-Яа-я]?"
CITY_FED = r"(?i:москв\w*|санкт-петербург\w*|севастопол\w*)"
UNIT = (
    r"(?i:(?:автономн|федеральн|административн|городск|муниципальн)\w*" + SP + r"округ\w*"
    r"|автономн\w*" + SP + r"област\w*"
    r"|муниципальн\w*" + SP + r"(?:район|образовани)\w*"
    r"|(?:сельск|городск)\w*" + SP + r"поселени\w*"
    r"|област(?:ь|и|ью|ей|ям|ями|ях)?|кра(?:й|я|ю|ем|е|ев|ям|ях)|поселени(?:е|я|ю|ем|и|й)"
    r"|район(?:а|у|ом|е|ы|ов|ам|ами|ах)?|округ(?:а|у|ом|е|и|ов|ам|ах)?"
    r"|республик(?:а|и|е|у|ой|ам|ах)?)(?![а-яё])"
)
_PLACE1 = CAPW + r"(?:" + SP + CAPW + r")?" + SP + UNIT
_PLACE2 = (
    # После единицы — только пробел без перевода строки; слово, за которым
    # идут инициалы («района Петров П.П.»), — фамилия, а не топоним.
    UNIT + r"[ \t\u00A0\u202F]+(?:" + CAPW + r"(?![А-ЯЁа-яё-])(?![ \t\u00A0\u202F]*[А-ЯЁ]\.)"
    r"|«[^»\n]{1,60}»|\"[^\"\n]{1,60}\")"
    r"(?:" + SP + r"\(" + CAPW + r"\))?"
)
_PLACE3 = r"(?i:г\.|гор\.|город\w*)" + r"[ \t  ]*" + CAPW
_DASH = r"(?:" + SP + r"?[–—-]" + SP + r"?" + CAPW + r")"
PLACE = r"(?:(?:" + _PLACE1 + r"|" + _PLACE2 + r"|" + _PLACE3 + r"|" + CITY_FED + r")" + _DASH + r"?)"
PLACES = PLACE + r"(?:" + SP + r"(?:и" + SP + r")?" + PLACE + r"){0,2}"
TAIL = r"(?:" + SP + r"(?i:по)" + SP + PLACES + r"|" + SP + PLACES + r")"
PASSPORT_TAIL = r"(?:" + SP + r"в" + SP + r"(?i:районе|городе|г\.)[ \t  ]*" + CAPW + r")"


def _flex(phrase: str, inflect: int) -> str:
    """Регулярное выражение для названия, где первые ``inflect`` слов склоняются."""
    parts = []
    for index, word in enumerate(phrase.split()):
        comma = word.endswith(",")
        word = word.rstrip(",")
        if index < inflect:
            stem = word if len(word) <= 4 else word[:-2] if len(word) > 5 else word[:-1]
            piece = "(?i:" + re.escape(stem) + r")\w*"
        else:
            piece = "(?i:" + re.escape(word) + ")"
        parts.append(piece + ("," if comma else ""))
    return SP.join(parts)


FEDERAL_FULL_NAMES = (
    ("Федеральная налоговая служба", 3),
    ("Федеральная служба судебных приставов", 2),
    ("Федеральная антимонопольная служба", 3),
    ("Федеральная таможенная служба", 3),
    ("Федеральная служба безопасности", 2),
    ("Федеральная служба исполнения наказаний", 2),
    ("Федеральная служба охраны", 2),
    ("Федеральная служба государственной регистрации, кадастра и картографии", 2),
    ("Федеральное агентство по управлению государственным имуществом", 2),
    ("Федеральная служба по надзору в сфере защиты прав потребителей и благополучия человека", 2),
    ("Федеральная служба по надзору в сфере связи, информационных технологий и массовых коммуникаций", 2),
    ("Федеральная служба по надзору в сфере здравоохранения", 2),
    ("Федеральная служба по надзору в сфере образования и науки", 2),
    ("Федеральная служба по надзору в сфере природопользования", 2),
    ("Федеральная служба по труду и занятости", 2),
    ("Федеральная служба по финансовому мониторингу", 2),
    ("Федеральная служба государственной статистики", 2),
    ("Федеральная служба по интеллектуальной собственности", 2),
    ("Федеральная служба по техническому и экспортному контролю", 2),
    ("Федеральная служба по экологическому, технологическому и атомному надзору", 2),
    ("Федеральная служба по ветеринарному и фитосанитарному надзору", 2),
    ("Федеральная служба по гидрометеорологии и мониторингу окружающей среды", 2),
    ("Федеральная служба по аккредитации", 2),
    ("Федеральная служба по регулированию алкогольного рынка", 2),
    ("Федеральная служба войск национальной гвардии Российской Федерации", 2),
    ("Федеральное казначейство", 2),
    ("Федеральная нотариальная палата", 3),
    ("Федеральное медико-биологическое агентство", 3),
    ("Федеральное агентство по делам национальностей", 2),
    ("Федеральное архивное агентство", 3),
    ("Федеральное агентство по туризму", 2),
    ("Федеральное агентство воздушного транспорта", 2),
    ("Федеральное дорожное агентство", 3),
    ("Федеральное агентство морского и речного транспорта", 2),
    ("Федеральное агентство железнодорожного транспорта", 2),
    ("Федеральное агентство по рыболовству", 2),
    ("Федеральное агентство лесного хозяйства", 2),
    ("Федеральное агентство по недропользованию", 2),
    ("Федеральное агентство водных ресурсов", 2),
    ("Федеральное агентство по техническому регулированию и метрологии", 2),
    ("Федеральный фонд обязательного медицинского страхования", 3),
    ("Фонд пенсионного и социального страхования Российской Федерации", 1),
    ("Фонд социального страхования Российской Федерации", 1),
    ("Пенсионный фонд Российской Федерации", 2),
    ("Социальный фонд России", 2),
    ("Следственный комитет Российской Федерации", 2),
    ("Генеральная прокуратура Российской Федерации", 2),
    ("Центральный банк Российской Федерации", 2),
    ("Банк России", 1),
    ("Государственная Дума", 2),
    ("Совет Федерации", 1),
)

MINISTRY_DOMAINS = (
    "внутренних дел", "иностранных дел", "обороны", "юстиции", "финансов", "здравоохранения",
    "культуры", "просвещения", "науки и высшего образования", "промышленности и торговли",
    "природных ресурсов и экологии", "сельского хозяйства", "спорта",
    "строительства и жилищно-коммунального хозяйства", "транспорта", "труда и социальной защиты",
    "цифрового развития, связи и массовых коммуникаций", "экономического развития", "энергетики",
    "по чрезвычайным ситуациям", "природных ресурсов",
)

ROS_STEMS = (
    "Росреестр", "Росимуществ", "Роспотребнадзор", "Роскомнадзор", "Росздравнадзор",
    "Рособрнадзор", "Роструд", "Ростехнадзор", "Росприроднадзор", "Россельхознадзор", "Росстат",
    "Роспатент", "Росстандарт", "Росфинмониторинг", "Росархив", "Росаккредитаци", "Ростуризм",
    "Росавиаци", "Росавтодор", "Росморречфлот", "Росжелдор", "Росрыболовств", "Рослесхоз",
    "Роснедр", "Росводресурс", "Росгидромет", "Росгварди", "Росалкогольрегулировани",
    "Минфин", "Минюст", "Минздрав", "Минтруд", "Минэкономразвити", "Минцифр", "Минтранс",
    "Минстро", "Минобрнаук", "Минпросвещени", "Минкультур", "Минсельхоз", "Минпромторг",
    "Минприрод", "Минэнерго", "Минобороны", "Минспорт",
)
_ROS = r"(?:" + "|".join(re.escape(s) for s in ROS_STEMS) + r")\w*"

FED_ABBR = (
    "ФНС", "ФТС", "ФССП", "ФСБ", "ФСИН", "ФСО", "ФСТЭК", "ФМБА", "ФАДН", "СФР", "ПФР", "ФСС",
    "ФОМС", "ТФОМС", "ГИБДД", "ЗАГС", "МВД", "МЧС", "МИД", "ФМС", "ФАС",
)
TERR_ABBR = (
    "УФНС", "ИФНС", "МИФНС", "УФК", "УФАС", "УМВД", "ОМВД", "УФССП", "ОСП", "ОСФР", "ОПФР",
    "УФМС", "ОУФМС", "ОВД", "УВД", "МРЭО", "УФСИН", "ГУФСИН", "УФСБ", "ТП", "ГУ", "ГУФССП",
    "РОСП", "МОСП", "УФСКН",
)
_FED_ABBR = r"(?:" + "|".join(FED_ABBR) + r")"
_TERR_ABBR = r"(?:" + "|".join(sorted(TERR_ABBR, key=len, reverse=True)) + r")"
_ABBR_TAIL = r"(?:" + SP + r"(?:" + _FED_ABBR + r"))?"

_FEDERAL_FULL = r"(?:" + "|".join(_flex(n, k) for n, k in FEDERAL_FULL_NAMES) + r")"
_MINISTRY_FULL = (
    r"(?i:министерств\w*)" + SP + r"(?:"
    + "|".join(_flex(d, 0) for d in MINISTRY_DOMAINS) + r")"
)
# Ведомство в родительном падеже после слабого ядра («Управление Росреестра»).
BODY = (
    r"(?:" + _MINISTRY_FULL + r"|" + _FEDERAL_FULL + r"|" + _ROS + r"|" + _FED_ABBR
    + r"|(?i:банк\w*)" + SP + r"(?:России|РОССИИ)|(?i:министерств\w*)" + SP + r"(?i:юстиции))"
)
WEAK_CORE = (
    r"(?i:(?:межрайонн|главн|территориальн|региональн)\w*" + SP + r")?"
    r"(?i:следственн\w*" + SP + r"(?:управлени|отдел)\w*"
    r"|нотариальн\w*" + SP + r"палат\w*"
    r"|законодательн\w*" + SP + r"собрани\w*"
    r"|совет\w*" + SP + r"депутатов"
    r"|управлени\w*|инспекци\w*|отделени\w*|отдел(?:а|у|ом|е|ы|ов)?|департамент\w*|комитет\w*"
    r"|министерств\w*|администраци\w*|правительств\w*|прокуратур\w*|префектур\w*"
    r"|управ[аеуы]|управой|мэри[яиюей]\w*|дум[аеуыой]\w*)"
)
_DESCRIPTORS = r"(?:" + SP + r"(?:по" + SP + r")?[а-яё-]+,?(?:" + SP + r"[а-яё-]+,?){0,5})"
_COMPANY_GUARD = r"(?!" + SP + r"?(?:ООО|АО|ПАО|ЗАО|ОАО|«))"

_GOV_PATTERNS = (
    # Министерство / федеральная служба полным названием, с необязательной страной.
    r"(?:" + _MINISTRY_FULL + r"|" + _FEDERAL_FULL + r")(?:" + SP + RF + r")?(?:" + TAIL + r")?",
    # Слабое ядро + ведомство («Управление Росреестра по …»).
    WEAK_CORE + SP + BODY + r"(?:" + SP + RF + r")?(?:" + SP + NUM + r")?(?:" + TAIL + r")?",
    # Слабое ядро + описатели + обязательная территория.
    WEAK_CORE + _DESCRIPTORS + r"?" + TAIL + PASSPORT_TAIL + r"?",
    # Прокуратура с топонимом-прилагательным.
    CAPW + SP + r"(?i:межрайонн\w*" + SP + r")?(?i:прокуратур\w*)(?:" + TAIL + r")?",
    # Полиция по номеру.
    r"(?:(?i:отдел\w*)" + SP + r"(?i:полиции)|ОП)" + SP + NUM + r"(?:" + TAIL + r")?",
    # Территориальные аббревиатуры: обязателен номер или территория.
    r"(?:(?i:межрайонн\w*)" + SP + r")?" + _TERR_ABBR + _ABBR_TAIL + r"(?:" + SP + RF + r")?"
    r"(?:(?:" + SP + NUM + r")(?:" + TAIL + r")?|" + TAIL + r")" + PASSPORT_TAIL + r"?",
    # Федеральные аббревиатуры и «Рос…»/«Мин…» самостоятельно.
    r"(?:" + _FED_ABBR + r"(?!" + SP + CAPW + SP + r"(?i:округ))|" + _ROS + r")(?:" + SP + RF + r")?",
    r"(?:СК|ЦБ)" + SP + RF,
    r"(?i:казначейств\w*)" + SP + r"России",
    r"(?i:правительств\w*)" + SP + r"(?:" + RF + r"|" + PLACES + r")",
)

_ORD = (
    r"(?i:двадцать" + SP + r"перв|одиннадцат|двенадцат|тринадцат|четырнадцат|пятнадцат|"
    r"шестнадцат|семнадцат|восемнадцат|девятнадцат|двадцат|перв|втор|трет|четв[её]рт|пят|шест|"
    r"седьм|восьм|девят|десят)\w*"
)
_SUD = r"(?i:суд(?:а|у|ом|е|ы|ов)?)"
_TOPO_ADJ = r"[А-ЯЁ][А-ЯЁа-яё-]*(?i:ск|цк)(?i:ий|ый|ой|ого|ому|им|ом|ая|ую|ей)"
_COURT_CORE = (
    r"(?i:арбитражн\w*|верховн\w*|районн\w*|городск\w*|областн\w*|краев\w*|"
    r"гарнизонн\w*" + SP + r"военн\w*|окружн\w*" + SP + r"военн\w*|окружн\w*|республиканск\w*)"
    + SP + _SUD
)
_COURT_PATTERNS = (
    r"(?i:конституционн\w*|верховн\w*|высш\w*" + SP + r"арбитражн\w*)" + SP + _SUD + SP + RF,
    r"(?:КС|ВС|ВАС)" + SP + r"(?:РФ|России)",
    r"(?:" + _COURT_CORE + r"|" + _SUD + r")" + TAIL,
    _TOPO_ADJ + SP + r"(?i:районн\w*|городск\w*|областн\w*|краев\w*|республиканск\w*|"
    r"гарнизонн\w*" + SP + r"военн\w*|окружн\w*" + SP + r"военн\w*|межрайонн\w*)" + SP + _SUD
    + r"(?:" + TAIL + r")?",
    _ORD + SP + r"(?i:арбитражн\w*" + SP + r"апелляционн\w*" + SP + r"суд\w*"
    r"|(?:кассационн|апелляционн)\w*" + SP + r"суд\w*" + SP + r"общей" + SP + r"юрисдикции)",
    r"(?i:(?:кассационн|апелляционн)\w*" + SP + r"военн\w*" + SP + r"суд\w*)",
    _SUD + SP + r"(?i:по" + SP + r"интеллектуальным" + SP + r"правам)",
    r"(?:СИП|АСГМ|Мосгорсуд\w*|Мособлсуд\w*|\d{1,2}[  ]?(?:ААС|КСОЮ|АСОЮ))",
    r"АС" + TAIL,
    r"ФАС" + SP + CAPW + SP + r"(?i:округ\w*)",
    r"(?:(?i:миров\w*" + SP + r"суд(?:ья|ьи|ье|ью|ьёй|ьей|ей))" + SP + r")?"
    r"(?i:судебн\w*" + SP + r"участ(?:ок|ка|ку|ком|ке))" + SP + NUM + r"(?:" + TAIL + r")?",
)
_COURT_PREFIX = re.compile(
    r"(?:(?i:судебн\w*)" + SP + r"(?i:коллеги\w*)" + SP + r"(?i:по)" + SP + r"[а-яё]+" + SP
    + r"(?i:делам|спорам)|(?i:пленум\w*|президиум\w*))" + SP + r"$"
)


def _compile(patterns):
    return tuple(re.compile(_L + r"(?:" + p + r")" + _R) for p in patterns)


_GOV_RX = _compile(_GOV_PATTERNS)
_COURT_RX = _compile(_COURT_PATTERNS)

_NPA_MARKER = re.compile(
    r"(?i:приказ|постановлени|распоряжени|указ|закон|регламент|инструкци|положени|порядок|"
    r"определени|обзор\w*(?:\s+судебной\s+практики)?|информационн\w*\s+письм)\w*\s*$"
)
_NPA_AFTER = re.compile(r"\s*(?:от\s+\d|№|N\s*\d)")
_TERRITORIAL_MARK = re.compile(
    r"(?i)\bпо\s|№|\bN\s*\d|межрайонн|отдел|администрац|совет\s+депутатов|мэри|префектур|"
    r"^(?:у|гу|осп|ифнс|омвд|мрэо|гибдд|ovd|овд|ofмс)"
)
_HIGH_COURT = re.compile(
    r"(?i)^(?:(?:пленум|президиум)\w*\s+)?(?:конституционн|верховн\w*\s+суд\w*\s+(?:российск|рф)|"
    r"высш|кс\b|вс\s+(?:рф|россии)|вас\b)|^(?:пленум|президиум)"
)


def is_npa_issuer_context(text: str, start: int, end: int, label: str) -> bool:
    """Орган-издатель в реквизитах нормативного или публичного акта.

    Такие реквизиты публичны и сохраняются; индивидуальные акты
    территориальных органов и судебные акты по делам маскируются.
    """
    surface = text[start:end]
    before = text[max(0, start - 40):start]
    if not _NPA_MARKER.search(before):
        return False
    after = text[end:end + 80]
    if label == COURT_LABEL:
        if re.search(r"(?i)по\s+делу", after):
            return False
        return bool(_HIGH_COURT.search(surface.strip()))
    stripped = surface.strip()
    # «по» внутри полного федерального названия («Федеральная служба по надзору …»,
    # «Министерство по чрезвычайным ситуациям») — не территориальное звено.
    full = _FULL_NAME_START.match(stripped)
    if full:
        stripped = stripped[full.end():]
    if _TERRITORIAL_MARK.search(stripped):
        return False
    return bool(_NPA_AFTER.match(after))


def _candidates(text: str, labels: frozenset):
    found = []
    groups = []
    if GOV_AUTHORITY_LABEL in labels:
        groups.append((GOV_AUTHORITY_LABEL, _GOV_RX))
    if COURT_LABEL in labels:
        groups.append((COURT_LABEL, _COURT_RX))
    for label, patterns in groups:
        for rx in patterns:
            for m in rx.finditer(text):
                s, e = m.start(), m.end()
                while e > s and text[e - 1] in " \t\n  ,;:":
                    e -= 1
                if e > s:
                    found.append((s, e, label))
    return found


_WEAK_CORE_START = re.compile(WEAK_CORE)
_FULL_NAME_START = re.compile(r"(?:" + _MINISTRY_FULL + r"|" + _FEDERAL_FULL + r")")
# Подразделения коммерческих организаций: описатель после слабого ядра.
_COMMERCIAL_DESCRIPTOR = re.compile(
    r"(?i)(?<![а-яё])(?:продаж|закуп|маркетинг|клиент|банк|качеств|персонал|кадр|логистик|сбыт|"
    r"снабжени|сервис|обслуживани|реклам|бухгалтер)"
)
# Прилагательное отдела организации перед слабым ядром («Юридический департамент»).
_COMMERCIAL_ADJECTIVE_BEFORE = re.compile(
    r"(?i)(?<![а-яё])(?:юридическ|коммерческ|финансов|кадров|техническ|сервисн|производственн|торгов|"
    r"маркетингов|клиентск|розничн|корпоративн|операционн|информационн|аналитическ|хозяйственн|"
    r"транспортн|договорн|претензионн|бухгалтерск|внутренн|складск|сметн|проектн)\w*\s+$"
)
_OPF_AFTER = re.compile(r"\s*(?:ООО|АО|ПАО|ЗАО|ОАО|НАО|ИП)(?![А-ЯЁа-яё])|\s*[«\"]")
_TP_OWNER_AFTER = re.compile(r"\s*(?:О?У?ФМС|ОВМ|УВМ|МВД)")


def _is_commercial_unit(text: str, start: int, end: int, label: str) -> bool:
    """Подразделение коммерческой организации или техобъект, а не орган власти."""
    if label != GOV_AUTHORITY_LABEL:
        return False
    surface = text[start:end]
    after = text[end:end + 40]
    if _OPF_AFTER.match(after):
        return True
    if re.match(r"ТП(?![А-ЯЁа-яё])", surface) and not _TP_OWNER_AFTER.match(after):
        return True
    if _WEAK_CORE_START.match(surface) and not _FULL_NAME_START.search(surface):
        core = _WEAK_CORE_START.match(surface)
        descriptor = re.split(r"\s(?:[Пп]о\s+(?:г\.|гор\.|город|[А-ЯЁ]))", surface[core.end():], maxsplit=1)[0]
        if _COMMERCIAL_DESCRIPTOR.search(descriptor):
            return True
        if _COMMERCIAL_ADJECTIVE_BEFORE.search(text[max(0, start - 40):start]):
            return True
    return False


def iter_public_authority_spans(text: str, labels: Iterable[str]) -> list[tuple[int, int, str]]:
    """Спаны органов власти и судов для включённых меток."""
    labels = frozenset(labels) & PUBLIC_AUTHORITY_LABELS
    if not text or not labels:
        return []
    # «ФАС Московского округа» — суд, а не антимонопольная служба: при
    # равной длине суд побеждает.
    candidates = sorted(
        _candidates(text, labels),
        key=lambda c: (-(c[1] - c[0]), c[2] != COURT_LABEL, c[0]),
    )
    selected: list[tuple[int, int, str]] = []
    for s, e, label in candidates:
        if any(s < oe and os < e for os, oe, _ in selected):
            continue
        selected.append((s, e, label))
    result = []
    for s, e, label in sorted(selected):
        if label == COURT_LABEL:
            prefix = _COURT_PREFIX.search(text[max(0, s - 80):s])
            if prefix:
                s -= len(prefix.group(0))
        if is_npa_issuer_context(text, s, e, label) or _is_commercial_unit(text, s, e, label):
            continue
        result.append((s, e, label))
    return result


# ---------------------------------------------------------------------------
# Канонический ключ
# ---------------------------------------------------------------------------

_ABBR_EXPANSIONS = {
    "ГУ": "главное управление", "МВД": "министерство внутренних дел",
    "УМВД": "управление министерства внутренних дел", "ОМВД": "отдел министерства внутренних дел",
    "ФНС": "федеральная налоговая служба", "УФНС": "управление федеральной налоговой службы",
    "ИФНС": "инспекция федеральной налоговой службы",
    "МИФНС": "межрайонная инспекция федеральной налоговой службы",
    "ФССП": "федеральная служба судебных приставов",
    "УФССП": "управление федеральной службы судебных приставов",
    "ФАС": "федеральная антимонопольная служба", "УФАС": "управление федеральной антимонопольной службы",
    "ФСБ": "федеральная служба безопасности", "ФСИН": "федеральная служба исполнения наказаний",
    "УФСИН": "управление федеральной службы исполнения наказаний",
    "ФТС": "федеральная таможенная служба", "МЧС": "министерство по чрезвычайным ситуациям",
    "МИД": "министерство иностранных дел", "УФК": "управление федерального казначейства",
    "ПФР": "пенсионный фонд", "СФР": "социальный фонд", "ФСС": "фонд социального страхования",
    "ФОМС": "фонд обязательного медицинского страхования", "СК": "следственный комитет",
    "ЦБ": "банк", "ВС": "верховный суд", "КС": "конституционный суд",
    "ВАС": "высший арбитражный суд", "АС": "арбитражный суд",
    "ААС": "арбитражный апелляционный суд",
}
_WORD_EXPANSIONS = {
    "минфин": "министерство финансов", "минюст": "министерство юстиции",
    "минздрав": "министерство здравоохранения", "минтруд": "министерство труда",
    "росреестр": "федеральная служба государственной регистрации кадастра и картографии",
    "росимущество": "федеральное агентство по управлению государственным имуществом",
    "мосгорсуд": "московский городской суд", "мособлсуд": "московский областной суд",
}
_PHRASE_SYNONYMS = {
    "центральный банк": "банк",
    "казначейство": "федеральный казначейство",
}
_DROP = {"россия", "рф"}


@lru_cache(maxsize=1)
def _analyzer():
    try:
        from morph_singleton import get_morph_analyzer

        return get_morph_analyzer()
    except Exception:
        return None


@lru_cache(maxsize=8192)
def _lemma(word: str) -> str:
    analyzer = _analyzer()
    lower = word.casefold().replace("ё", "е")
    if analyzer is None:
        return lower
    parses = analyzer.parse(lower)
    if not parses:
        return lower
    return max(parses, key=lambda p: p.score).normal_form.replace("ё", "е")


def _is_known(word: str) -> bool:
    analyzer = _analyzer()
    if analyzer is None:
        return False
    try:
        return analyzer.word_is_known(word.casefold())
    except Exception:
        return False


@lru_cache(maxsize=256)
def _expand(phrase: str) -> tuple[str, ...]:
    return tuple(_lemma(w) for w in phrase.split())


def authority_canonical_key(surface: str) -> str:
    """Ключ, общий для падежных, регистровых и сокращённых форм одного органа."""
    text = (surface or "").replace("«", " ").replace("»", " ").replace('"', " ")
    text = re.sub(r"(?:№|\bNo\b|\bN\b)\s*(\d+)", r" n\1 ", text)
    tokens: list[str] = []
    for raw in re.findall(r"n\d+|\d+|[А-Яа-яЁёA-Za-z]+(?:-[А-Яа-яЁё]+)*", text):
        if re.fullmatch(r"n\d+", raw):
            tokens.append(raw)
            continue
        if raw.isdigit():
            tokens.append(raw)
            continue
        upper = raw.upper()
        if raw.isupper() and upper in _ABBR_EXPANSIONS:
            tokens.extend(_expand(_ABBR_EXPANSIONS[upper]))
            continue
        if raw.isupper() and len(raw) <= 5 and not _is_known(raw):
            tokens.append(raw.casefold())
            continue
        lemma = _lemma(raw)
        if lemma in _WORD_EXPANSIONS:
            tokens.extend(_expand(_WORD_EXPANSIONS[lemma]))
        elif lemma in {"г", "гор", "город"}:
            tokens.append("г")
        else:
            tokens.append(lemma)
    words = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _DROP:
            index += 1
            continue
        if token == "российский" and index + 1 < len(tokens) and tokens[index + 1] == "федерация":
            index += 2
            continue
        words.append(token)
        index += 1
    key = " ".join(words)
    for phrase, replacement in _PHRASE_SYNONYMS.items():
        if key == phrase:
            key = replacement
    return key


# ---------------------------------------------------------------------------
# Приоритеты при пересечении с другими сущностями
# ---------------------------------------------------------------------------

_REMOVABLE_INSIDE = {"ORG", "FOREIGN_ORG", "PER", "ADDRESS", "DOCUMENT_NUMBER", "DATE", "GEO"}


_OPF_WORDS = (
    "ооо|пао|ао|зао|оао|нао|ано|нко|тсж|муп|гуп|фгуп|фгбу|гбу|гаук|гку|фгку|фку|фбу|фбуз|"
    "фгбоу|фгаоу|гбоу|гбуз|мку|мау|гау|огбу|мбу|кгбу|фгбуз|ип|"
    "общество\\s+с\\s+ограниченной\\s+ответственностью|"
    "(?:публичное\\s+|непубличное\\s+|закрытое\\s+|открытое\\s+)?акционерное\\s+общество|"
    "(?:[а-яё]+\\s+){0,3}учреждени[еяюиём]+"
)
_OPF_START_RE = re.compile(rf"^\s*[«\"„“]?\s*(?:{_OPF_WORDS})(?![а-яё])", re.IGNORECASE)
_OPF_BEFORE_RE = re.compile(rf"(?<![а-яё])(?:{_OPF_WORDS})\s*[«\"„“]?\s*$", re.IGNORECASE)


def span_has_opf(text: str, span) -> bool:
    """Истина, если спан организации начинается с ОПФ или ей непосредственно предшествует ОПФ."""
    if _OPF_START_RE.search(span.text):
        return True
    return bool(_OPF_BEFORE_RE.search(text[max(0, span.start - 80):span.start]))


def apply_public_authority_precedence(
    text: str,
    spans: list,
    is_opf_org: Optional[Callable[[object], bool]] = None,
) -> list:
    """Разрешает пересечения спанов органов и судов с остальными спанами.

    ORG с организационно-правовой формой сильнее органа; спаны органа
    сильнее прочих пересекающихся. Частично пересекающийся спан другой
    метки сохраняет часть вне органа, если в ней остаются буквы.
    """
    authorities = [s for s in spans if s.label in PUBLIC_AUTHORITY_LABELS]
    if not authorities:
        return list(spans)
    others = [s for s in spans if s.label not in PUBLIC_AUTHORITY_LABELS]
    opf_orgs = [
        s for s in others
        if s.label in {"ORG", "FOREIGN_ORG"} and (span_has_opf(text, s) if is_opf_org is None else is_opf_org(s))
    ]
    kept_authorities = [
        a for a in authorities
        if not any(o.start < a.end and a.start < o.end for o in opf_orgs)
    ]
    result = []
    for span in others:
        overlapping = [a for a in kept_authorities if a.start < span.end and span.start < a.end]
        if not overlapping or span in opf_orgs:
            result.append(span)
            continue
        if any(a.start <= span.start and span.end <= a.end for a in overlapping):
            continue
        pieces = [(span.start, span.end)]
        for a in overlapping:
            next_pieces = []
            for ps, pe in pieces:
                if ps < a.start:
                    next_pieces.append((ps, min(pe, a.start)))
                if pe > a.end:
                    next_pieces.append((max(ps, a.end), pe))
            pieces = next_pieces
        for ps, pe in pieces:
            while ps < pe and not text[ps].isalnum() and text[ps] not in "«\"":
                ps += 1
            while pe > ps and not text[pe - 1].isalnum() and text[pe - 1] not in "»\".":
                pe -= 1
            if len(re.findall(r"[А-Яа-яЁёA-Za-z]", text[ps:pe])) >= 3:
                result.append(type(span)(text=text[ps:pe], start=ps, end=pe, label=span.label))
    result.extend(kept_authorities)
    return sorted(result, key=lambda s: (s.start, s.end))
