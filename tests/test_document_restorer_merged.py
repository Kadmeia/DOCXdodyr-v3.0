"""Восстановление значений в таблицах с объединёнными ячейками."""
import json

from docx import Document

from document_restorer import DocumentRestorer


def test_merged_cells_are_restored_and_counted_once(tmp_path):
    doc = Document()
    t = doc.add_table(rows=3, cols=3)
    t.cell(0, 0).merge(t.cell(0, 1))
    t.cell(1, 2).merge(t.cell(2, 2))
    t.cell(0, 0).text = "[ФИО_1]"
    t.cell(0, 2).text = "[ФИО_2]"
    t.cell(1, 2).text = "[ФИО_3]"
    t.cell(2, 0).text = "[ФИО_1]"
    src = tmp_path / "in.docx"
    out = tmp_path / "out.docx"
    doc.save(src)

    mapping = {
        "[ФИО_1]": "Иванов Пётр Сергеевич",
        "[ФИО_2]": "Петров Петр Петрович",
        "[ФИО_3]": "Сидоров Николай Викторович",
    }
    decoder = tmp_path / "decoder.json"
    decoder.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    logs: list[str] = []
    restorer = DocumentRestorer(mapping, log_callback=logs.append, bound_decoder_path=decoder.resolve())
    ok, _message = restorer.restore_docx(src, out)
    assert ok

    restored = Document(out)
    table = restored.tables[0]
    assert table.cell(0, 0).text == "Иванов Пётр Сергеевич"
    assert table.cell(0, 1).text == "Иванов Пётр Сергеевич"  # та же объединённая ячейка
    assert table.cell(0, 2).text == "Петров Петр Петрович"
    assert table.cell(1, 2).text == "Сидоров Николай Викторович"
    assert table.cell(2, 0).text == "Иванов Пётр Сергеевич"
    assert not any("[ФИО_" in c.text for row in table.rows for c in row.cells)

    counts = [int(line.rsplit(":", 1)[1]) for line in logs if line.startswith("Восстановлено замен:")]
    assert counts == [4]
