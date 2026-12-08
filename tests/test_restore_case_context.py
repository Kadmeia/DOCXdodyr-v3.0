"""Context case detection must not mistake the end of a word for a preposition."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from entity_inflection import ContextCaseResolver, EntityInflector  # noqa: E402


@pytest.mark.parametrize("before", [
    "Договор заключен между ООО ",
    "Контрагент: ООО ",
    "ООО ",
    "Представитель ПАО ",
    "Адрес: ул. Лесная, д. 5, корп. 2, ООО ",
])
def test_word_endings_are_not_prepositions(before):
    text = before + "[Наименование_1]"
    assert ContextCaseResolver().resolve(text, len(before)) == "NOMINATIVE"


@pytest.mark.parametrize("before, case", [
    ("сведения о ", "PREPOSITIONAL"),
    ("договор с ", "INSTRUMENTAL"),
    ("иск к ", "DATIVE"),
    ("письмо от ", "GENITIVE"),
    ("(о ", "PREPOSITIONAL"),
])
def test_real_prepositions_still_set_the_case(before, case):
    text = before + "[ФИО_1]"
    assert ContextCaseResolver().resolve(text, len(before)) == case


@pytest.mark.parametrize("name", ["'Ромашка'", "«Ромашка»", '"Ромашка"', "„Ромашка“", "“Ромашка”"])
def test_quoted_organization_name_is_never_inflected(name):
    record = {"type": "ORG", "original": name, "language": "RU", "head_word": "ромашка", "forms": {}}
    assert EntityInflector().inflect(record, "PREPOSITIONAL") == name
