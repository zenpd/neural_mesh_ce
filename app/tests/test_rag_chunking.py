from __future__ import annotations

from io import BytesIO

from openpyxl import Workbook
from docx import Document
from pptx import Presentation
from pptx.util import Inches
import pytest

from services.uploads import UploadRefused
from knowledge.packgen import chunk_document
from services.uploads import extract_text


def powerpoint_bytes(
    title: str = "Pump restart procedure",
    body: str = "Inspect the cyan bypass pressure gauge before restarting the pump.",
    *,
    table: list[list[str]] | None = None,
    hidden: bool = False,
    notes: str = "",
) -> bytes:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = title
    textbox = slide.shapes.add_textbox(Inches(1), Inches(1.8), Inches(8), Inches(1))
    textbox.text_frame.text = body
    if table:
        shape = slide.shapes.add_table(len(table), len(table[0]), Inches(1), Inches(3), Inches(8), Inches(1.5))
        for row_index, row in enumerate(table):
            for column_index, value in enumerate(row):
                shape.table.cell(row_index, column_index).text = value
    if notes:
        slide.notes_slide.notes_text_frame.text = notes
    if hidden:
        hidden_slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        hidden_slide.shapes.title.text = "Hidden slide"
        hidden_slide.placeholders[1].text = "Hidden slide content that must not be indexed."
        hidden_slide._element.set("show", "0")
        next_slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        next_slide.shapes.title.text = "Second visible slide"
        next_slide.placeholders[1].text = "Visible content after the hidden slide."
    stream = BytesIO()
    presentation.save(stream)
    return stream.getvalue()


def excel_bytes(sheets: list[tuple[str, list[list[object]]]] | None = None) -> bytes:
    workbook = Workbook()
    default = workbook.active
    supplied = sheets or [
        ("Pump schedule", [
            [],
            ["Asset", "Action", "Marker code"],
            ["Pump 7", "Inspect the bypass valve", "WORKSHEET-ROW-771"],
            [None, None, None],
            ["Pump 9", "Check the return line", "WORKSHEET-ROW-882"],
        ]),
        ("Valve checks", [
            ["Valve", "Procedure"],
            ["V-4", "Record the pressure before restart"],
        ]),
    ]
    for index, (name, rows) in enumerate(supplied):
        worksheet = default if index == 0 else workbook.create_sheet()
        worksheet.title = name
        for row_index, row in enumerate(rows, start=1):
            for column_index, value in enumerate(row, start=1):
                if value is not None:
                    worksheet.cell(row_index, column_index, value)
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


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


def test_powerpoint_extraction_keeps_visible_slides_text_and_tables_only():
    source = powerpoint_bytes(
        title="Pump restart",
        body="Check the cyan bypass gauge before restarting the pump.",
        table=[["Equipment", "Required check"], ["PUMP-7", "Read the pressure gauge"]],
        hidden=True,
        notes="Speaker notes contain NOTES-SECRET-991 and must not be indexed.",
    )

    text, fmt = extract_text("maintenance.pptx", source)

    assert fmt == "powerpoint"
    assert "Slide 1: Pump restart" in text
    assert "Check the cyan bypass gauge" in text
    assert "| Equipment | Required check |" in text
    assert "| PUMP-7 | Read the pressure gauge |" in text
    assert "Slide 3: Second visible slide" in text
    assert "Slide 2" not in text and "Hidden slide" not in text and "NOTES-SECRET-991" not in text


def test_excel_extraction_keeps_sheet_order_headers_and_original_row_numbers():
    text, fmt = extract_text("maintenance.xlsx", excel_bytes())

    assert fmt == "excel"
    assert text.index("Sheet: Pump schedule | Row: 3") < text.index("Sheet: Pump schedule | Row: 5")
    assert text.index("Sheet: Pump schedule") < text.index("Sheet: Valve checks")
    assert "Asset: Pump 7\nAction: Inspect the bypass valve\nMarker code: WORKSHEET-ROW-771" in text
    assert "Sheet: Pump schedule | Row: 5\nAsset: Pump 9" in text


@pytest.mark.parametrize(("filename", "data", "reason"), [
    ("broken.pptx", b"not a PowerPoint", "The PowerPoint file could not be read"),
    ("broken.xlsx", b"not an Excel workbook", "The Excel workbook could not be read"),
])
def test_malformed_office_files_are_refused(filename, data, reason):
    with pytest.raises(UploadRefused, match=reason):
        extract_text(filename, data)


def test_empty_office_documents_and_unsupported_formats_are_refused():
    stream = BytesIO()
    Presentation().save(stream)
    with pytest.raises(UploadRefused, match="No text was found\\. The slides may hold pictures only\\."):
        extract_text("empty.pptx", stream.getvalue())

    with pytest.raises(UploadRefused, match="At least 40"):
        extract_text("empty.xlsx", excel_bytes([("Empty", [])]))
    with pytest.raises(UploadRefused, match="not read"):
        extract_text("legacy.xls", b"unsupported spreadsheet")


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
