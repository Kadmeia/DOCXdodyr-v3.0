"""A batch shares placeholders; restore must still return each file's own spelling."""
import re
from types import SimpleNamespace

from docx import Document

from backend_api import BackendApi
from document_restorer import DocumentRestorer, META_KEY, restore_document
from entity_registry import EntityResolver, collect_document_forms


class _Occurrence:
    def __init__(self, source, start, end):
        self.sofa = source
        self.begin_char = start
        self.end_char = end - 1


class _Person:
    type_name = "PERSON"

    def __init__(self, source, start, end):
        self.occurrence = [_Occurrence(source, start, end)]


class _Processor:
    _name = re.compile(r"Иванов Иван Иванович|И\. И\. Иванову")

    def process(self, source, *_args):
        return SimpleNamespace(
            entities=[_Person(source, m.start(), m.end()) for m in self._name.finditer(source.text)]
        )


def _api():
    api = BackendApi.__new__(BackendApi)
    api._pullenti_processor = _Processor()
    api.current_placeholders = {"PER": "[ФИО]"}
    api.bracket_type = "square"
    api.qwen_settings = SimpleNamespace(enabled=False)
    api._qwen_postprocessor = SimpleNamespace(last_status="disabled")
    api.user_exclusions = set()
    api.custom_replacements = set()
    api.save_original = True
    api.save_pdf = False
    api.save_decoder = True
    api.ocr_pdf = False
    api._window = None
    api.emit_audit_sidecars = False
    api.save_log_files = False
    api.save_audit_files = False
    api.open_output_folder = False
    return api


def test_resolver_records_the_surface_used_in_the_current_document():
    mapping, seen = {}, {}
    resolver = EntityResolver(seen, mapping)
    with collect_document_forms() as first:
        token = resolver.resolve("Иванов Иван Иванович", "PER", "[ФИО]")
    with collect_document_forms() as second:
        assert resolver.resolve("Иванов Иван Иванович", "PER", "[ФИО]") == token
    assert first == {token: {"NOMINATIVE": "Иванов Иван Иванович"}}
    assert second == first


def test_restorer_prefers_forms_bound_to_the_document(tmp_path):
    doc = tmp_path / "a_cleaned.docx"
    d = Document()
    d.add_paragraph("Доверенность выдана [ФИО_1].")
    d.save(doc)
    from document_restorer import _sha256
    decoder = {
        "[ФИО_1]": {
            "type": "PER", "original": "И. И. Иванову", "language": "RU", "case": "NOMINATIVE",
            "forms": {"NOMINATIVE": "Иванов Иван Иванович"},
        },
        META_KEY: {"documents": [{"path": doc.name, "sha256": _sha256(doc), "forms": {"[ФИО_1]": {"DATIVE": "И. И. Иванову"}}}]},
    }
    restorer = DocumentRestorer(decoder)
    restorer._select_document_forms(doc)
    assert restorer.apply_replacements("Доверенность выдана [ФИО_1].") == "Доверенность выдана И. И. Иванову."
    other = tmp_path / "other.docx"
    Document().save(other)
    restorer._select_document_forms(other)
    assert restorer.apply_replacements("Истец: [ФИО_1].") == "Истец: Иванов Иван Иванович."


def test_folder_batch_restores_each_file_with_its_own_spelling(tmp_path):
    from folder_pipeline import FolderAnonymizationPipeline, DEFAULT_OUTPUT_DIR_NAME

    case = tmp_path / "Дело"
    case.mkdir()
    full = Document()
    full.add_paragraph("Истец: Иванов Иван Иванович")
    full.save(case / "1_иск.docx")
    short = Document()
    short.add_paragraph("Доверенность выдана И. И. Иванову")
    short.save(case / "2_доверенность.docx")

    result = FolderAnonymizationPipeline(_api(), emit_sidecars=False).process(case)
    assert result.error_count == 0

    outputs = {p.name: p for p in (case / DEFAULT_OUTPUT_DIR_NAME).glob("*.docx")}
    tokens = {
        name: re.findall(r"\[ФИО_\d+\]", Document(path).paragraphs[0].text) for name, path in outputs.items()
    }
    assert len({t for found in tokens.values() for t in found}) == 1, tokens  # one person, one token

    restored = {
        name: Document(restore_document(path)).paragraphs[0].text for name, path in outputs.items()
    }
    assert sorted(restored.values()) == ["Доверенность выдана И. И. Иванову", "Истец: Иванов Иван Иванович"]
