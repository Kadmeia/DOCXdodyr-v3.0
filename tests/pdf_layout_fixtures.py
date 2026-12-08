# -*- coding: utf-8 -*-
"""Synthetic PDFs for the PDF structure mode tests (no real data)."""

from __future__ import annotations

import io
from pathlib import Path

import fitz

PII_VALUES = [
    "Петрова Ивана Алексеевича",
    "Сидоров Николай Викторович",
    "Иванов Пётр Сергеевич",
    "4510 123456",
    "+7 (900) 111-22-33",
    "sidorov@example.invalid",
    "7701234567",
    "40702810900000012345",
]

_CSS = """
* {font-family: sans-serif; font-size: 10pt; line-height: %(lh)s;}
h1 {font-size: 15pt; text-align: center;}
table {border-collapse: collapse; width: 100%%;}
td, th {border: 1px solid black; padding: 3px;}
.sig {border: none;}
.sig td {border: none; width: 50%%; vertical-align: top;}
"""


def _page_html(n: int) -> str:
    rows = "".join(
        f"<tr><td>{i}</td><td>Иванов Пётр Сергеевич</td><td>4510 12345{i}</td>"
        f"<td>+7 (900) 123-45-6{i}</td><td>{i * 1000} руб.</td></tr>"
        for i in range(1, 7)
    )
    return f"""
<h1>ДОГОВОР ПОСТАВКИ № {n}/2026</h1>
<p>г. Москва, 01 декабря 2026 г.</p>
<p>Общество с ограниченной ответственностью «Ромашка» (ИНН 7701234567, ОГРН 1027700123456),
в лице генерального директора Петрова Ивана Алексеевича, действующего на основании Устава,
именуемое в дальнейшем «Поставщик», и гражданин Сидоров Николай Викторович,
паспорт 4510 123456, адрес: г. Москва, ул. Тверская, д. 1, кв. 2, телефон +7 (900) 111-22-33,
e-mail sidorov@example.invalid, именуемый «Покупатель», заключили настоящий договор.</p>
<h2>1. Перечень получателей</h2>
<table><tr><th>№</th><th>ФИО</th><th>Паспорт</th><th>Телефон</th><th>Сумма</th></tr>{rows}</table>
<p>2. Оплата производится на счёт 40702810900000012345 в ПАО «Банк», БИК 044525225.</p>
<h2>Подписи сторон</h2>
<table class="sig"><tr>
<td><b>Поставщик</b><br/>ООО «Ромашка»<br/>Генеральный директор<br/>________ / И.А. Петров /</td>
<td><b>Покупатель</b><br/>Сидоров Николай Викторович<br/>паспорт 4510 123456</td>
</tr></table>
"""


def make_contract_pdf(path: Path, pages: int = 1, line_height: float = 1.2) -> Path:
    doc = fitz.open()
    css = _CSS % {"lh": line_height}
    for n in range(1, pages + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_htmlbox(fitz.Rect(50, 40, 545, 760), _page_html(n), css=css)
        page.draw_circle((150, 790), 30, color=(0, 0, 0.7), width=1.5)
        page.draw_bezier((360, 780), (380, 750), (400, 810), (430, 775), color=(0, 0, 0.5), width=1.2)
    doc.save(path)
    doc.close()
    with fitz.open(path) as check:
        assert "Сидоров" in check[0].get_text(), "Cyrillic glyphs missing in fixture"
    return Path(path)


def make_scan_pdf(src: Path, dst: Path, dpi: int = 150, skew_deg: float = 0.0) -> Path:
    with fitz.open(src) as text_doc:
        out = fitz.open()
        for page in text_doc:
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
            new = out.new_page(width=page.rect.width, height=page.rect.height)
            if skew_deg:
                from PIL import Image

                image = Image.open(io.BytesIO(pix.tobytes("png"))).convert("L")
                image = image.rotate(skew_deg, fillcolor=255)
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                new.insert_image(new.rect, stream=buf.getvalue())
            else:
                new.insert_image(new.rect, stream=pix.tobytes("png"))
        out.save(dst)
        out.close()
    return Path(dst)


# Таблица структурного PDF: сетка 6 строк x 4 колонки.
STRUCTURED_GRID = (6, 4)
# (row, col, row_span, col_span, text) для каждой ячейки-якоря.
STRUCTURED_TABLE = [
    (0, 0, 2, 1, "Участник"),
    (0, 1, 1, 2, "Реквизиты"),
    (0, 3, 2, 1, "Сумма"),
    (1, 1, 1, 1, "Паспорт"),
    (1, 2, 1, 1, "Телефон"),
    (2, 0, 1, 1, "Иванов Пётр Сергеевич"),
    (2, 1, 1, 1, "4510 12345N"),
    (2, 2, 1, 1, "+7 (900) 111-22-31"),
    (2, 3, 1, 1, "1000 руб."),
    (3, 0, 1, 1, "Петров Петр Петрович"),
    (3, 1, 1, 1, "4510 12345N"),
    (3, 2, 1, 1, "+7 (900) 111-22-32"),
    (3, 3, 1, 1, "2000 руб."),
    (4, 0, 1, 1, "Иванов Пётр Сергеевич"),
    (4, 1, 1, 1, "4510 12345N"),
    (4, 2, 1, 1, "+7 (900) 111-22-33"),
    (4, 3, 1, 1, "3000 руб."),
    (5, 0, 1, 4, "Итого: 6000 руб."),
]

STRUCTURED_TEXT = {
    "title": "ДОГОВОР ОКАЗАНИЯ УСЛУГ № 7/2026",
    "paragraph": "Гражданин Сидоров Николай Викторович, паспорт 4510 123456, телефон +7 (900) 111-22-33, "
    "заключил настоящий договор с обществом «Ромашка».",
    "bullets": ["Первый пункт маркера", "Второй пункт маркера", "Третий пункт маркера"],
    "numbered": ["1. Первый нумерованный пункт", "2. Второй нумерованный пункт"],
    "subheading": "ПЕРЕЧЕНЬ УЧАСТНИКОВ",
    "after_table": "Расчёты производятся по реквизитам, указанным в приложении.",
    "signatures": ("Заказчик: Сидоров Н.В.", "Исполнитель: ООО «Ромашка»"),
}

_STRUCT_COLS = (40.0, 230.0, 330.0, 455.0, 555.0)
_STRUCT_TABLE_TOP = 300.0
_STRUCT_ROW_H = 28.0
_STRUCT_CSS = "* {font-family: sans-serif; font-size: 10.5pt;} p {margin: 0;}"


def _put(page, rect, html: str, css: str = _STRUCT_CSS) -> None:
    spare, scale = page.insert_htmlbox(rect, html, css=css, scale_low=1)
    assert spare >= 0 and scale == 1, f"text does not fit {tuple(rect)}"


def make_structured_pdf(path: Path) -> Path:
    """Страница A4: заголовок, абзацы, списки, таблица с объединениями и подписи."""
    text = STRUCTURED_TEXT
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    _put(page, fitz.Rect(40, 40, 555, 72), f"<p style='text-align:center;font-size:15pt'><b>{text['title']}</b></p>")
    _put(page, fitz.Rect(40, 82, 555, 132), f"<p>{text['paragraph']}</p>")
    y = 140.0
    for item in text["bullets"]:
        _put(page, fitz.Rect(50, y, 555, y + 20), f"<p>•&nbsp;&nbsp;{item}</p>")
        y += 20
    y += 4
    for item in text["numbered"]:
        _put(page, fitz.Rect(50, y, 555, y + 20), f"<p>{item}</p>")
        y += 20
    _put(page, fitz.Rect(40, 262, 555, 290), f"<p style='font-size:14pt'><b>{text['subheading']}</b></p>")

    for row, col, row_span, col_span, cell_text in STRUCTURED_TABLE:
        x0, x1 = _STRUCT_COLS[col], _STRUCT_COLS[col + col_span]
        y0 = _STRUCT_TABLE_TOP + row * _STRUCT_ROW_H
        y1 = y0 + row_span * _STRUCT_ROW_H
        rect = fitz.Rect(x0, y0, x1, y1)
        page.draw_rect(rect, color=(0, 0, 0), width=0.8)
        inner = fitz.Rect(x0 + 4, y0 + (y1 - y0 - 16) / 2, x1 - 4, y1 - 2)
        _put(page, inner, f"<p>{cell_text}</p>")

    table_bottom = _STRUCT_TABLE_TOP + STRUCTURED_GRID[0] * _STRUCT_ROW_H
    _put(page, fitz.Rect(40, table_bottom + 16, 555, table_bottom + 56), f"<p>{text['after_table']}</p>")
    sig_top = table_bottom + 110
    _put(page, fitz.Rect(40, sig_top, 290, sig_top + 40), f"<p>{text['signatures'][0]}<br/>________ / подпись /</p>")
    _put(page, fitz.Rect(310, sig_top, 555, sig_top + 40), f"<p>{text['signatures'][1]}<br/>________ / подпись /</p>")
    doc.save(path)
    doc.close()
    return Path(path)


def jpeg_with_exif(width: int = 60, height: int = 40) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010E] = "SyntheticDescription"  # ImageDescription
    buf = io.BytesIO()
    image.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()
