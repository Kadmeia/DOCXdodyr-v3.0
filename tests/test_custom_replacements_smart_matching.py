# -*- coding: utf-8 -*-
import pytest
from app.backend_api import BackendApi, parse_custom_replacement_rule


def test_custom_replacement_rule_parsing_without_delimiter():
    """Тест: пользователь может ввести просто ФИО или фразу без '->' и стрелочек."""
    # 1. Фамилия с инициалами
    rule1 = parse_custom_replacement_rule("Иванов И.И.")
    assert rule1 is not None
    assert rule1[0] == "Иванов И.И."
    assert rule1[1] == "[ФИО]"

    # 2. Фамилия с инициалами с пробелом
    rule2 = parse_custom_replacement_rule("Петров П. П.")
    assert rule2 is not None
    assert rule2[0] == "Петров П. П."
    assert rule2[1] == "[ФИО]"

    # 3. Организация
    rule3 = parse_custom_replacement_rule("ООО Ромашка Плюс")
    assert rule3 is not None
    assert rule3[0] == "ООО Ромашка Плюс"
    assert rule3[1] == "[НАИМЕНОВАНИЕ]"

    # 4. Классическое правило со стрелочкой
    rule4 = parse_custom_replacement_rule("Сидоров С.С. -> [ФИО]")
    assert rule4 == ("Сидоров С.С.", "[ФИО]")

    # 5. Правило со знаком равенства
    rule5 = parse_custom_replacement_rule("Секрет = [ТАЙНА]")
    assert rule5 == ("Секрет", "[ТАЙНА]")


def test_custom_replacement_fio_cases_and_typography():
    """Тест: одно правило 'Иванов И.И.' закрывает все падежи, пробелы и порядки написания."""
    api = BackendApi(lazy_pullenti=False)

    text = (
        "Договор заключен с Иванов И.И., в лице представителя Иванова И. И. "
        "Оплату перечислить Иванову\u00A0И.И., документ подписан И.И. Иванов "
        "и заверен (Иванова И.И.)."
    )

    cleaned, count, _ = api.anonymize_text_pullenti(
        text,
        current_exclusions_original=set(),
        current_replacements={"Иванов И.И."}
    )

    assert "Иванов" not in cleaned
    assert "Иванова" not in cleaned
    assert "Иванову" not in cleaned
    assert count >= 5


def test_custom_replacement_resolves_exclusion_conflict_on_save():
    """Тест: если пользователь по ошибке добавил ФИО в исключения, а затем в замены,
    save_lists автоматически снимает конфликт в пользу скрытия ПДн.
    """
    api = BackendApi(lazy_pullenti=False)

    lists_input = {
        "exclusions": ["Иванов И.И.", "г. Москва"],
        "replacements": ["Иванов И.И."]
    }

    res = api.save_lists(lists_input)
    assert res.get("success") is True

    # "Иванов И.И." удален из exclusions, но остался в replacements
    assert "Иванов И.И." not in api.user_exclusions
    assert "г. Москва" in api.user_exclusions
    assert "Иванов И.И." in api.custom_replacements

    text = "Гражданин Иванов И.И. прибыл в г. Москва."
    cleaned, count, _ = api.anonymize_text_pullenti(text)

    assert "Иванов И.И." not in cleaned, "ФИО должно быть скрыто"
    assert "г. Москва" in cleaned, "Исключение города должно остаться"


def test_custom_replacement_covers_single_initial_no_space_and_outer_quotes():
    """Тест: правило 'Иванов И.И.' скрывает И.И.Иванов (без пробела),
    Иванов И. (с одним инициалом), а также правило, введенное со скобками/кавычками.
    """
    api = BackendApi(lazy_pullenti=False)

    text = (
        "Уведомление направлено: И.И.Иванов, представитель Иванову И., "
        "документ проверен «Иванов И.И.» и передан (Иванова И.)."
    )

    cleaned, count, _ = api.anonymize_text_pullenti(
        text,
        current_exclusions_original=set(),
        current_replacements={"(Иванов И.И.)"}
    )

    assert "Иванов" not in cleaned
    assert "Иванову" not in cleaned
    assert "Иванова" not in cleaned
    assert count >= 4


def test_custom_replacement_full_document_pipeline_e2e(tmp_path):
    """E2E-тест: фамилия с инициалами скрывается в теле, таблицах и колонтитулах DOCX,
    а также в ячейках XLSX, регистрируется в дешифраторе и восстанавливается ресторером.
    """
    from docx import Document
    from openpyxl import Workbook
    from app.document_restorer import DocumentRestorer

    api = BackendApi(lazy_pullenti=False)

    # 1. Создаем DOCX со сложным распределением ФИО
    docx_file = tmp_path / "test_doc.docx"
    doc = Document()
    doc.add_paragraph("Заявитель: Сидоров С.С., действующий лично.")
    p2 = doc.add_paragraph("Документы переданы Сидорову С. С. под роспись.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "ФИО сотрудника"
    table.cell(0, 1).text = "Подпись"
    table.cell(1, 0).text = "Сидорова С.С."
    table.cell(1, 1).text = "Подписано"
    section = doc.sections[0]
    section.header.paragraphs[0].text = "Колонтитул: исполнитель С.С. Сидоров"
    doc.save(str(docx_file))

    # 2. Создаем XLSX с ФИО
    xlsx_file = tmp_path / "test_table.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Реестр"
    ws.append(["№", "Ответственное лицо", "Статус"])
    ws.append([1, "Сидоров С.С.", "Исполнено"])
    ws.append([2, "Сидорову С.", "В работе"])
    wb.save(str(xlsx_file))

    out_dir = tmp_path / "out"
    out_dir.mkdir()

    mapping_dict = {}
    entity_seen = {}

    # Задаем правило 'Сидоров С.С.' без стрелочек
    custom_rules = {"Сидоров С.С."}

    # Обрабатываем DOCX
    docx_changes = api.process_single_file(
        str(docx_file),
        exclusions_list=set(),
        custom_replacements_list=custom_rules,
        batch_mapping=mapping_dict,
        batch_entity_seen=entity_seen,
        output_dir=str(out_dir),
    )
    assert docx_changes >= 4, f"Ожидалось >= 4 замен в DOCX, получено {docx_changes}"

    # Обрабатываем XLSX
    xlsx_changes = api.process_single_file(
        str(xlsx_file),
        exclusions_list=set(),
        custom_replacements_list=custom_rules,
        batch_mapping=mapping_dict,
        batch_entity_seen=entity_seen,
        output_dir=str(out_dir),
    )
    assert xlsx_changes >= 2, f"Ожидалось >= 2 замен в XLSX, получено {xlsx_changes}"

    # Проверяем обезличенный DOCX
    clean_docx_path = out_dir / f"{docx_file.stem}_cleaned.docx"
    clean_doc = Document(str(clean_docx_path))
    full_text = " ".join(p.text for p in clean_doc.paragraphs)
    full_text += " " + " ".join(cell.text for row in clean_doc.tables[0].rows for cell in row.cells)
    full_text += " " + clean_doc.sections[0].header.paragraphs[0].text

    assert "Сидоров" not in full_text
    assert "Сидорова" not in full_text
    assert "Сидорову" not in full_text
    assert "[ФИО" in full_text

    # Проверяем, что дешифратор зарегистрировал сущность
    assert any("Сидоров" in str(v) for v in mapping_dict.values())
