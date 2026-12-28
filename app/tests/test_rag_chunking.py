from __future__ import annotations

from io import BytesIO

from docx import Document

from knowledge.packgen import chunk_document
from services.uploads import extract_text


def test_document_chunks_keep_section_context_on_deep_paragraphs():
    filler = "Routine inspection keeps equipment records current and prevents avoidable line delays. " * 10
    body = (
        "## Bearing inspection\n\n"
        f"Paragraph one describes the ordinary receiving checks. {filler}\n\n"
        f"Paragraph two records ORBIT-AXLE calibration limits. {filler}\n\n"
        f"Paragraph three records NIGHT-SHIFT vibration checks. {filler}\n\n"
        "## Seal inspection\n\n"
        "Paragraph four records the BLUE-SEAL replacement interval."
    )

    chunks = chunk_document(body)

    assert any("ORBIT-AXLE" in chunk and chunk.startswith("Bearing inspection: ") for chunk in chunks)
    assert any("NIGHT-SHIFT" in chunk and chunk.startswith("Bearing inspection: ") for chunk in chunks)
    assert any("BLUE-SEAL" in chunk and chunk.startswith("Seal inspection: ") for chunk in chunks)
    assert all(not chunk.endswith(": ") for chunk in chunks)


def test_long_lists_split_only_at_item_boundaries_and_repeat_heading_and_intro():
    items = [
        f"- ITEM-{index:02d} inspect the pressure valve and record the gauge reading before restarting the pump."
        for index in range(12)
    ]
    body = "## Pump restart\n\nRequired checks:\n\n" + "\n".join(items)

    chunks = chunk_document(body)

    assert len(chunks) > 1
    assert all(chunk.startswith("Pump restart: Required checks:\n") for chunk in chunks)
    for item in items:
        assert sum(item in chunk for chunk in chunks) == 1


def test_long_markdown_tables_drop_dividers_and_repeat_heading_and_header():
    header = "| Component | Limit |"
    rows = [
        f"| SENSOR-{index:02d} | maximum vibration is {index + 10} units during cold startup and inspection |"
        for index in range(12)
    ]
    body = "## Vibration limits\n\n" + "\n".join([header, "|---|---|", *rows])

    chunks = chunk_document(body)

    assert len(chunks) > 1
    assert all(chunk.startswith(f"Vibration limits: {header}\n") for chunk in chunks)
    assert all("|---|---|" not in chunk for chunk in chunks)
    for row in rows:
        assert sum(row in chunk for chunk in chunks) == 1


def test_word_extraction_keeps_tables_between_their_surrounding_sections():
    document = Document()
    document.add_paragraph("Storage handling section")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Condition"
    table.cell(0, 1).text = "Required action"
    table.cell(1, 0).text = "Damaged wrap"
    table.cell(1, 1).text = "Quarantine the pallet"
    document.add_paragraph("Following inspection section")
    document.add_paragraph("Record the pallet identifier and notify the receiving lead.")
    source = BytesIO()
    document.save(source)

    text, fmt = extract_text("handling.docx", source.getvalue())

    assert fmt == "word"
    assert text == (
        "Storage handling section\n\n"
        "Condition | Required action\nDamaged wrap | Quarantine the pallet\n\n"
        "Following inspection section\n\n"
        "Record the pallet identifier and notify the receiving lead."
    )


def test_markdown_extraction_keeps_section_boundaries_after_removing_heading_marks():
    text, fmt = extract_text(
        "sections.md",
        b"## First section\n\nThe first section has enough text to remain readable.\n\n"
        b"## Second section\n\nThe second section has its own separate content.",
    )

    assert fmt == "markdown"
    assert text == (
        "First section\n\nThe first section has enough text to remain readable.\n\n"
        "Second section\n\nThe second section has its own separate content."
    )
