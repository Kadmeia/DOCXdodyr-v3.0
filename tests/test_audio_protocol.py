# -*- coding: utf-8 -*-
"""Протокол разговора (.docx/.md/.txt), `.audio.json`, нумерация групп,
публикация без перезаписи и переименование участников (разделы 6.4, 7.1, 7.2, 7.5)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from docx import Document
from docx.shared import Twips

import audio_protocol
from audio_protocol import (
    NOTE, SCHEMA, ProtocolError, apply_speaker_names, build_docx, build_markdown,
    build_txt, clock, next_free_group, next_free_name, publish_no_overwrite,
    read_audio_json, write_audio_json,
)
from document_restorer import (
    BINDING_SCHEMA_V2, META_KEY, DocumentRestorer, find_decoder_near_document,
    is_valid_decoder_structure,
)

TURNS = [
    {"speaker": 0, "from_ms": 120, "to_ms": 65000, "text": "Здравствуйте, меня зовут [ФИО_1]."},
    {"speaker": 1, "from_ms": 66000, "to_ms": 3700000, "text": "Телефон [Телефон_1], ООО «[Наименование_1]»."},
    {"speaker": None, "from_ms": 3700500, "to_ms": 3701000, "text": "Шум."},
]
META = {"source_label": "Запись разговора", "transcribed_on": "2026-12-08", "duration_ms": 3701000}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _paragraph_texts(path: Path) -> list[str]:
    return [p.text for p in Document(path).paragraphs]


# ---------------------------------------------------------------- clock

@pytest.mark.parametrize("ms,expected", [
    (0, "00:00"), (999, "00:00"), (1000, "00:01"), (65000, "01:05"),
    (3599000, "59:59"), (3600000, "1:00:00"), (3725000, "1:02:05"), (36000000, "10:00:00"),
])
def test_clock(ms, expected):
    assert clock(ms) == expected


# ------------------------------------------------------------- markdown / txt

def test_markdown_structure_and_note():
    md = build_markdown(TURNS, {}, META)
    lines = md.split("\n")
    assert lines[0] == "# Протокол разговора"
    assert "- Запись: Запись разговора" in lines
    assert "- Дата расшифровки: 08.12.2026" in lines
    assert "- Длительность: 1:01:41" in lines
    assert "- Участников: 3" in lines
    assert "| Участник | Говорил | Реплик |" in lines
    assert "| Говорящий 1 | 01:04 | 1 |" in lines
    assert "| Говорящий 2 | 1:00:34 | 1 |" in lines
    assert "| Не определён | 00:00 | 1 |" in lines
    assert "## Расшифровка" in lines
    assert "**[00:00] Говорящий 1:** Здравствуйте, меня зовут [ФИО_1]." in lines
    assert "**[01:06] Говорящий 2:** Телефон [Телефон_1], ООО «[Наименование_1]»." in lines
    assert f"_{NOTE}_" in lines
    assert NOTE == ("Расшифровка сделана автоматически и может содержать ошибки. "
                    "Имена, суммы, даты и номера проверьте по записи.")


def test_markdown_date_is_transcription_date_not_today():
    md = build_markdown(TURNS, {}, {**META, "transcribed_on": "2020-01-02"})
    assert "- Дата расшифровки: 02.01.2020" in md


def test_markdown_escapes_only_names():
    names = {0: "Иван_*[Т]|<x>\\", 1: "Пётр"}
    md = build_markdown(TURNS, names, META)
    escaped = "Иван\\_\\*\\[Т\\]\\|\\<x>\\\\"
    assert f"**[00:00] {escaped}:** Здравствуйте, меня зовут [ФИО_1]." in md
    assert f"| {escaped} |" in md
    assert "\\[ФИО_1\\]" not in md
    assert "[ФИО_1]" in md and "ООО «[Наименование_1]»" in md


def test_names_accept_string_keys_and_defaults():
    md = build_markdown(TURNS, {"0": "Анна"}, META)
    assert "**[00:00] Анна:**" in md
    assert "**[01:06] Говорящий 2:**" in md
    assert "**[1:01:40] Не определён:** Шум." in md


def test_txt_has_no_markup():
    txt = build_txt(TURNS, {0: "Анна_1"}, META)
    assert txt.startswith("Протокол разговора\n")
    for mark in ("**", "|", "# ", "\\_", "_" + NOTE):
        assert mark not in txt
    assert "Анна_1" in txt
    assert "[00:00] Анна_1: Здравствуйте, меня зовут [ФИО_1]." in txt
    assert "Дата расшифровки: 08.12.2026" in txt
    assert "Участников: 3" in txt
    assert NOTE in txt
    assert "Расшифровка" in txt


# ----------------------------------------------------------------------- docx

def test_docx_layout_header_table_note(tmp_path):
    out = tmp_path / "p.docx"
    build_docx(TURNS, {0: "Анна"}, META, out)
    doc = Document(out)
    section = doc.sections[0]
    assert section.page_width == Twips(11906) and section.page_height == Twips(16838)
    assert (section.top_margin, section.right_margin, section.bottom_margin, section.left_margin) == (
        Twips(1134), Twips(850), Twips(1134), Twips(1701))
    texts = [p.text for p in doc.paragraphs]
    assert texts[0] == "Протокол разговора"
    assert "Запись: Запись разговора" in texts
    assert "Дата расшифровки: 08.12.2026" in texts
    assert "Длительность: 1:01:41" in texts
    assert "Участников: 3" in texts
    assert "Расшифровка" in texts
    assert texts[-1] == NOTE
    table = doc.tables[0]
    assert [c.text for c in table.rows[0].cells] == ["Участник", "Говорил", "Реплик"]
    assert [c.text for c in table.rows[1].cells] == ["Анна", "01:04", "1"]
    assert len(table.rows) == 4


def test_docx_turn_is_one_text_run_with_bold_prefix(tmp_path):
    out = tmp_path / "p.docx"
    build_docx(TURNS, {}, META, out)
    doc = Document(out)
    target = next(p for p in doc.paragraphs if p.text.startswith("[00:00]"))
    assert len(target.runs) == 2
    assert target.runs[0].bold is True
    assert target.runs[0].text == "[00:00] Говорящий 1: "
    assert target.runs[1].text == "Здравствуйте, меня зовут [ФИО_1]."
    assert not target.runs[1].bold


def test_docx_metadata_clean_and_no_leftovers(tmp_path):
    out = tmp_path / "p.docx"
    build_docx(TURNS, {}, META, out)
    props = Document(out).core_properties
    assert props.author in ("", None)
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["p.docx"]


def test_docx_strips_illegal_xml_characters(tmp_path):
    out = tmp_path / "p.docx"
    turns = [{"speaker": 0, "from_ms": 0, "to_ms": 1000, "text": "до\x00после\x0b"}]
    build_docx(turns, {}, {**META, "duration_ms": 1000}, out)
    assert any(p.text.endswith("допосле") for p in Document(out).paragraphs)


# --------------------------------------------------------- group numbering

def test_next_free_name_basic(tmp_path):
    first = next_free_name(tmp_path, "Запись", " – протокол", ".docx")
    assert first == tmp_path / "Запись – протокол.docx"


@pytest.mark.parametrize("busy", [
    "Запись – протокол.docx", "Запись – протокол.md", "Запись – протокол.txt",
    "Запись – протокол.audio.json", "Запись – протокол_Дешифратор.json",
    "Запись – протокол_дешифратор.json",
])
def test_next_free_name_any_group_file_busy(tmp_path, busy):
    (tmp_path / busy).write_text("x")
    assert next_free_name(tmp_path, "Запись", " – протокол", ".md") == tmp_path / "Запись – протокол 2.md"


def test_next_free_name_skips_to_free_number(tmp_path):
    (tmp_path / "Запись – протокол.md").write_text("x")
    (tmp_path / "Запись – протокол 2_Дешифратор.json").write_text("{}")
    assert next_free_group(tmp_path, "Запись", " – протокол") == "Запись – протокол 3"
    assert next_free_name(tmp_path, "Запись", " – протокол", ".docx").name == "Запись – протокол 3.docx"


def test_next_free_group_for_audio(tmp_path):
    (tmp_path / "Запись – запикано.wav").write_text("x")
    assert next_free_group(tmp_path, "Запись", " – запикано", exts=(".wav", ".md", ".txt")) == "Запись – запикано 2"
    # отчёт занимает номер группы так же, как wav
    (tmp_path / "Запись – запикано 2.md").write_text("x")
    assert next_free_group(tmp_path, "Запись", " – запикано", exts=(".wav", ".md", ".txt")) == "Запись – запикано 3"


# --------------------------------------------------- publish_no_overwrite

def test_publish_no_overwrite_moves_file(tmp_path):
    tmp = tmp_path / ".tmp1"
    tmp.write_bytes(b"new")
    final = tmp_path / "a.docx"
    assert publish_no_overwrite(tmp, final) == final
    assert final.read_bytes() == b"new"
    assert not tmp.exists()


def test_publish_no_overwrite_keeps_existing(tmp_path):
    tmp = tmp_path / ".tmp1"
    tmp.write_bytes(b"new")
    final = tmp_path / "a.docx"
    final.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        publish_no_overwrite(tmp, final)
    assert final.read_bytes() == b"old"
    assert tmp.read_bytes() == b"new"


def test_publish_no_overwrite_fallback_when_link_unsupported(tmp_path, monkeypatch):
    def broken_link(*_a, **_k):
        raise OSError(1, "not supported")
    monkeypatch.setattr(audio_protocol.os, "link", broken_link)
    tmp = tmp_path / ".tmp1"
    tmp.write_bytes(b"new")
    final = tmp_path / "a.md"
    assert publish_no_overwrite(tmp, final) == final
    assert final.read_bytes() == b"new" and not tmp.exists()
    tmp2 = tmp_path / ".tmp2"
    tmp2.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        publish_no_overwrite(tmp2, final)
    assert final.read_bytes() == b"new"


# ------------------------------------------------------------ .audio.json

def _data(group="Запись – протокол", decoder=True, exts=(".docx", ".md")):
    return {
        "schema": SCHEMA, "app_version": "3.2.0", "source_label": "Запись", "transcribed_on": "2026-12-08",
        "duration_ms": 3701000, "language": "ru", "mode": "text", "group": group,
        "speakers": [
            {"index": 0, "name": "Говорящий 1", "spoke_ms": 64880, "turns": 1},
            {"index": 1, "name": "Говорящий 2", "spoke_ms": 3634000, "turns": 1},
            {"index": None, "name": "Не определён", "spoke_ms": 500, "turns": 1},
        ],
        "turns": [dict(t) for t in TURNS],
        "documents": [group + e for e in exts],
        "decoder": group + "_Дешифратор.json" if decoder else None,
        "isolation": "sandbox-exec", "entities_replaced": 3,
    }


def test_write_and_read_audio_json_roundtrip(tmp_path):
    path = tmp_path / "Запись – протокол.audio.json"
    data = _data()
    write_audio_json(path, data)
    assert read_audio_json(path) == data
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600


def _bad(mutator):
    data = _data()
    mutator(data)
    return data


BAD_CASES = {
    "schema": lambda d: d.update(schema="other/v1"),
    "no_schema": lambda d: d.pop("schema"),
    "doc_traversal": lambda d: d.update(documents=["../x.docx"]),
    "doc_subdir": lambda d: d.update(documents=["sub/Запись – протокол.docx"]),
    "doc_backslash": lambda d: d.update(documents=["..\\Запись – протокол.docx"]),
    "doc_foreign_ext": lambda d: d.update(documents=["Запись – протокол.exe"]),
    "doc_json_ext": lambda d: d.update(documents=["Запись – протокол.json"]),
    "doc_other_name": lambda d: d.update(documents=["Чужой.docx"]),
    "doc_not_str": lambda d: d.update(documents=[1]),
    "documents_not_list": lambda d: d.update(documents="x.docx"),
    "decoder_traversal": lambda d: d.update(decoder="../Запись – протокол_Дешифратор.json"),
    "decoder_wrong": lambda d: d.update(decoder="Запись – протокол.docx"),
    "group_traversal": lambda d: d.update(group="../evil", documents=["../evil.docx"], decoder=None),
    "group_empty": lambda d: d.update(group="", documents=[], decoder=None),
    "dup_index": lambda d: d["speakers"].append({"index": 0, "name": "Х", "spoke_ms": 0, "turns": 0}),
    "turn_unknown_speaker": lambda d: d["turns"].append({"speaker": 9, "from_ms": 0, "to_ms": 1, "text": "x"}),
    "turn_not_dict": lambda d: d.update(turns=["x"]),
    "speakers_not_list": lambda d: d.update(speakers={}),
    "name_not_str": lambda d: d["speakers"][0].update(name=5),
    "duration_str": lambda d: d.update(duration_ms="1"),
}


@pytest.mark.parametrize("case", sorted(BAD_CASES))
def test_read_audio_json_rejects(tmp_path, case):
    path = tmp_path / "x.audio.json"
    path.write_text(json.dumps(_bad(BAD_CASES[case]), ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ProtocolError) as err:
        read_audio_json(path)
    assert err.value.code == "E_PROTOCOL_FILE"
    assert err.value.user_message == "Файл не является протоколом DOCXdodyr или повреждён."


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b"\xff\xfe"])
def test_read_audio_json_rejects_garbage(tmp_path, raw):
    path = tmp_path / "x.audio.json"
    path.write_bytes(raw)
    with pytest.raises(ProtocolError) as err:
        read_audio_json(path)
    assert err.value.code == "E_PROTOCOL_FILE"


def test_read_audio_json_missing_and_too_big(tmp_path, monkeypatch):
    with pytest.raises(ProtocolError) as err:
        read_audio_json(tmp_path / "none.audio.json")
    assert err.value.code == "E_PROTOCOL_FILE"
    path = tmp_path / "x.audio.json"
    write_audio_json(path, _data())
    monkeypatch.setattr(audio_protocol, "MAX_AUDIO_JSON_BYTES", 10)
    with pytest.raises(ProtocolError):
        read_audio_json(path)


def test_audio_json_is_not_a_decoder(tmp_path):
    assert is_valid_decoder_structure(_data()) is False


# -------------------------------------------------------- apply_speaker_names

FORMS_A = {"[ФИО_1]": {"nom": "Иванов Иван"}}
FORMS_B = {"[ФИО_1]": {"dat": "Иванову Ивану"}}


def _make_group(tmp_path, *, decoder=True, exts=(".docx", ".md", ".txt"), group="Запись – протокол"):
    """Готовая группа: документы, .audio.json и привязанный дешифратор."""
    from decoder_binding import publish_binding
    directory = tmp_path / "Папка с пробелами"
    directory.mkdir()
    data = _data(group=group, decoder=decoder, exts=exts)
    builders = {".docx": lambda p: build_docx(TURNS, {}, META, p),
                ".md": lambda p: p.write_text(build_markdown(TURNS, {}, META), encoding="utf-8"),
                ".txt": lambda p: p.write_text(build_txt(TURNS, {}, META), encoding="utf-8")}
    paths = []
    for name in data["documents"]:
        path = directory / name
        builders[path.suffix](path)
        paths.append(path)
    audio_path = directory / f"{group}.audio.json"
    write_audio_json(audio_path, data)
    decoder_path = None
    if decoder:
        decoder_path = directory / data["decoder"]
        mapping = {"[ФИО_1]": {"type": "PER", "original": "Иванов Иван", "normalized": "иванов иван"}}
        decoder_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
        forms = {str(paths[0].resolve()): FORMS_A, str(paths[1].resolve()): FORMS_B}
        publish_binding(decoder_path, paths, "run_test-1", document_forms=forms)
    return directory, audio_path, paths, decoder_path


def _binding(decoder_path):
    return json.loads(decoder_path.read_text(encoding="utf-8"))[META_KEY]


def test_apply_speaker_names_updates_everything(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    old_mapping = {k: v for k, v in json.loads(decoder_path.read_text(encoding="utf-8")).items() if k != META_KEY}
    result = apply_speaker_names(audio_path, {"0": "Анна Смирнова", "1": "Пётр"})
    assert [s["name"] for s in result["speakers"]] == ["Анна Смирнова", "Пётр", "Не определён"]
    assert read_audio_json(audio_path) == result
    assert result["transcribed_on"] == "2026-12-08"
    assert "Анна Смирнова" in "\n".join(_paragraph_texts(paths[0]))
    md = paths[1].read_text(encoding="utf-8")
    assert "**[00:00] Анна Смирнова:**" in md and "- Дата расшифровки: 08.12.2026" in md
    assert "[00:00] Анна Смирнова:" in paths[2].read_text(encoding="utf-8")
    meta = _binding(decoder_path)
    assert meta["schema"] == BINDING_SCHEMA_V2 and meta["run_id"] == "run_test-1" and meta["complete"] is True
    records = {d["filename"]: d for d in meta["documents"]}
    assert set(records) == {p.name for p in paths}
    for path in paths:
        assert records[path.name]["sha256"] == _sha(path)
    assert records[paths[0].name]["forms"] == FORMS_A
    assert records[paths[1].name]["forms"] == FORMS_B
    assert "forms" not in records[paths[2].name]
    remaining = {k: v for k, v in json.loads(decoder_path.read_text(encoding="utf-8")).items() if k != META_KEY}
    assert remaining == old_mapping
    assert not [p for p in directory.iterdir() if p.name.startswith(".")]


def test_apply_speaker_names_restore_still_works(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    apply_speaker_names(audio_path, {"0": "Анна"})
    assert find_decoder_near_document(paths[0]) == decoder_path
    mapping = json.loads(decoder_path.read_text(encoding="utf-8"))
    out = directory / "restored.docx"
    ok = DocumentRestorer(mapping).restore_docx(paths[0], out)
    assert ok[0]
    text = "\n".join(_paragraph_texts(out))
    assert "Иванов Иван" in text and "[ФИО_1]" not in text


def test_find_decoder_ignores_audio_json(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path, decoder=False)
    assert find_decoder_near_document(paths[0]) is None


def test_apply_speaker_names_without_decoder(tmp_path):
    directory, audio_path, paths, _ = _make_group(tmp_path, decoder=False, exts=(".docx", ".md"))
    result = apply_speaker_names(audio_path, {"1": "Пётр"})
    assert result["speakers"][1]["name"] == "Пётр"
    assert "Пётр" in paths[1].read_text(encoding="utf-8")
    assert not list(directory.glob("*Дешифратор*"))


def test_apply_speaker_names_decoder_declared_but_missing(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    decoder_path.unlink()
    apply_speaker_names(audio_path, {"0": "Анна"})
    assert not decoder_path.exists()


def test_apply_speaker_names_recreates_missing_document(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    paths[2].unlink()
    apply_speaker_names(audio_path, {"0": "Анна"})
    assert paths[2].exists() and "Анна" in paths[2].read_text(encoding="utf-8")
    records = {d["filename"] for d in _binding(decoder_path)["documents"]}
    assert paths[2].name in records


def test_apply_speaker_names_empty_resets_to_default(tmp_path):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    apply_speaker_names(audio_path, {"0": "Анна"})
    result = apply_speaker_names(audio_path, {"0": "   "})
    assert result["speakers"][0]["name"] == "Говорящий 1"
    # имена не указанных участников сохраняются
    result = apply_speaker_names(audio_path, {"1": "Пётр"})
    assert [s["name"] for s in result["speakers"][:2]] == ["Говорящий 1", "Пётр"]


@pytest.mark.parametrize("names", [
    {"0": "Анна", "1": "анна"},            # без учёта регистра
    {"0": "x" * 81},                        # длина
    {"0": "Анна\nИван"},                    # управляющий символ
    {"0": "Анна​"},                    # формат (Cf)
    {"0": "не определён"},                  # зарезервированное имя
    {"0": "Говорящий 2"},                   # совпало с именем другого участника
    {"2": "Х"},                             # несуществующий индекс
    {"null": "Х"},                          # ключ null
    {"abc": "Х"},
    {"0": 5},
])
def test_apply_speaker_names_invalid(tmp_path, names):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    before = {p: p.read_bytes() for p in [audio_path, decoder_path, *paths]}
    with pytest.raises(ProtocolError) as err:
        apply_speaker_names(audio_path, names)
    assert err.value.code == "E_NAMES"
    assert err.value.user_message == "Имена участников должны быть разными и не длиннее 80 символов."
    assert {p: p.read_bytes() for p in before} == before


def test_apply_speaker_names_swap_names_is_valid(tmp_path):
    directory, audio_path, paths, _ = _make_group(tmp_path)
    result = apply_speaker_names(audio_path, {"0": "Говорящий 2", "1": "Говорящий 1"})
    assert [s["name"] for s in result["speakers"][:2]] == ["Говорящий 2", "Говорящий 1"]


def test_apply_speaker_names_80_chars_ok(tmp_path):
    directory, audio_path, paths, _ = _make_group(tmp_path)
    result = apply_speaker_names(audio_path, {"0": "я" * 80})
    assert result["speakers"][0]["name"] == "я" * 80


def test_apply_speaker_names_invalid_protocol_file(tmp_path):
    directory, audio_path, paths, _ = _make_group(tmp_path)
    data = json.loads(audio_path.read_text(encoding="utf-8"))
    data["documents"] = ["../x.docx"]
    audio_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ProtocolError) as err:
        apply_speaker_names(audio_path, {"0": "Анна"})
    assert err.value.code == "E_PROTOCOL_FILE"
    assert not (directory.parent / "x.docx").exists()


def _snapshot(paths):
    return {p: p.read_bytes() for p in paths}


def test_rollback_when_rebinding_fails(tmp_path, monkeypatch):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    tracked = [audio_path, decoder_path, *paths]
    before = _snapshot(tracked)

    def failing(*_a, **_k):
        raise RuntimeError("boom")
    monkeypatch.setattr(audio_protocol, "publish_binding", failing)
    with pytest.raises(RuntimeError):
        apply_speaker_names(audio_path, {"0": "Анна"})
    assert _snapshot(tracked) == before
    assert not [p for p in directory.iterdir() if p.name.startswith(".")]


def test_rollback_when_binding_half_written(tmp_path, monkeypatch):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    tracked = [audio_path, decoder_path, *paths]
    before = _snapshot(tracked)
    real = audio_protocol.publish_binding

    def write_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("после записи")
    monkeypatch.setattr(audio_protocol, "publish_binding", write_then_fail)
    with pytest.raises(RuntimeError):
        apply_speaker_names(audio_path, {"0": "Анна"})
    assert _snapshot(tracked) == before


def test_rollback_when_replace_fails_midway(tmp_path, monkeypatch):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    tracked = [audio_path, decoder_path, *paths]
    before = _snapshot(tracked)
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("диск")
        return real_replace(src, dst)
    monkeypatch.setattr(audio_protocol.os, "replace", flaky)
    with pytest.raises(OSError):
        apply_speaker_names(audio_path, {"0": "Анна"})
    monkeypatch.setattr(audio_protocol.os, "replace", real_replace)
    assert _snapshot(tracked) == before
    assert not [p for p in directory.iterdir() if p.name.startswith(".")]


def test_failed_build_leaves_files_untouched(tmp_path, monkeypatch):
    directory, audio_path, paths, decoder_path = _make_group(tmp_path)
    tracked = [audio_path, decoder_path, *paths]
    before = _snapshot(tracked)
    monkeypatch.setattr(audio_protocol, "build_txt", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        apply_speaker_names(audio_path, {"0": "Анна"})
    assert _snapshot(tracked) == before
    assert not [p for p in directory.iterdir() if p.name.startswith(".")]
