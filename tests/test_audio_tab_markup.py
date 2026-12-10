# -*- coding: utf-8 -*-
"""Разметка вкладки «Аудио»: идентификаторы, роли, подключение скриптов, тема."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def _read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


class _Dom(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []
        self.resources = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        self.elements.append((tag, data))
        if tag == "script" and "src" in data:
            self.resources.append(("script", data["src"]))
        if tag == "link" and data.get("rel") == "stylesheet":
            self.resources.append(("css", data.get("href")))


def _dom() -> _Dom:
    parser = _Dom()
    parser.feed(_read("index.html"))
    return parser


def _by_id(dom: _Dom, element_id: str):
    for tag, attrs in dom.elements:
        if attrs.get("id") == element_id:
            return tag, attrs
    raise AssertionError(f"Элемент #{element_id} не найден в index.html")


def test_tab_button_container_and_dropzone_exist():
    dom = _dom()
    tag, attrs = _by_id(dom, "btn-tab-audio")
    assert tag == "button" and attrs.get("role") == "tab"
    assert attrs.get("aria-selected") == "false"
    html = _read("index.html")
    assert re.search(r'id="btn-tab-audio"[^>]*>Аудио</button>', html)
    assert "Аудио и видео</button>" not in html
    tag, attrs = _by_id(dom, "tab-audio")
    assert tag == "main"
    _by_id(dom, "dropzone-audio")


def test_required_blocks_have_ids():
    dom = _dom()
    for element_id in (
        "audio-mode", "audio-mode-note", "audio-formats", "audio-fmt-docx", "audio-fmt-md", "audio-fmt-txt",
        "audio-decoder", "audio-report", "audio-report-md", "audio-report-txt", "audio-queue", "audio-folders",
        "audio-unavailable", "audio-accuracy-note", "btn-audio-open-protocol", "btn-audio-open-results",
        "audio-roster", "audio-rename-error", "audio-folder-dropzone", "btn-audio-select-folder",
        "audio-folder-status", "cb-audio-continue-folder",
    ):
        _by_id(dom, element_id)


def test_result_choice_is_native_radio_group_with_two_cards():
    dom = _dom()
    _, group = _by_id(dom, "audio-mode")
    assert group.get("role") == "radiogroup" and group.get("aria-label")
    radios = [a for t, a in dom.elements if t == "input" and a.get("type") == "radio" and a.get("data-audio-mode")]
    assert sorted(a["data-audio-mode"] for a in radios) == ["audio", "text"]


def test_formats_use_the_same_toggle_rows_as_documents():
    html = _read("index.html")
    block = html[html.index('<main id="tab-audio"'):html.index("<footer")]
    for element_id in ("audio-fmt-docx", "audio-fmt-md", "audio-fmt-txt", "audio-decoder", "audio-report-md",
                       "audio-report-txt", "cb-audio-continue-folder"):
        match = re.search(r'<input[^>]*id="%s"[^>]*>' % element_id, block)
        assert match and "toggle-checkbox" in match.group(0), element_id
    assert 'type="checkbox"' in block and "save-format-item" in block
    assert 'class="audio-check' not in block


def test_dropzone_comes_first_and_folder_block_second():
    html = _read("index.html")
    block = html[html.index('<main id="tab-audio"'):html.index("<footer")]
    order = [block.index(token) for token in ('id="dropzone-audio"', 'id="audio-folder-dropzone"', 'id="audio-mode"',
                                              'id="audio-queue"', 'id="audio-roster"')]
    assert order == sorted(order)
    assert "Обезличенные записи" in block and "Продолжить существующий комплект" in block


def test_dropzone_opens_audio_media_dialog():
    html = _read("index.html")
    match = re.search(r'<div[^>]*id="dropzone-audio"[^>]*>', html)
    assert match and "openFileDialog('audio_media')" in match.group(0)


def test_audio_assets_are_included_after_script_js():
    resources = _dom().resources
    scripts = [value for kind, value in resources if kind == "script"]
    assert scripts.index("qrcode.min.js") < scripts.index("script.js") < scripts.index("audio.js")
    assert ("css", "audio.css") in resources
    assert resources.index(("css", "audio.css")) > resources.index(("script", "script.js"))
    assert (WEB / "audio.js").is_file() and (WEB / "audio.css").is_file()


def test_tab_audio_hidden_by_default_quick_mode_and_light_theme_rule():
    html = _read("index.html")
    assert re.search(r"#tab-audio\s*\{\s*display:\s*none;?\s*\}", html)
    quick = re.search(r"body\.quick-mode #app-header,.*?\{", html, re.S)
    assert quick and "body.quick-mode #tab-audio" in quick.group(0)
    assert "html:not(.dark) #tab-audio > div" in html


def test_switch_tab_handles_three_tabs():
    script = _read("script.js")
    start = script.index("function switchTab")
    body = script[start:script.index("// Theme Logic", start)]
    for token in ("'audio'", "'tab-' + name", "'btn-tab-' + name", "updateDashboardWidgets(tabName)"):
        assert token in body
    widgets = script[script.index("function updateDashboardWidgets"):]
    assert "'Аудио'" in widgets[:400]


def test_progressbar_markup_has_aria_valuenow():
    js = _read("audio.js")
    assert 'role="progressbar"' in js
    for attr in ("aria-valuenow", "aria-valuemin", "aria-valuemax"):
        assert attr in js


def test_orange_palette_in_css_light_and_dark():
    css = _read("audio.css")
    for token in ("#c2410c", "#9a3412", "#fff7ed", "#fed7aa", "#fb923c", "#fdba74", "rgba(251, 146, 60, 0.10)",
                  ".orange-switch", "html.dark"):
        assert token in css, token


def test_russian_texts_from_spec_present():
    js = _read("audio.js")
    for text in (
        "Из видео будет сохранена только звуковая дорожка (WAV).",
        "Имена участников должны быть разными и не длиннее 80 символов.",
        "Выберите хотя бы один формат.",
        "Файл не является протоколом DOCXdodyr или повреждён.",
        "Отменено.",
    ):
        assert text in js, text
    html = _read("index.html")
    assert "Распознанный текст может содержать ошибки; часть персональных данных может быть не найдена. Проверьте результат." in html


def test_audio_tab_does_not_use_global_overlay_or_paths():
    js = _read("audio.js")
    assert "setGlobalProgress" not in js
    assert "global-overlay" not in js
    assert not re.search(r"/Users/|[A-Za-z]:\\\\", js)


def test_light_theme_wrappers_have_no_card_frame_and_no_missing_tailwind_spacing():
    """Дропзона и строка карточек — не карточки: общая рамка светлой темы их не рисует;
    отступ строки дешифратора задан своим правилом (mt-2.5 нет в собранном CSS)."""
    css = _read("audio.css")
    html = _read("index.html")
    assert "#tab-audio > div#dropzone-audio" in css and "#tab-audio > div.audio-row" in css
    assert 'class="audio-row ' in html
    assert re.search(r"#audio-decoder-row\s*\{\s*margin-top:\s*0\.625rem", css)
    assert 'id="audio-decoder-row" class="mt-2.5"' not in html
