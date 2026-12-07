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


def make_scan_pdf(src: Path, dst: Path, dpi: int = 150) -> Path:
    with fitz.open(src) as text_doc:
        out = fitz.open()
        for page in text_doc:
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
            new = out.new_page(width=page.rect.width, height=page.rect.height)
            new.insert_image(new.rect, stream=pix.tobytes("png"))
        out.save(dst)
        out.close()
    return Path(dst)


def jpeg_with_exif(width: int = 60, height: int = 40) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010E] = "SyntheticDescription"  # ImageDescription
    buf = io.BytesIO()
    image.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()
