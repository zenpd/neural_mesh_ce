"""Documents a mesh admin uploads from the screens, grouped into named context graphs.

A file (text, Markdown, CSV, JSON, PDF, Word, PowerPoint or Excel) becomes one document of the catalogue item the admin chose, on the node of
the company chosen, or on the shared inputs node ("Others") for a file that belongs to no one company. The text is read
out of the file, cut into the rows the node indexes, and linked to the concepts of the group vocabulary whose names
appear in it. The record is kept at ``data_pack/<node>/contributions/<doc>.json``, the pack of the item's domain is
rebuilt with it (knowledge.packgen.rebuild_domain_pack), the node reads the rebuilt pack without a restart and the
central graph is refreshed from the node export. A failed check removes the record again and nothing changes.

Every upload belongs to one context graph: a name the admin gives with the first input, that later inputs are added to.
The graph is the union of the parts its inputs made in the central graph. Dropping a graph removes every input in it.

In this development build the API process writes into the node folders on the same machine, as the talent import does.
A deployment with one node per company network moves the writing into a node tool.
"""
from __future__ import annotations

import csv
import functools
import hashlib
from collections import Counter
from collections.abc import Iterable, Iterator
import io
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from knowledge import course_items, courses, packgen
from services import export_formats, graph_extract, sharing
from knowledge.validator import PackCheckFailed
from services.mesh_graph import _phrase_in, norm_tokens
from shared.registry import is_shared, node as registered_node, node_ids

KINDS = ["sop", "rca", "playbook", "post_mortem", "standard", "report", "policy", "wiki", "aggregate", "note", "study_material", "role_profile", "other"]
KIND_LABEL_MAX = 60
# The areas a new catalogue item can be added to, by the first letter of its code. Talent, mesh and shared-input items
# are not added at upload.
NEW_ITEM_AREAS = {"E": "engineering", "O": "operations", "C": "commercial", "R": "research", "F": "corporate", "L": "lessons"}
NEW_ITEM_TITLE_MAX = 120
# A catalogue item named at upload starts with the strictest rule: nothing of it leaves the company.
NEW_ITEM_RULE = {"sensitivity": "Restricted", "ceiling": "MD", "never_leave": True, "owner_role": "Node owner"}
# The item of a topic: the people of its company read and ask the whole text, and no other company learns that it exists.
TOPIC_ITEM_RULE = {"sensitivity": "Confidential", "ceiling": "RAG", "audience": "company", "owner_role": "Node owner"}
TOPIC_AREA = "corporate"
NO_COMPANY = ("Your login belongs to no company of the mesh, or the company sent is not one. Choose the company the files "
              "belong to. Nothing was kept.")
FORMATS = {".txt": "text", ".md": "markdown", ".csv": "csv", ".json": "json", ".pdf": "pdf", ".docx": "word",
           ".pptx": "powerpoint", ".xlsx": "excel"}
MAX_BYTES = 20_000_000
MIN_CHARS = 40
SUMMARY_CHARS = 400
GRAPH_NAME_MAX = 80
EXCEL_MAX_ROWS = int(os.environ.get("NEURALMESH_EXCEL_MAX_ROWS", "10000"))
EXCEL_MAX_CHARS = int(os.environ.get("NEURALMESH_EXCEL_MAX_CHARS", "500000"))
# a PDF or Word file often stores "fi", "fl" and "ff" as one joined letter, which the search and the linking read as no letter at all
JOINED_LETTERS = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st"})
EXPORT_FORMATS = export_formats.FIXED  # the formats written by code. services.export_formats adds the template formats


TOO_DEEP = "The JSON file is nested too deeply to be read."
# One change of the upload records at a time. Two uploads at the same moment would take the same document id, and a
# rebuild would read the records while another change writes them. The routes run these functions in worker threads. A
# course that is loaded writes the same keyword index, so it holds the same lock.
_WRITES = packgen.WRITES


def _one_at_a_time(fn):
    @functools.wraps(fn)
    def held(*args: Any, **kwargs: Any) -> Any:
        with _WRITES:
            return fn(*args, **kwargs)
    return held


_LIST_MARK = re.compile(r"^[ \t]*[-*+][ \t]+", re.M)


class UploadRefused(Exception):
    """The upload was not kept. The message says why in plain words."""


def _cell_text(value: Any, number_format: str = "General") -> str:
    """A cell of a sheet as its reader sees it: a date without an empty time, a percentage as one, a number with the
    currency or unit of its format, and without the last digits that only the binary form of a fraction has."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value, timedelta):
        minutes, seconds = divmod(int(value.total_seconds()), 60)
        return f"{minutes // 60}:{minutes % 60:02d}:{seconds:02d}"
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return " ".join(str(value).split())
    shown = number_format.split(";")[0]  # the part for positive numbers
    percent = "%" in re.sub(r'"[^"]*"|\\.', "", shown)
    number = value * 100 if percent else value
    text = str(int(number)) if float(number).is_integer() else format(number, ".15g")
    if percent:
        return text + "%"
    digit = re.search(r"[0#?]", shown)
    if digit:
        for unit in re.finditer(r'\[\$([^\]\-]+)[^\]]*\]|"([^"]*)"|([$\u20ac\u00a3\u20b9\u00a5])', shown):
            word = next((g for g in unit.groups() if g), "").strip()
            if any(c.isalnum() or c in "$\u20ac\u00a3\u20b9\u00a5" for c in word):
                text = f"{word} {text}" if unit.start() < digit.start() else f"{text} {word}"
    return text


def _table_parts(sheet: str, rows: Iterable[tuple[int, list[str]]]) -> Iterator[str]:
    """A table as text: one part for each row, and every cell says the name of its column. ``rows`` are the rows that hold
    something, with their numbers and without the empty cells at their end. Rows of one cell above the table are its title
    lines, or else a table of one column. A table that has only its column names gives these."""
    headers: list[str] | None = None
    header_row, seen = 0, False
    lead: list[tuple[int, list[str]]] = []

    def named(row: list[str]) -> list[str]:
        return [value or f"Column {index + 1}" for index, value in enumerate(row)]

    def part(number: int, values: list[str]) -> str:
        headers.extend(f"Column {index + 1}" for index in range(len(headers), len(values)))
        return f"Sheet: {sheet} | Row: {number}\n" + "\n".join(f"{header}: {value}" for header, value in zip(headers, values) if value)

    for number, values in rows:
        if headers is not None:
            seen = True
            yield part(number, values)
        elif len(values) == 1 and len(lead) < 5:
            lead.append((number, values))
        elif len(values) >= 2:
            for above, row in lead:
                yield f"Sheet: {sheet} | Row: {above}\n{row[0]}"
            headers, header_row, lead = named(values), number, []
        else:  # more single cells than a title has: a table of one column, under its first cell
            header_row, headers, seen = lead[0][0], named(lead[0][1]), True
            for below, row in [*lead[1:], (number, values)]:
                yield part(below, row)
    if headers is None and len(lead) > 1:  # a short table of one column
        headers, seen = named(lead[0][1]), True
        for below, row in lead[1:]:
            yield part(below, row)
    elif headers is None and lead:
        yield f"Sheet: {sheet} | Row: {lead[0][0]}\n{lead[0][1][0]}"
    elif headers is not None and not seen:
        only = "\n".join(value for value in headers if not value.startswith("Column "))
        if only:
            yield f"Sheet: {sheet} | Row: {header_row}\n{only}"


def _csv_text(filename: str, text: str) -> str:
    """A CSV file read as a sheet, so that a row deep in the file still says what its values are. A file that is no table,
    or a longer one than a sheet may be, stays as it is written."""
    from services.upload_suggest import title_from_name
    first = next((line for line in text.splitlines() if line.strip()), "")
    mark = max(",;\t|", key=first.count)
    if not first.count(mark):
        return text
    try:
        rows = []
        for number, row in enumerate(csv.reader(io.StringIO(text), delimiter=mark), start=1):
            values = [" ".join(cell.split()) for cell in row]
            while values and not values[-1]:
                values.pop()
            if values:
                rows.append((number, values))
    except csv.Error:
        return text
    read = "\n\n".join(_table_parts(title_from_name(filename), rows)) if len(rows) <= EXCEL_MAX_ROWS else ""
    return read if 0 < len(read) <= EXCEL_MAX_CHARS else text


def _unreadable(what: str) -> str:
    return f"The {what} could not be read. It may be damaged or locked with a password. Save it again without a password and choose the new file."


def extract_text(filename: str, data: bytes) -> tuple[str, str]:
    """The text of the file and the name of its format. A knowledge pack is refused here: it goes through the import tool."""
    ext = Path(filename).suffix.lower()
    fmt = FORMATS.get(ext)
    if fmt is None:
        raise UploadRefused(f"{ext or 'a file without an extension'} is not read. Upload .txt, .md, .csv, .json, .pdf, .docx, .pptx or .xlsx.")
    if len(data) > MAX_BYTES:
        raise UploadRefused(f"The file is larger than {MAX_BYTES // 1_000_000} MB.")
    if fmt == "pdf":
        from pypdf import PdfReader
        try:
            reader = PdfReader(io.BytesIO(data))
            pages = [(page.extract_text() or "").strip() for page in reader.pages]
        except Exception as exc:  # noqa: BLE001 - a broken file is refused, whatever the library says
            raise UploadRefused(_unreadable("PDF")) from exc
        if reader.pages and not any(pages):
            raise UploadRefused("This PDF holds only images, so no text could be read.")
        text = "\n\n".join(p for p in pages if p)
    elif fmt == "word":
        import docx
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        try:
            document = docx.Document(io.BytesIO(data))
        except Exception as exc:  # noqa: BLE001
            raise UploadRefused(_unreadable("Word file")) from exc
        parts = []
        for child in document.element.body.iterchildren():
            if isinstance(child, CT_P):
                paragraph = Paragraph(child, document)
                if paragraph.text.strip():
                    parts.append(paragraph.text.strip())
            elif isinstance(child, CT_Tbl):
                table = Table(child, document)
                rows = []
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        rows.append(" | ".join(cells))
                if rows:
                    parts.append("\n".join(rows))
        text = "\n\n".join(parts)
    elif fmt == "powerpoint":
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE

        try:
            presentation = Presentation(io.BytesIO(data))
            parts = []
            actual_text_chars = 0

            def read_shapes(shapes, title_id=None):
                nonlocal actual_text_chars
                found = []
                for shape in shapes:
                    if shape.shape_id == title_id:
                        continue
                    if shape.has_table:
                        rows = []
                        for row in shape.table.rows:
                            cells = [" ".join(cell.text.split()).replace("|", r"\|") for cell in row.cells]
                            actual_text_chars += sum(len(cell) for cell in cells)
                            if any(cells):
                                rows.append("| " + " | ".join(cells) + " |")
                        if rows:
                            divider = "| " + " | ".join("---" for _ in shape.table.columns) + " |"
                            found.append("\n".join((rows[0], divider, *rows[1:])))
                    elif shape.has_text_frame and shape.text.strip():
                        found.append(shape.text.strip())
                        actual_text_chars += len(shape.text.strip())
                    elif shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                        found.extend(read_shapes(shape.shapes, title_id))
                return found

            for slide_number, slide in enumerate(presentation.slides, start=1):
                if slide._element.get("show") == "0":
                    continue
                title_shape = slide.shapes.title
                title = " ".join(title_shape.text.split()) if title_shape is not None else ""  # one line, also with a line break in it
                if title:
                    actual_text_chars += len(title)
                parts.append(f"Slide {slide_number}: {title or '(untitled)'}")
                parts.extend(read_shapes(slide.shapes, title_shape.shape_id if title_shape is not None else None))
            text = "\n\n".join(parts)
            if actual_text_chars < MIN_CHARS:
                raise UploadRefused("No text was found. The slides may hold pictures only.")
        except UploadRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - as above
            raise UploadRefused(_unreadable("PowerPoint file")) from exc
    elif fmt == "excel":
        from openpyxl import load_workbook
        from openpyxl.utils.cell import range_boundaries
        from xml.etree import ElementTree
        from zipfile import ZipFile

        cached_workbook = None
        formula_workbook = None
        try:
            cached_workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            formula_workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
            parts = []
            extracted_chars = 0
            processed_rows = 0

            def trim_empty(values: list[str]) -> list[str]:
                while values and not values[-1]:
                    values.pop()
                return values

            def append_excel_part(part: str) -> None:
                nonlocal extracted_chars
                block_chars = len(part) + (2 if parts else 0)
                if extracted_chars + block_chars > EXCEL_MAX_CHARS:
                    raise UploadRefused(
                        f"The Excel workbook exceeds the {EXCEL_MAX_CHARS:,}-character extraction limit."
                    )
                parts.append(part)
                extracted_chars += block_chars

            visible_sheet_names: set[str] = set()
            try:
                with ZipFile(io.BytesIO(data)) as workbook_zip:
                    workbook_xml = workbook_zip.read("xl/workbook.xml")
                workbook_root = ElementTree.fromstring(workbook_xml)
                for sheet_node in workbook_root.findall(
                    ".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheets/"
                    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet"
                ):
                    if sheet_node.get("state", "visible") == "visible":
                        visible_sheet_names.add(sheet_node.get("name", ""))
            except (KeyError, ElementTree.ParseError):
                visible_sheet_names = {
                    worksheet.title
                    for worksheet in cached_workbook.worksheets
                    if worksheet.sheet_state == "visible"
                }
            formula_sheets = {
                worksheet.title: worksheet
                for worksheet in formula_workbook.worksheets
                if worksheet.title in visible_sheet_names
            }
            for worksheet in cached_workbook.worksheets:
                if worksheet.title not in visible_sheet_names:
                    continue
                worksheet.reset_dimensions()
                formula_sheet = formula_sheets.get(worksheet.title)
                if formula_sheet is not None:
                    formula_sheet.reset_dimensions()
                sheet_name = " ".join(worksheet.title.split())

                vertical_merges: dict[int, list[tuple[int, int]]] = {}
                if formula_sheet is not None:
                    worksheet_path = getattr(formula_sheet, "_worksheet_path", None)
                    if worksheet_path:
                        try:
                            with ZipFile(io.BytesIO(data)) as workbook_zip:
                                sheet_xml = workbook_zip.read(worksheet_path)
                            root = ElementTree.fromstring(sheet_xml)
                            for merge_node in root.findall(".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}mergeCell"):
                                reference = merge_node.get("ref")
                                if not reference:
                                    continue
                                min_col, min_row, max_col, max_row = range_boundaries(reference)
                                if min_col == max_col and min_row < max_row:
                                    vertical_merges.setdefault(min_col - 1, []).append((min_row, max_row))
                        except (KeyError, ElementTree.ParseError):
                            pass
                merged_values: dict[tuple[int, int], str] = {}

                def filled_rows() -> Iterator[tuple[int, list[str]]]:
                    nonlocal processed_rows
                    cached_rows = worksheet.iter_rows(values_only=True)
                    formula_rows = formula_sheet.iter_rows() if formula_sheet is not None else None
                    for row_number, cached_row in enumerate(cached_rows, start=1):
                        formula_row = next(formula_rows, ()) if formula_rows is not None else ()
                        values = []
                        for column_index, cached_value in enumerate(cached_row):
                            formula_cell = formula_row[column_index] if column_index < len(formula_row) else None
                            value = cached_value
                            if formula_cell is not None and getattr(formula_cell, "data_type", None) == "f":
                                formula_value = cached_value
                                if formula_value is None:
                                    array_formula = getattr(formula_cell.value, "text", None)
                                    formula_value = array_formula if array_formula is not None else formula_cell.value
                                    if formula_value is None:
                                        formula_value = ""
                                value = formula_value
                            values.append(_cell_text(value, getattr(formula_cell, "number_format", None) or "General"))

                        values = trim_empty(values)

                        for column_index, (start_row, end_row) in (
                            (column_index, merged_range)
                            for column_index, merged_ranges in vertical_merges.items()
                            for merged_range in merged_ranges
                        ):
                            if start_row == row_number and column_index < len(values):
                                merged_values[(column_index, end_row)] = values[column_index]
                            elif start_row < row_number <= end_row:
                                carried = merged_values.get((column_index, end_row))
                                if carried:
                                    if column_index >= len(values):
                                        values.extend([""] * (column_index - len(values) + 1))
                                    values[column_index] = carried
                        values = trim_empty(values)

                        if not any(values):
                            continue
                        processed_rows += 1
                        if processed_rows > EXCEL_MAX_ROWS:
                            raise UploadRefused(
                                f"The Excel workbook exceeds the {EXCEL_MAX_ROWS:,}-row processing limit."
                            )

                        yield row_number, values

                for part in _table_parts(sheet_name, filled_rows()):
                    append_excel_part(part)
            text = "\n\n".join(parts)
        except UploadRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - as above
            raise UploadRefused(_unreadable("Excel workbook")) from exc
        finally:
            if formula_workbook is not None:
                formula_workbook.close()
            if cached_workbook is not None:
                cached_workbook.close()
    else:
        text = data.decode("utf-8", errors="replace")
        if fmt == "json":
            try:
                parsed = json.loads(text)
            except RecursionError as exc:
                raise UploadRefused(TOO_DEEP) from exc
            except ValueError as exc:
                raise UploadRefused("The JSON file could not be parsed.") from exc
            if isinstance(parsed, dict) and parsed.get("format") == "neuralmesh.knowledge-pack":
                raise UploadRefused("This is a knowledge pack. A pack is sent through the import tool of the context contract, not uploaded.")
            try:
                text = _json_text(parsed)
            except RecursionError as exc:
                raise UploadRefused(TOO_DEEP) from exc
        elif fmt == "csv":
            text = _csv_text(filename, data.decode("utf-8-sig", errors="replace"))
        elif fmt == "markdown":
            # heading marks, list markers and emphasis are layout, not words: the summary and the index keep the words only
            text = re.sub(r"^[ \t]{0,3}#{1,6}[ \t]+", "", text, flags=re.M)
            text = _LIST_MARK.sub("", text)
            text = text.replace("**", "").replace("__", "")
    text = text.replace("\r\n", "\n").translate(JOINED_LETTERS).strip()
    if len(text) < MIN_CHARS:
        raise UploadRefused(f"The file holds {len(text)} characters of text. At least {MIN_CHARS} are needed.")
    return text, fmt


def _json_text(value: Any, depth: int = 0) -> str:
    """JSON as readable lines: one paragraph per top-level entry, "key: value" inside."""
    if isinstance(value, dict):
        lines = [f"{k}: {_json_text(v, depth + 1)}" for k, v in value.items()]
        return ("\n\n" if depth == 0 else ", ").join(lines)
    if isinstance(value, list):
        return ("\n\n" if depth == 0 else ", ").join(_json_text(v, depth + 1) for v in value)
    return str(value)


def headings_of(data: bytes, fmt: str) -> str | None:
    """The file as written, where its headings carry their marks. None for a format whose text says nothing about headings."""
    return data.decode("utf-8", errors="replace") if fmt in ("markdown", "text") else None


def summary_of(text: str, limit: int = SUMMARY_CHARS) -> str:
    """The first sentences of the text, up to ``limit`` characters."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    cut = flat.rfind(". ", 0, limit)
    return (flat[: cut + 1] if cut > limit // 3 else flat[:limit].rstrip() + "…").strip()


def datapoints_of(node: str) -> dict[str, dict[str, Any]]:
    """The catalogue items of a node from its pack files: code -> datapoint fields plus ``domain``."""
    out: dict[str, dict[str, Any]] = {}
    for path in sorted((packgen.DATA / node / "packs").glob("*/pack.json")):
        if path.parent.name == course_items.DOMAIN:
            continue  # courses come from an application, a file is never uploaded under their items
        try:
            pack = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for dp in pack.get("datapoints", []):
            out[dp["catalogue_id"]] = {**dp, "domain": pack["pack"]["domain"]}
    return out


def items_for_files(node: str) -> dict[str, dict[str, Any]]:
    """The catalogue items a file can be kept under: without the roles, which an application sends."""
    return {code: dp for code, dp in datapoints_of(node).items() if code != packgen.ROLES_ITEM}


def _folder(node: str) -> Path:
    return packgen.DATA / node / packgen.CONTRIBUTIONS


def new_item_areas(node: str) -> list[dict[str, str]]:
    """The areas a new catalogue item of the node can go to: those of NEW_ITEM_AREAS the node has a pack for. The
    shared inputs node gets none, because every input there goes under its one shared item."""
    if is_shared(node):
        return []
    have = {dp["domain"] for dp in datapoints_of(node).values()}
    return [{"letter": letter, "domain": domain, "title": packgen.DOMAIN_TITLES[domain]} for letter, domain in NEW_ITEM_AREAS.items() if domain in have]


def items_to_choose(node: str) -> dict[str, dict[str, Any]]:
    """The items a person may name for a file. The item of a topic is not one of them: the topic decides it."""
    topics = {code for code, item in packgen.added_items_of(node).items() if item.get("topic")}
    return {code: dp for code, dp in items_for_files(node).items() if code not in topics}


def _new_item(node: str, title: str, domain: str, user: dict, synthetic: bool = False) -> tuple[str, dict, Path, dict]:
    """Name a new catalogue item of the node in the area ``domain`` and keep it under added_items. The item takes the
    next free code of the area's letter and the rule NEW_ITEM_RULE. Returns the code, the item with its domain, and the
    file and content to write. Nothing is written here: the caller writes it with the upload record."""
    title = " ".join((title or "").split())
    if is_shared(node):
        raise UploadRefused("Every input of the shared node goes under its one shared item. A new item is added to a company.")
    if len(title) < 3:
        raise UploadRefused("The name of a new catalogue item has at least 3 characters.")
    if len(title) > NEW_ITEM_TITLE_MAX:
        raise UploadRefused(f"The name of a new catalogue item has at most {NEW_ITEM_TITLE_MAX} characters.")
    areas = {a["domain"]: a["letter"] for a in new_item_areas(node)}
    if domain not in areas:
        raise UploadRefused(f"{registered_node(node).display} has no {domain} area for a new item. Areas: {', '.join(areas) or 'none'}.")
    items = datapoints_of(node)
    for code, dp in items.items():
        if dp["title"].casefold() == title.casefold():
            raise UploadRefused(f'{registered_node(node).display} has the item {code} named "{dp["title"]}". Choose it from the list.')
    taken = set(items) | set(packgen.added_items_of(node))
    letter = areas[domain]
    number = next(n for n in range(1, 100) if f"{letter}-{n:02d}" not in taken)
    code = f"{letter}-{number:02d}"
    item = {"code": code, "title": title, **NEW_ITEM_RULE, "synthetic": bool(synthetic),  # the mark of the upload that named it
            "added": {"by_role": "Mesh admin", "by_company": str(user.get("company", "")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    path = packgen.DATA / node / packgen.ADDED_ITEMS / f"{code}.json"
    return code, {**item, "domain": domain}, path, item


def topic_item_of(node: str, graph_id: str) -> str | None:
    """The code of the item that holds this company's files of a topic, None before its first file."""
    return next((code for code, item in packgen.added_items_of(node).items() if item.get("topic") == graph_id), None)


def _new_topic_item(node: str, graph: dict, user: dict, synthetic: bool) -> tuple[str, dict, Path, dict]:
    """The item of a company's files in a topic, as _new_item gives it. It starts with TOPIC_ITEM_RULE."""
    items = {**datapoints_of(node), **packgen.added_items_of(node)}
    letter = next((a["letter"] for a in new_item_areas(node) if a["domain"] == TOPIC_AREA), None)
    if letter is None:
        raise UploadRefused(f"{company_label(node)} takes no topics.")
    number = next((n for n in range(1, 100) if f"{letter}-{n:02d}" not in items and packgen.domain_of(f"{letter}-{n:02d}") == TOPIC_AREA), None)
    if number is None:
        raise UploadRefused(f"{company_label(node)} has no free number for another topic: a company holds at most about 95. "
                            "Add the file to a topic it has files in already.")
    code = f"{letter}-{number:02d}"
    item = {"code": code, "title": f"Topic: {graph['name']}", "topic": graph["id"], **TOPIC_ITEM_RULE, "synthetic": bool(synthetic),
            "added": {"by_role": "Mesh admin", "by_company": str(user.get("company", "")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    return code, {**item, "domain": TOPIC_AREA}, packgen.DATA / node / packgen.ADDED_ITEMS / f"{code}.json", item


@_one_at_a_time
def share_topic(node: str, graph_id: str, audience: str) -> dict[str, Any]:
    """Who sees the files a company has in a topic: "company" or "group"."""
    if audience not in ("company", "group"):
        raise UploadRefused("Choose the own company or all companies.")
    if node not in node_ids():
        raise UploadRefused(NO_COMPANY)
    code = topic_item_of(node, graph_id)
    if code is None:
        raise UploadRefused("This company has no files in this topic whose sharing is set by topic.")
    path = packgen.DATA / node / packgen.ADDED_ITEMS / f"{code}.json"
    before = path.read_bytes()
    _write_atomic(path, {**json.loads(before), "audience": audience})
    try:
        packgen.rebuild_domain_pack(node, packgen.domain_of(code), build_vectors=False)
    except Exception:
        _write_raw_atomic(path, before)
        packgen.rebuild_domain_pack(node, packgen.domain_of(code), build_vectors=False)
        raise
    return {"node_id": node, "graph_id": graph_id, "item": code, "audience": audience}


def _next_id(node: str, code: str) -> str:
    taken = {r["document"]["id"] for status in ("accepted", "rejected", "removed") for r in packgen.contributions_of(node, status)}
    n = 1
    while f"{node}:{code}-U{n:03d}" in taken:
        n += 1
    return f"{node}:{code}-U{n:03d}"


def _latest_source_revision(node: str, code: str, source_id: str) -> dict | None:
    revisions = [
        record for record in packgen.contributions_of(node, "accepted")
        if record.get("source_id") == source_id
        and record.get("document", {}).get("datapoint") == f"{node}:{code}"
    ]
    return max(revisions, key=lambda record: (record.get("revision_number", 1), record.get("upload", {}).get("at", "")),
               default=None)


def url_source_id(source_url: str) -> str:
    """The stable source ID of a web page: its address, or a hash of an address that is too long for an ID."""
    return source_url if len(source_url) <= 200 else "url:" + hashlib.sha256(source_url.encode("utf-8")).hexdigest()


def source_record(node: str, source_url: str) -> dict | None:
    """The newest kept version of this web page in one company, None when the company keeps none."""
    if node not in node_ids():
        return None
    records = packgen.contributions_of(node, "accepted")
    replaced = {r["document"].get("supersedes") for r in records}
    found = [r for r in records if r["document"]["id"] not in replaced
             and (r.get("source_id") == url_source_id(source_url) or r.get("upload", {}).get("source_url") == source_url)]
    return max(found, key=lambda r: (r["upload"].get("at", ""), r.get("revision_number", 1)), default=None)


def _next_revision_number(node: str, code: str, source_id: str) -> int:
    revisions = [
        record.get("revision_number", 0)
        for status in ("accepted", "removed")
        for record in packgen.contributions_of(node, status)
        if record.get("source_id") == source_id
        and record.get("document", {}).get("datapoint") == f"{node}:{code}"
    ]
    return max(revisions, default=0) + 1


def normalized_text_sha256(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


def concepts_in(rt: Any, text: str, tags: list[str] | None = None) -> dict[str, str]:
    """The concepts of the group vocabulary the text is linked to, each with how it matched: "phrase" when the label or
    an alias appears in the text as a whole phrase, "words" when every word of the label appears somewhere in the text,
    "tag" when a tag of the upload is the label or an alias, or inside one."""
    tokens = norm_tokens(text)
    present = set(tokens)
    tag_phrases = [norm_tokens(t.replace("-", " ")) for t in (tags or [])]
    found: dict[str, str] = {}
    for n, d in rt.mesh.graph.nodes(data=True):
        if d.get("type") != "Concept" or d.get("retired"):
            continue
        names = [norm_tokens(x) for x in [d.get("label") or "", *(d.get("aliases") or [])]]
        names = [x for x in names if x]
        if any(_phrase_in(phrase, tokens) for phrase in names):
            found[n] = "phrase"
        elif any(tp and (_phrase_in(tp, phrase) or _phrase_in(phrase, tp)) for phrase in names for tp in tag_phrases):
            found[n] = "tag"
        elif names and all(w in present for w in names[0]):
            found[n] = "words"
    return dict(sorted(found.items()))


def topics_in(rt: Any, node: str, domain: str, text: str, tags: list[str] | None = None) -> list[str]:
    """Match only active Topics owned by this company and pack domain."""
    tokens = norm_tokens(text)
    present = set(tokens)
    tag_phrases = [norm_tokens(t.replace("-", " ")) for t in (tags or [])]
    found: list[str] = []
    for topic_id, data in rt.mesh.graph.nodes(data=True):
        if data.get("type") != "Topic" or data.get("retired"):
            continue
        if data.get("subsidiary") != node or data.get("domain") != domain:
            continue
        names = [norm_tokens(x) for x in [data.get("label") or "", *(data.get("aliases") or [])]]
        names = [phrase for phrase in names if phrase]
        if any(_phrase_in(phrase, tokens) for phrase in names):
            found.append(topic_id)
        elif any(tp and (_phrase_in(tp, phrase) or _phrase_in(phrase, tp)) for phrase in names for tp in tag_phrases):
            found.append(topic_id)
        elif names and all(word in present for word in names[0]):
            found.append(topic_id)
    return sorted(set(found))


def _tags(raw: str | list[str] | None) -> list[str]:
    items = raw if isinstance(raw, list) else re.split(r"[,\n]", raw or "")
    return list(dict.fromkeys(t for t in (packgen._tag(x) for x in items) if t))


def _write_atomic(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ── context graphs: the named groups of uploads ──────────────────────────────
def graph_ref(record: dict) -> dict[str, str]:
    """The context graph an upload belongs to. An upload kept before graphs had names is its own graph, named after
    its title, with the document id as the graph id."""
    ref = record.get("context_graph")
    if isinstance(ref, dict) and ref.get("id") and ref.get("name"):
        return {"id": str(ref["id"]), "name": str(ref["name"])}
    return {"id": record["document"]["id"], "name": record["document"]["title"]}


def _all_records(statuses: tuple[str, ...] = ("accepted",)) -> list[tuple[str, dict]]:
    """(node, record) for every upload of every node with one of the statuses."""
    return [(node, record) for node in node_ids() for status in statuses for record in packgen.contributions_of(node, status)]


def _graph_for(graph_id: str | None, graph_name: str | None, title: str, join: bool = False) -> dict[str, str]:
    """The context graph a new upload joins: an existing one by id, a new one by name, or, when neither is given, the
    graph named after the title (joined when it exists, opened when it does not)."""
    existing = {graph_ref(r)["id"]: graph_ref(r) for _, r in _all_records(("accepted", "removed"))}
    by_name = {graph_ref(r)["name"].casefold(): graph_ref(r) for _, r in _all_records()}
    graph_id = (graph_id or "").strip()
    graph_name = " ".join((graph_name or "").split())
    if graph_id:
        if graph_id not in existing:
            raise UploadRefused(f"There is no context graph {graph_id} to add to. Choose one from the list, or open a new one with a name.")
        return existing[graph_id]
    if graph_name:
        if len(graph_name) > GRAPH_NAME_MAX:
            raise UploadRefused(f"The name of a context graph has at most {GRAPH_NAME_MAX} characters.")
        if join and graph_name.casefold() in by_name:
            return by_name[graph_name.casefold()]  # a topic typed by its name is the same topic
        if graph_name.casefold() in by_name:
            raise UploadRefused(f'A context graph named "{graph_name}" exists. Choose it to add this input to it, or give the new graph another name.')
        return {"id": f"g-{uuid.uuid4().hex[:8]}", "name": graph_name}
    name = " ".join(title.split())[:GRAPH_NAME_MAX].strip()
    return by_name.get(name.casefold()) or {"id": f"g-{uuid.uuid4().hex[:8]}", "name": name}


def upload_graph_info(graph_id: str) -> dict[str, Any] | None:
    """An uploaded context graph that a JSON may correct (services.context_graph_ingest): its id, its name and whether
    every input kept in it is marked invented, and the nodes that keep its inputs. None when no kept input carries the id."""
    found = [(node, r) for node, r in _all_records() if graph_ref(r)["id"] == graph_id]
    if not found:
        return None
    records = [r for _, r in found]
    return {"id": graph_id, "name": graph_ref(records[0])["name"], "synthetic": all(r.get("synthetic") is True for r in records),
            "nodes": sorted({node for node, _ in found})}


def graphs_of(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The context graphs of the listed uploads, newest first: id, name, how many inputs are in it and how many were
    removed, the nodes and companies that keep its inputs, and the time of the latest upload."""
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        ref = item["context_graph"]
        g = out.setdefault(ref["id"], {"id": ref["id"], "name": ref["name"], "inputs": 0, "removed": 0, "nodes": set(), "companies": set(),
                                       "latest": item["upload"]["at"]})
        if item["status"] == "accepted":
            g["inputs"] += 1
            g["nodes"].add(item["node_id"])
            g["companies"].add(item["company"])
        elif item["status"] == "removed":
            g["removed"] += 1
        g["latest"] = max(g["latest"], item["upload"]["at"])
    graphs = [{**g, "nodes": sorted(g["nodes"]), "companies": sorted(g["companies"])} for g in out.values()]
    graphs.sort(key=lambda g: g["latest"], reverse=True)
    return graphs


AUTO_KIND = "auto"  # the kind choice that leaves the kind to services.upload_kind


def _extract_caller(rt: Any, sensitivity: str | None, synthetic: bool):
    """The model caller for the extract step, bound to the item's sensitivity and the upload's real or invented mark, so
    the model policy keeps a cloud model away from real data. None when no model is configured."""
    orchestrator = getattr(rt, "orchestrator", None)
    backend = getattr(orchestrator, "backend", None)
    if backend is None:
        return None
    from services.context.llm import make_caller
    calls: list[dict] = []
    call = make_caller(backend, app_env=getattr(orchestrator, "app_env", "development"), trace_id=f"extract-{uuid.uuid4().hex[:8]}",
                       sensitivities={sensitivity} if sensitivity else set(), all_synthetic=bool(synthetic), calls=calls)
    call.calls = calls  # read by extract_record, which writes the model and the prompt of each step into the extraction file
    return call


def set_topics_aside(rt: Any, node: str, record: dict, call, dp: dict, people: dict[str, str] | None = None) -> int:
    """Take off the document the topics the check finds it is not about (graph_extract.check_topics), so that the central
    graph, the routing of Ask, the links between inputs and the description no longer rest on them. Two kinds go: one
    the model judged the document is not about, and one matched only by its words standing apart in the text, with no
    sentence naming it, which code takes off once the model gave its verdicts on the others. A topic the person tagged is
    never taken off. The record keeps each one under "topics_set_aside" with the reason, and the pack of its domain is
    rebuilt. Nothing is taken off when the model gave no verdict. The number of topics taken off."""
    if call is None or not record["document"].get("concepts"):
        return 0
    checks = graph_extract.check_topics(rt, record, call, people)
    if not any(v.get("by") == "model" for v in checks.values()):
        return 0  # the model gave no verdict: nothing is taken off by code alone
    gone = {cid: v for cid, v in checks.items() if v["verdict"] == "not_supported" and cid not in (record.get("topics_kept") or [])}
    if not gone:
        return 0
    doc_id = record["document"]["id"]
    with _WRITES:  # the record is read again here, so a removal or a person's change made meanwhile is not overwritten
        current = record_of(node, doc_id)
        if current is None or current.get("status") != "accepted":
            return 0
        doc = current["document"]
        doc["concepts"] = [c for c in doc.get("concepts") or [] if c not in gone]
        current["concept_matches"] = {c: m for c, m in (current.get("concept_matches") or {}).items() if c not in gone}
        gone_tags = {c.split(":", 1)[1] for c in gone}
        doc["tags"] = [t for t in doc.get("tags") or [] if t not in gone_tags]
        earlier = [{**x, "sentence": graph_extract.without_speaker(x["sentence"], people or {})} if x.get("sentence") else x for x in current.get("topics_set_aside") or []]
        current["topics_set_aside"] = [*earlier, *({"concept": c, **v} for c, v in gone.items())]
        if not doc["concepts"]:
            doc.pop("concepts")
        _write_atomic(_folder(node) / f"{doc_id.split(':', 1)[1]}.json", current)
        if dp.get("domain"):
            packgen.rebuild_domain_pack(node, dp["domain"], build_vectors=True)
    record.update(current)
    return len(gone)


def things_of_graph(node: str, graph_id: str, leave_out: str | None = None) -> list[tuple[str, str]]:
    """The things the model took from the other inputs of a graph kept by the same company, as (name, type), the most
    named first. The model is shown them so that it names a thing it finds again the same way."""
    count: Counter[tuple[str, str]] = Counter()
    for n, r in _all_records():
        if n != node or graph_ref(r)["id"] != graph_id or r["document"]["id"] == leave_out:
            continue
        for e in (graph_extract.read(r["document"]["id"]) or {}).get("entities", []):
            if e.get("by") == "model" and e.get("type") in graph_extract.ENTITY_TYPES:
                count[(e["name"], e["type"])] += 1
    return [x for x, _ in count.most_common(graph_extract.EXISTING_MAX)]


def extract_record(rt: Any, node: str, record: dict) -> dict[str, Any] | None:
    """Make the extraction of an accepted upload (services.graph_extract) and return its counts. A failure is returned,
    never raised: the upload is kept either way, and the extraction can be made again."""
    try:
        dp = datapoints_of(node).get(record["document"]["datapoint"].split(":", 1)[1], {})
        call = _extract_caller(rt, dp.get("sensitivity"), record.get("synthetic") is True)
        made = graph_extract.extract(rt, node, record, call, existing=things_of_graph(node, graph_ref(record)["id"], record["document"]["id"]))
        graph_extract.verify(rt, record["document"]["id"], call)  # the model checks every link it or code proposed against its sentence
        removed = set_topics_aside(rt, node, record, call, dp, made.get("_people"))
        graph_extract.stamp(record["document"]["id"], getattr(call, "calls", None) or [])
        out = graph_extract.summary(graph_extract.read(record["document"]["id"])) or {}
        return {**out, **({"topics_set_aside": removed} if removed else {})}
    except Exception as exc:  # noqa: BLE001 - reported with the upload
        return {"failed": type(exc).__name__}


def is_real(doc_id: str | None) -> bool:
    """Whether a document is an upload, or a part of a course, that was not sent as invented data. A document of the
    sample packs, which are invented, is not. The model policy reads this before a cloud model may see the document (the
    real data plan, step 1)."""
    node = (doc_id or "").split(":", 1)[0]
    if not doc_id or node not in node_ids():
        return False
    course = course_items.numbers(doc_id)
    if course:
        return not courses.is_synthetic(node, course[0])
    if not re.search(r"-U\d{3,}$", doc_id):
        return False  # a document of the sample packs, which are invented
    try:  # the record of an upload is one file named after the document
        record = json.loads((_folder(node) / f"{doc_id.split(':', 1)[1]}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True  # an upload whose record cannot be read counts as real, so no cloud model reads it by mistake
    return not (isinstance(record, dict) and record.get("synthetic") is True)


def _kind_caller(rt: Any, sensitivity: str | None, synthetic: bool = False):
    """The model caller for the kind step and the map step, bound to the item's sensitivity and to whether the file was
    sent as invented data, so the model policy keeps a cloud model away from a real file. A file read before it is
    saved carries no mark yet and counts as real. None when no model is configured."""
    orchestrator = getattr(rt, "orchestrator", None)
    backend = getattr(orchestrator, "backend", None)
    if backend is None:
        return None
    from services.context.llm import make_caller
    return make_caller(backend, app_env=getattr(orchestrator, "app_env", "development"), trace_id=f"upload-{uuid.uuid4().hex[:8]}",
                       sensitivities={sensitivity} if sensitivity else set(), all_synthetic=bool(synthetic), calls=[])


def add_upload(rt: Any, user: dict, node: str, code: str, kind: str, title: str, filename: str, data: bytes,
               tags: str | list[str] | None = None, version: str | None = None, build_vectors: bool = True,
               graph_id: str | None = None, graph_name: str | None = None, kind_label: str | None = None,
               new_item_title: str | None = None, new_item_area: str | None = None, synthetic: bool = False,
               source_id: str | None = None, replaces: str | None = None, keep_both: bool = False,
               source_url: str | None = None) -> dict[str, Any]:
    """Keep one uploaded file (_keep_upload, one change of the records at a time), then have its extraction made after
    the write lock is released, so that a long file read by the model does not hold up another upload, a removal or a
    drop. An explicit source ID makes retries idempotent and changed content a new revision. ``replaces`` names the kept
    input of the same company this file is a newer version of: it takes the place, the item and the graph of that one.
    ``keep_both`` says that it is a document of its own, also when an input has its name and title. With neither, an
    input of the same item and graph with this name and title is taken as its earlier version. The answer waits for the
    extraction and carries its counts. A failed extraction never undoes the upload."""
    record, out = _keep_upload(rt, user, node, code, kind, title, filename, data, tags, version, build_vectors, graph_id,
                               graph_name, kind_label, new_item_title, new_item_area, synthetic, source_id, replaces,
                               keep_both, source_url)
    if out.get("ingestion", {}).get("outcome") == "UNCHANGED":
        return out
    return {**out, "extraction": extract_record(rt, record["document"]["id"].split(":", 1)[0], record)}


def _with_source_id(node: str, record: dict) -> str:
    """The source id of a kept input. One that was kept before inputs had such an id gets it now."""
    if not record.get("source_id"):
        source_id, number = f"auto:{record['document']['id']}", record.get("revision_number") or 1
        record.update(source_id=source_id, revision_number=number, ingestion={
            "outcome": record.get("ingestion", {}).get("outcome", "INDEXED"), "source_id": source_id, "revision_number": number})
        _write_atomic(_folder(node) / f"{record['document']['id'].split(':', 1)[1]}.json", record)
    return record["source_id"]


@_one_at_a_time
def _keep_upload(rt: Any, user: dict, node: str, code: str, kind: str, title: str, filename: str, data: bytes,
                 tags: str | list[str] | None, version: str | None, build_vectors: bool, graph_id: str | None,
                 graph_name: str | None, kind_label: str | None, new_item_title: str | None, new_item_area: str | None,
                 synthetic: bool, source_id: str | None, replaces: str | None = None, keep_both: bool = False,
                 source_url: str | None = None) -> tuple[dict, dict[str, Any]]:
    """Keep one uploaded file as a document of ``node``'s item ``code`` in a context graph, and rebuild the pack of its
    domain. Without a code and a new item the upload is by topic: the file goes under the item of this company's files in
    the topic, and one whose earlier version is in the topic under another item stays under that item. Returns the record
    without the body, with the rebuild counts. Raises UploadRefused with the reason when
    nothing was kept. A supplied or automatically matched ``source_id`` is stable within a node and catalogue item:
    unchanged bytes and metadata are a no-op, metadata-only changes update in place, and changed text creates a revision. ``synthetic`` says
    the file is invented data. The record keeps it, and a file sent without it is real (the real data plan, step 1)."""
    if node not in node_ids():
        raise UploadRefused(NO_COMPANY)
    if replaces:
        owner = replaces.split(":", 1)[0]
        if owner != node and owner in node_ids():
            raise UploadRefused(f"The earlier version belongs to {company_label(owner)}. A file of {company_label(node)} does not take its place.")
        earlier = record_of(node, replaces) if owner == node else None
        if earlier is None or earlier.get("status") != "accepted":
            raise UploadRefused("The earlier version is not there any more. Choose the file again.")
        code, source_id = earlier["document"]["datapoint"].split(":", 1)[1], _with_source_id(node, earlier)
        graph_id, graph_name, new_item_title = graph_ref(earlier)["id"], None, None
        newest = _latest_source_revision(node, code, source_id)
        if newest and newest["document"]["id"] != replaces and newest["upload"].get("sha256") != hashlib.sha256(data).hexdigest():
            raise UploadRefused("Another file took the place of the earlier version in the meantime. Choose the file again.")
    source_id = (source_id or "").strip() or None
    if source_id and (len(source_id) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in source_id)):
        raise UploadRefused("A source ID must be at most 200 characters and contain no control characters.")
    if kind not in KINDS and kind != AUTO_KIND:
        raise UploadRefused(f"{kind} is not a document kind. Kinds: {', '.join(KINDS)}, or {AUTO_KIND} to detect it.")
    kind_label = " ".join((kind_label or "").split())
    if kind == "other" and not 2 <= len(kind_label) <= KIND_LABEL_MAX:
        raise UploadRefused(f"Name the kind of the document, in 2 to {KIND_LABEL_MAX} characters.")
    new_item = bool(" ".join((new_item_title or "").split()))
    items = items_for_files(node)
    by_topic = not new_item and not code
    if not new_item and not by_topic:
        if code not in items:
            raise UploadRefused(f"{node} has no catalogue item {code}.")
        if items[code]["ceiling"] == "LIVE":
            raise UploadRefused(f"{code} is a live item, answered from the company's own system. A document is not kept under it.")
    explicit_version = (version or "").strip() or None
    if explicit_version and not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", explicit_version):
        raise UploadRefused("The version is written as YYYY-MM or YYYY-MM-DD.")
    raw_sha256 = hashlib.sha256(data).hexdigest()
    from services import upload_suggest
    text, fmt = extract_text(filename, data)
    resolved_title = " ".join((title or "").split()) or upload_suggest.title_of(filename, text, fmt)
    resolved_title = resolved_title[:200]
    graph = _graph_for(graph_id, graph_name, resolved_title, join=by_topic)
    text_sha256 = normalized_text_sha256(text)
    if by_topic:
        code = "G-01" if is_shared(node) else ""
    elif not new_item and packgen.added_items_of(node).get(code, {}).get("topic") not in (None, graph["id"]):
        raise UploadRefused(f"{code} holds the files of one topic. Choose that topic, or another catalogue item.")

    # the input of this graph the file is a newer copy of: by its source ID, or else by its bytes, its text or its name
    match = None
    for candidate in [] if new_item else packgen.contributions_of(node, "accepted"):
        doc, upload = candidate.get("document", {}), candidate.get("upload", {})
        if graph_ref(candidate).get("id") != graph["id"] or (not by_topic and doc.get("datapoint") != f"{node}:{code}"):
            continue  # an input belongs to one graph: the same file for another graph is a document of that graph
        if source_id:
            found = candidate.get("source_id") == source_id
        else:
            found = (upload.get("sha256") == raw_sha256 or upload.get("text_sha256") == text_sha256
                     or (not upload.get("text_sha256") and normalized_text_sha256(doc.get("body") or "") == text_sha256)
                     or (not keep_both and upload.get("file") == Path(filename).name
                         and str(doc.get("title", "")).casefold() == resolved_title.casefold()))
        if found:
            match = candidate
            break

    pending: tuple[Path, dict] | None = None  # an item file to write with the record, so that a refusal leaves no item behind
    created = False
    if by_topic and match:
        code = match["document"]["datapoint"].split(":", 1)[1]
    elif by_topic and not code:
        code = topic_item_of(node, graph["id"]) or ""
    if by_topic and not code:
        code, dp, path, item = _new_topic_item(node, graph, user, synthetic)
        pending, created = (path, item), True
    elif new_item:
        code, dp, path, item = _new_item(node, str(new_item_title), str(new_item_area or ""), user, synthetic)
        pending, created = (path, item), True
    else:
        dp = datapoints_of(node)[code]
        item = packgen.added_items_of(node).get(code, {})
        if (item.get("topic") == graph["id"] and item.get("audience") != "company"
                and not any(r["document"]["datapoint"] == f"{node}:{code}" for r in packgen.contributions_of(node, "accepted"))):
            # the company took all its files out of the topic: what it shared then does not open what it adds now
            pending = (packgen.DATA / node / packgen.ADDED_ITEMS / f"{code}.json", {**item, "audience": "company"})
    detected = None
    if kind == AUTO_KIND:
        from services import upload_kind
        detected = upload_kind.detect(resolved_title, Path(filename).name, text, KINDS, fmt=fmt, call_model=_kind_caller(rt, dp.get("sensitivity"), synthetic))
        kind, kind_label = detected["kind"], detected["label"]
    if match and not source_id:
        source_id = _with_source_id(node, match)
    source_revision = _latest_source_revision(node, code, source_id) if source_id and not new_item else None

    provided_tags = _tags(tags)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if source_revision:
        existing_doc = source_revision["document"]
        stored_tags = existing_doc.get("tags", [])
        metadata_changed = (
            existing_doc.get("title") != resolved_title
            or existing_doc.get("kind") != kind
            or (bool(provided_tags) and provided_tags != stored_tags)
            or (explicit_version is not None and explicit_version != existing_doc.get("version"))
        )
        if source_revision.get("upload", {}).get("sha256") == raw_sha256 and not metadata_changed:
            unchanged = public(source_revision, node)
            unchanged["ingestion"] = {
                "outcome": "UNCHANGED",
                "source_id": source_id,
                "revision_number": source_revision.get("revision_number", 1),
            }
            return source_revision, unchanged
        same_text = source_revision.get("upload", {}).get("text_sha256") == text_sha256
        if not source_revision.get("upload", {}).get("text_sha256"):
            same_text = normalized_text_sha256(existing_doc.get("body") or "") == text_sha256
        if same_text:
            updated = json.loads(json.dumps(source_revision))
            doc = updated["document"]
            doc["title"] = resolved_title
            doc["kind"] = kind
            if provided_tags:
                doc["tags"] = provided_tags
            if explicit_version is not None:
                doc["version"] = explicit_version
            if kind == "other":
                doc["kind_label"] = kind_label
            else:
                doc.pop("kind_label", None)
            matches = concepts_in(rt, doc.get("body") or "", doc.get("tags", []))
            doc.pop("concepts", None)
            if matches:
                doc["concepts"] = list(matches)
            doc.pop("topics", None)
            matched_topics = topics_in(rt, node, dp["domain"], doc.get("body") or "", doc.get("tags", []))
            if matched_topics:
                doc["topics"] = matched_topics
            updated["concept_matches"] = matches
            updated["upload"].update({
                "file": Path(filename).name,
                "format": fmt,
                "chars": len(text),
                "sha256": raw_sha256,
                "text_sha256": text_sha256,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **({"source_url": source_url} if source_url else {}),
            })
            updated["ingestion"] = {
                "outcome": "METADATA_UPDATED",
                "source_id": source_id,
                "revision_number": updated.get("revision_number", 1),
            }
            path = _folder(node) / f"{doc['id'].split(':', 1)[1]}.json"
            previous = path.read_bytes()
            _write_atomic(path, updated)
            try:
                built = packgen.rebuild_domain_pack(node, dp["domain"], build_vectors=build_vectors)
            except Exception:
                _write_raw_atomic(path, previous)
                packgen.rebuild_domain_pack(node, dp["domain"], build_vectors=False)
                raise
            return updated, {**public(updated, node), "rebuild": built}

    source_id = source_id or f"auto:{_next_id(node, code)}"
    revision_number = _next_revision_number(node, code, source_id)
    doc_id = _next_id(node, code)
    version = explicit_version or today
    document: dict[str, Any] = {"id": doc_id, "datapoint": f"{node}:{code}", "title": resolved_title, "kind": kind, "version": version,
                                "tags": provided_tags, "summary": summary_of(text), "body": text}
    if source_revision:
        document["supersedes"] = source_revision["document"]["id"]
    if kind == "other":
        document["kind_label"] = kind_label
    matches = concepts_in(rt, text, document["tags"])
    if not document["tags"]:
        document["tags"] = upload_suggest.tags_for(rt, resolved_title, data, text, fmt, matches)
    if matches:
        document["concepts"] = list(matches)
    matched_topics = topics_in(rt, node, dp["domain"], text, document["tags"])
    if matched_topics:
        document["topics"] = matched_topics
    ingestion = {"outcome": "NEW_REVISION" if revision_number > 1 else "INDEXED",
                 "source_id": source_id, "revision_number": revision_number}
    record = {"status": "accepted", "synthetic": bool(synthetic), "context_graph": graph, "document": document, "concept_matches": matches,
              "source_id": source_id, "revision_number": revision_number, "ingestion": ingestion,
              **({"kind_detected": {"by": detected["by"], "reason": detected["reason"]}} if detected else {}),
              "upload": {"file": Path(filename).name, "format": fmt, "chars": len(text), "sha256": raw_sha256, "text_sha256": text_sha256,
                         **({"source_url": source_url} if source_url else {}),
                         "by_role": "Mesh admin", "by_company": str(user.get("company", "")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    path = _folder(node) / f"{doc_id.split(':', 1)[1]}.json"
    item_before = pending[0].read_bytes() if pending and pending[0].is_file() else None
    try:
        if pending:
            _write_atomic(*pending)
        _write_atomic(path, record)
        built = packgen.rebuild_domain_pack(node, dp["domain"], build_vectors=build_vectors)
    except Exception as exc:
        path.unlink(missing_ok=True)
        if pending and item_before is None:
            pending[0].unlink(missing_ok=True)
        elif pending:
            _write_raw_atomic(pending[0], item_before)
        _rebuild_without(node, dp["domain"], doc_id)
        if isinstance(exc, PackCheckFailed):
            raise UploadRefused(str(exc).removeprefix("Pack validation failed: ")) from exc
        raise
    return record, {**public(record, node), "rebuild": built, **({"new_item": {"code": code, "title": dp["title"], "domain": dp["domain"]}} if created else {})}


def _rebuild_without(node: str, domain: str, doc_id: str) -> None:
    """After a failed upload whose record is gone: its index rows are deleted and the pack is built again without it,
    so that no document stays in the pack or the index without a record. The vectors are left to the next successful
    build, which drops any chunk that is no longer wanted."""
    try:
        connection = sqlite3.connect(packgen.DATA / node / "index.db")
        try:
            connection.execute("DELETE FROM idx WHERE doc_id = ? OR doc_id LIKE ?", (doc_id, doc_id + "#%"))
            connection.commit()
        finally:
            connection.close()
        packgen.rebuild_domain_pack(node, domain, build_vectors=False)
    except Exception:  # noqa: BLE001 - the error of the upload itself is the one reported
        pass


def suggest(rt: Any, filename: str, data: bytes, node: str | None = None, code: str | None = None) -> dict[str, Any]:
    """What the Add input form fills in from a file before the upload. Nothing is kept.

    Code proposes: the title, candidate concepts by words (full names and other names of the vocabulary) and by
    meaning (the vocabulary vectors), and the closest context graphs. One model call names the kind, confirms which
    candidates are main topics and picks a candidate graph or a new one, and code accepts only listed concepts and
    listed graphs. When the model may not see the item's sensitivity, is not configured or gives no usable reply, the
    code result stands: the kind by word rules, the strong word matches as concepts, the graph sharing 2 of them."""
    from services import upload_kind, upload_suggest as us, upload_versions
    text, fmt = extract_text(filename, data)
    name = Path(filename).name
    title = us.title_of(filename, text, fmt)
    words = us.ordered_concepts(rt, text, concepts_in(rt, text))
    meaning = us.meaning_candidates(rt, text)
    label = lambda cid: str(rt.mesh.graph.nodes[cid].get("label") or cid) if cid in rt.mesh.graph else cid  # noqa: E731
    candidates = [{"id": c["id"], "label": c["label"], "strong": True, "found_by": "full name or a name of two or more words"} for c in words if c["strong"]]
    seen = {c["id"] for c in candidates}
    candidates += [{"id": cid, "label": label(cid), "strong": False, "found_by": f"meaning {score:.2f}"} for cid, score in meaning.items() if cid not in seen]
    seen |= set(meaning)
    candidates += [{"id": c["id"], "label": c["label"], "strong": False, "found_by": "one common word only"} for c in words if c["id"] not in seen]
    candidates = candidates[: us.MAX_CANDIDATES]
    records = _all_records()
    graphs = us.graph_candidates({c["id"] for c in candidates if c["strong"] or c["found_by"].startswith("meaning")}, title, summary_of(text), records, graph_ref)
    dp = datapoints_of(node).get(code or "", {}) if node in node_ids() else {}
    # an item that is not in the catalogue, a new one or none chosen yet, is read under the rule of a new item
    call = _kind_caller(rt, dp.get("sensitivity") or NEW_ITEM_RULE["sensitivity"])
    key = hashlib.sha256(data).hexdigest() + "|" + ",".join(c["id"] for c in candidates) + "|" + ",".join(g["id"] for g in graphs)
    model = us.confirm(call, name, title, text, candidates, graphs, KINDS, label, key)
    strong = [c["id"] for c in candidates if c["strong"]]
    if model:
        confirmed = model["concepts"]
        kind = {"kind": model["kind"], "label": model["label"], "by": "model", "reason": model["reason"]}
        if model["graph"] == "new":
            graph = us.graph_for(set(), model["new_graph_name"] or title, records, graph_ref)  # a new graph, unless one of that name exists
        else:
            g = next(g for g in graphs if g["id"] == model["graph"])
            graph = {"mode": "append", "id": g["id"], "name": g["name"], "shared": sorted(g["concepts"] & set(confirmed)), "reason": model["reason"]}
    else:
        confirmed = strong
        kind = upload_kind.by_rules(title, name, text, fmt)
        graph = us.graph_for(set(strong), title, records, graph_ref)
    order = {c["id"]: i for i, c in enumerate(candidates)}
    confirmed = sorted(set(confirmed), key=lambda c: order.get(c, 99))
    concepts = [{"id": c, "label": label(c)} for c in confirmed]
    earlier: dict[str, dict] = {}  # the closest kept input of each company. The form asks about the one of the company chosen in it
    for found in upload_versions.earlier_versions(name, title, hashlib.sha256(data).hexdigest(), normalized_text_sha256(text), graph["id"]):
        earlier.setdefault(found["node_id"], found)
    tags = [packgen._tag(c["label"]) for c in concepts][: us.MAX_TAGS] or us.fallback_tags(title, text, fmt, headings_of(data, fmt))
    return {"title": title, "tags": tags, "kind": kind, "concepts": concepts,
            "graph": graph, "decided_by": "model" if model else "code", "candidates": candidates,
            "graph_candidates": [{"id": g["id"], "name": g["name"], "closeness": g["closeness"]} for g in graphs], "format": fmt, "chars": len(text),
            "earlier": earlier}


def company_label(node: str | None) -> str:
    """The name of a company as the screens print it. An id that is no node is printed as it is."""
    return registered_node(node).display if node in node_ids() else str(node or "")


def public(record: dict, node: str) -> dict[str, Any]:
    """The record as the screens show it: everything but the body text, plus the company name and the context graph."""
    doc = {k: v for k, v in record["document"].items() if k != "body"}
    return {"node_id": node, "company": registered_node(node).display, "status": record["status"], "synthetic": record.get("synthetic") is True,
            "context_graph": graph_ref(record),
            **({"source_id": record["source_id"], "revision_number": record["revision_number"]} if record.get("source_id") else {}),
            **({"ingestion": record["ingestion"]} if record.get("ingestion") else {}),
            "document": doc, "upload": {**record["upload"], "by_company_name": company_label(record["upload"].get("by_company"))}, "concept_matches": record.get("concept_matches", {}),
            **({"kind_detected": record["kind_detected"]} if record.get("kind_detected") else {}),
            "extraction": graph_extract.summary(graph_extract.read(record["document"]["id"])),
            "sharing": {"ceiling": None, "never_leave": False, "shared": is_shared(node)}}


def list_uploads(rt: Any, company: str, roles: list[str]) -> list[dict[str, Any]]:
    """Every upload a person may see: all of them for a mesh admin, the own company's and the shared node's for anyone
    else. Each says whether its document is in the central graph now and which sharing rule its item applies."""
    out = []
    g = rt.mesh.graph
    for node in node_ids():
        shared = is_shared(node)
        if "mesh_admin" not in roles and node != company and not shared:
            continue
        items = datapoints_of(node)
        topic_items = {code: item["topic"] for code, item in packgen.added_items_of(node).items() if item.get("topic")}
        for status in ("accepted", "removed"):
            for record in packgen.contributions_of(node, status):
                if record.get("cleared"):  # the removed records of a graph taken off the list: kept on disk, not shown
                    continue
                item = public(record, node)
                item["removed"] = record.get("removed")
                code = record["document"]["datapoint"].split(":", 1)[1]
                dp = items.get(code, {})
                item["sharing"] = {"ceiling": dp.get("ceiling"), "never_leave": bool(dp.get("never_leave")), "item_title": dp.get("title"), "shared": shared,
                                   # only where the sharing is set by topic: the page shows its button for these
                                   **({"audience": dp["audience"]} if dp.get("audience") and topic_items.get(code) == item["context_graph"]["id"] else {})}
                item["in_graph"] = record["document"]["id"] in g and not g.nodes[record["document"]["id"]].get("retired")
                out.append(item)
    out.sort(key=lambda r: r["upload"]["at"], reverse=True)
    return out


def _around(rt: Any, doc_id: str, company: str, roles: list[str]) -> set[str]:
    """The document, its item and company, and every entity one link away that the caller may see."""
    g = rt.mesh.graph
    keep = {doc_id}
    for a, b, d in list(g.out_edges(doc_id, data=True)) + list(g.in_edges(doc_id, data=True)):
        other = b if a == doc_id else a
        if d["status"] != "retired" and not g.nodes[other].get("retired") and rt.mesh.shown_to(other, company, roles):
            keep.add(other)
    datapoint = g.nodes[doc_id].get("datapoint")
    if datapoint in g:
        keep.add(datapoint)
        sub = g.nodes[datapoint].get("subsidiary")
        if sub and f"org:{sub}" in g:
            keep.add(f"org:{sub}")
    return keep


def _view(rt: Any, keep: set[str]) -> dict[str, Any]:
    g = rt.mesh.graph
    nodes = [{"id": n, "type": g.nodes[n].get("type"), "label": g.nodes[n].get("label") or n, "subsidiary": g.nodes[n].get("subsidiary")} for n in sorted(keep)]
    edges = [{"id": d["id"], "type": d["type"], "source": a, "target": b, "status": d["status"]}
             for a, b, d in g.edges(data=True) if a in keep and b in keep and d["status"] != "retired"]
    counts: dict[str, int] = {}
    for n in nodes:
        counts[n["type"]] = counts.get(n["type"], 0) + 1
    return {"nodes": nodes, "edges": edges, "counts": counts}


def _visible(rt: Any, doc_id: str, company: str, roles: list[str]) -> bool:
    g = rt.mesh.graph
    return doc_id in g and not g.nodes[doc_id].get("retired") and rt.mesh.shown_to(doc_id, company, roles)


def graph_of(rt: Any, doc_id: str, company: str, roles: list[str]) -> dict[str, Any]:
    """The part of the central graph around one uploaded document."""
    if not _visible(rt, doc_id, company, roles):
        raise KeyError(doc_id)
    return {**_view(rt, _around(rt, doc_id, company, roles)), "centre": doc_id}


def context_graph_view(rt: Any, graph_id: str, company: str, roles: list[str]) -> dict[str, Any]:
    """One context graph: every input in it that the caller may see, with the items, the companies and the entities one
    link away from any of them, and the links among all of these. A concept two inputs share appears once."""
    records = [(node, r) for node, r in _all_records() if graph_ref(r)["id"] == graph_id]
    if not records:
        raise KeyError(graph_id)
    documents = [r["document"]["id"] for _, r in records if _visible(rt, r["document"]["id"], company, roles)]
    if not documents:
        raise KeyError(graph_id)
    keep: set[str] = set()
    for doc_id in documents:
        keep |= _around(rt, doc_id, company, roles)
    shown = [(node, r) for node, r in records if r["document"]["id"] in documents]
    base = _view(rt, keep)
    # a similarity the job calculated between two topics and nobody approved says nothing the inputs state: not drawn here
    base["edges"] = [e for e in base["edges"] if not (e["type"] == "SIMILAR_TO" and e["status"] != "approved")]
    view = _with_topic_links(rt, _with_extractions(rt, base, shown, company, roles), shown)
    from services import graph_describe
    return {"id": graph_id, "name": graph_ref(records[0][1])["name"], "documents": documents, **view,
            "description": graph_describe.of(rt, graph_id, shown, len(shown) == len(records), company, roles),
            "review": inputs_to_review(shown), "quality": graph_quality(shown, view)}


def _with_extractions(rt: Any, view: dict[str, Any], records: list[tuple[str, dict]], company: str, roles: list[str]) -> dict[str, Any]:
    """The view with the entities and the links taken from the text of each input the person may read. A link carries
    the relation its sentence states (graph_extract.named) and the status the rule or a person gave it
    (graph_extract.effective). A link a person rejected is left out. A link the model's check set aside is not drawn and
    is listed in "set_aside", so a person can still approve it. A link whose end the view does not show is left out. A
    proposed link carries its priority (graph_extract.priority): only a high one waits for a person."""
    ids = {n["id"] for n in view["nodes"]}
    view.setdefault("set_aside", [])
    for node, record in records:
        data = graph_extract.read(record["document"]["id"])
        if not data or not sharing.may_read_text(node, record, company, roles):
            continue
        entities = {e["id"]: e for e in data.get("entities", [])}
        for link in data.get("links", []):
            link = graph_extract.effective(graph_extract.named(rt, link))
            ends = (link["source"], link["target"])
            if link["status"] == "rejected" and link.get("settled_by") == "model":
                g = rt.mesh.graph  # a topic taken off the document is no longer in the view: its name comes from the graph
                name = lambda x: entities[x]["name"] if x in entities else str(g.nodes[x].get("label") or x) if x in g else x  # noqa: E731
                view["set_aside"].append({"id": link["id"], "type": link["type"], "source": link["source"], "target": link["target"], "status": "rejected",
                                          "source_label": name(link["source"]), "target_label": name(link["target"]), "evidence": link["evidence"],
                                          "by": link["by"], "document": record["document"]["id"], "settled_by": "model", "reason": (link.get("check") or {}).get("reason", ""),
                                          "why": "not_needed" if link.get("settled_reason") == "not_needed" else "not_supported"})
                continue
            if link["status"] == "rejected" or not all(x in ids or x in entities for x in ends):
                continue
            for end in ends:
                if end not in ids:
                    e = entities[end]
                    kind = graph_extract.entity_type(e["type"])  # also for an entity kept before the reserved types were renamed
                    name = (graph_extract.statement_name(e["sentence"]) if e.get("sentence") and e.get("by") != "model" else None) or e["name"]  # a statement named the way code names it now
                    view["nodes"].append({"id": end, "type": kind, "label": name, "subsidiary": node})
                    view["counts"][kind] = view["counts"].get(kind, 0) + 1
                    ids.add(end)
            view["edges"].append({"id": link["id"], "type": link["type"], "source": link["source"], "target": link["target"], "status": link["status"],
                                  "evidence": link["evidence"], "by": link["by"], "document": record["document"]["id"],
                                  **({"sentences": link["sentences"]} if link.get("sentences") else {}),
                                  **({"settled_by": link["settled_by"], "settled_reason": link["settled_reason"]} if link.get("settled_by") else {}),
                                  **({"check_reason": link["check"]["reason"]} if link.get("check") and link["check"].get("reason") else {})})
        # every thing the model took from this input is linked from it, so that no thing hangs apart from the file it
        # came from, and a thing two inputs name shows both of them
        made = {(e["source"], e["target"]) for e in view["edges"]}
        doc = record["document"]["id"]
        for eid, e in entities.items():
            if eid in ids and e.get("by") == "model" and e.get("type") not in ("Decision", "Action", "Risk") and (doc, eid) not in made and doc in ids:
                view["edges"].append({"id": f"n-{hashlib.sha256(f'{doc}|{eid}'.encode()).hexdigest()[:10]}", "type": "MENTIONS", "source": doc, "target": eid, "status": "approved"})
                made.add((doc, eid))
    types = {n["id"]: n["type"] for n in view["nodes"]}
    for e in view["edges"]:
        if e.get("status") == "proposed" and e.get("by") in ("code", "model"):
            e["priority"] = graph_extract.priority(e, types)
    return view


TOPICS_SHARED_AT = 3  # concepts two inputs both name, from which the two are linked as sharing topics
TOPIC_LINKS_EACH = 2  # the closest inputs each input is linked to


def _with_topic_links(rt: Any, view: dict[str, Any], records: list[tuple[str, dict]]) -> dict[str, Any]:
    """The view with a SHARES_TOPICS_WITH link between two inputs of the graph that name TOPICS_SHARED_AT concepts or
    more in common, for each input the TOPIC_LINKS_EACH inputs it shares most with. The link is calculated each time
    the graph is read and names the shared concepts as its evidence. Nothing is kept."""
    g = rt.mesh.graph
    ids = {n["id"] for n in view["nodes"]}
    docs = [(r["document"]["id"], set(r["document"].get("concepts") or []) & ids) for _, r in records if r["document"]["id"] in ids]
    if len(docs) >= 4:  # a topic most inputs name says nothing about which two of them belong together
        common = Counter(c for _, cs in docs for c in cs)
        docs = [(d, {c for c in cs if common[c] <= len(docs) // 2}) for d, cs in docs]
    pairs: dict[tuple[str, str], set[str]] = {}
    for a, ca in docs:
        near = sorted(((len(ca & cb), b, ca & cb) for b, cb in docs if b != a and len(ca & cb) >= TOPICS_SHARED_AT), key=lambda x: (-x[0], x[1]))
        for _, b, shared in near[:TOPIC_LINKS_EACH]:
            pairs[tuple(sorted((a, b)))] = shared
    for (a, b), shared in sorted(pairs.items()):
        labels = sorted(str(g.nodes[c].get("label") or c) for c in shared if c in g)
        view["edges"].append({"id": f"t-{hashlib.sha256(f'{a}|{b}'.encode()).hexdigest()[:10]}", "type": "SHARES_TOPICS_WITH", "source": a, "target": b,
                              "status": "approved", "by": "calculated", "evidence": f"Both name {len(labels)} topics: {', '.join(labels[:6])}{' and more' if len(labels) > 6 else ''}"})
    return view


def inputs_to_review(records: list[tuple[str, dict]]) -> list[dict[str, str]]:
    """The inputs a person should look at because they do not match the rest of the graph: an input that names no known
    topic, or one that shares no topic with the other inputs. Only for a graph of two inputs or more, and not for an
    input a person already kept (keep_input)."""
    docs = [r for _, r in records]
    if len(docs) < 2:
        return []
    out = []
    for r in docs:
        if r.get("fit", {}).get("kept"):
            continue
        own = set(r["document"].get("concepts") or [])
        others = {c for o in docs if o is not r for c in o["document"].get("concepts") or []}
        if not own:
            out.append({"document": r["document"]["id"], "reason": "It names no known topic, so nothing shows that it belongs to this graph."})
        elif not own & others:
            out.append({"document": r["document"]["id"], "reason": "It shares no topic with the other inputs of this graph."})
    return out


@_one_at_a_time
def keep_input(node: str, doc_id: str, user: dict) -> dict[str, Any]:
    """A person says that an input belongs to its graph, so it is no longer listed for review. KeyError when the node
    keeps no such input."""
    record = record_of(node, doc_id)
    if record is None or record.get("status") != "accepted":
        raise KeyError(doc_id)
    record["fit"] = {"kept": True, "by_company": str(user.get("company", "")), "by_role": "Mesh admin" if "mesh_admin" in (user.get("roles") or []) else "User",
                     "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _write_atomic(_folder(node) / f"{doc_id.split(':', 1)[1]}.json", record)
    return {"document": doc_id, "fit": record["fit"]}


SENSITIVITY_ORDER = ("Public", "Internal", "Confidential", "Restricted")


def as_graph_record(rt: Any, graph_id: str, company: str, roles: list[str]) -> dict[str, Any]:
    """An uploaded context graph in the shape of an ingested one (services.context_graph_ingest), made from what the
    person may see, so that the same graph API reads and queries both kinds. Nothing is kept. The sensitivity is the
    highest among the catalogue items of its inputs, and it counts as invented only when every input is marked so, which
    is what the model policy reads before a written answer. KeyError as for context_graph_view."""
    view = context_graph_view(rt, graph_id, company, roles)
    records = [(d.split(":", 1)[0], r) for d in view["documents"] if (r := record_of(d.split(":", 1)[0], d))]
    levels = [datapoints_of(node).get(r["document"]["datapoint"].split(":", 1)[1], {}).get("sensitivity") or "Restricted" for node, r in records]
    by_doc = {r["document"]["id"]: r for _, r in records}
    nodes = []
    for n in view["nodes"]:
        doc = by_doc.get(n["id"], {}).get("document")
        props = {"kind": doc.get("kind_label") or doc.get("kind"), "tags": list(doc.get("tags") or [])} if doc else {}
        nodes.append({"id": n["id"], "type": n["type"], "name": n["label"], "aliases": [], "properties": {k: v for k, v in props.items() if v}})
    edges = [{"id": e["id"], "type": e["type"], "source": e["source"], "target": e["target"],
              "properties": {k: e[k] for k in ("status", "evidence") if e.get(k)}} for e in view["edges"]]
    nodes_of = sorted({node for node, _ in records})
    first = min((r["upload"] for _, r in records), key=lambda u: u["at"])
    return {"id": graph_id, "name": view["name"], "company": nodes_of[0] if len(nodes_of) == 1 else "others", "description": view["description"]["text"],
            "sensitivity": max(levels, key=lambda x: SENSITIVITY_ORDER.index(x) if x in SENSITIVITY_ORDER else len(SENSITIVITY_ORDER)) if levels else "Restricted",
            "sharing": "company", "synthetic": bool(records) and all(r.get("synthetic") is True for _, r in records),
            "nodes": nodes, "edges": edges, "created": {"at": first["at"], "by_company": first.get("by_company", "")}, "updated": None,
            "uploaded": True, "inputs": len(records),
            # the text of the inputs the caller may read, for the passages of an answer. Never part of the JSON of the graph
            "_texts": [{"doc": r["document"]["id"], "title": r["document"]["title"], "text": r["document"].get("body") or ""}
                       for node, r in records if sharing.may_read_text(node, r, company, roles) and r["document"].get("body")]}


NEAR_COPY = 0.85  # the share of words two inputs have in common above which one is taken as a copy of the other


def graph_quality(records: list[tuple[str, dict]], view: dict[str, Any]) -> list[dict[str, str]]:
    """Points to look at in a context graph made by Upload input, from the inputs the person sees: an input linked to no
    known concept, two inputs with the same file or nearly the same text, an input that shares no concept with the
    others, and the links taken from the text that wait for review. One "ok" line when there is none."""
    docs = [r for _, r in records]
    title = lambda r: f'"{r["document"]["title"]}"'  # noqa: E731
    notes: list[dict[str, str]] = []
    bare = [title(r) for r in docs if not r["document"].get("concepts")]
    if bare:
        notes.append({"level": "warn", "text": f"{len(bare)} {'input links' if len(bare) == 1 else 'inputs link'} to no known concept, so nothing joins {'it' if len(bare) == 1 else 'them'} to the rest of the mesh: {', '.join(bare)}"})
    words = [(r, set(norm_tokens(r["document"].get("body") or ""))) for r in docs]
    for i, (a, wa) in enumerate(words):
        for b, wb in words[i + 1:]:
            if a["upload"].get("sha256") and a["upload"].get("sha256") == b["upload"].get("sha256"):
                notes.append({"level": "warn", "text": f"{title(a)} and {title(b)} are the same file"})
            elif len(wa) >= 20 and len(wb) >= 20 and len(wa & wb) / len(wa | wb) >= NEAR_COPY:
                notes.append({"level": "warn", "text": f"{title(a)} and {title(b)} have nearly the same text"})
    if len(docs) >= 2:
        alone = [title(r) for r in docs if r["document"].get("concepts") and not r.get("fit", {}).get("kept")
                 and not set(r["document"]["concepts"]) & {c for o in docs if o is not r for c in o["document"].get("concepts") or []}]
        if alone:
            notes.append({"level": "warn", "text": f"{'Does' if len(alone) == 1 else 'Do'} not match the rest of the graph and {'waits' if len(alone) == 1 else 'wait'} for a person to keep or remove {'it' if len(alone) == 1 else 'them'}: {', '.join(alone)}"})
    waiting = sum(1 for e in view["edges"] if e.get("status") == "proposed" and e.get("priority") == "high")
    if waiting:
        notes.append({"level": "note", "text": f"{waiting} {'link' if waiting == 1 else 'links'} found in the text {'waits' if waiting == 1 else 'wait'} for review"})
    unsure = sum(1 for e in view["edges"] if e.get("status") == "proposed" and e.get("priority") == "low")
    if unsure:
        notes.append({"level": "note", "text": f"{unsure} {'link' if unsure == 1 else 'links'} of low priority {'is' if unsure == 1 else 'are'} kept as proposed without asking anyone"})
    return notes or [{"level": "ok", "text": "Every input links to a known concept, and no input repeats another"}]


def pack_documents(records: list[dict], company: str, roles: list[str]) -> list[dict[str, Any]]:
    """The documents of the records as a knowledge pack may carry them to this person: what
    services/sharing.py says is open to them, the whole text, the summary or the title alone."""
    out = []
    for record in records:
        doc = dict(record["document"])
        level = sharing.level_of(doc["id"].split(":", 1)[0], record, company, roles)
        if level != "RAG":
            doc.pop("body", None)
        if level == "MD":
            doc.pop("summary", None)
        out.append(doc)
    return out


def export(view: dict[str, Any], fmt: str, documents: list[dict] | None = None) -> tuple[str, str, str]:
    """The graph part in one of the formats: (content, media type, file extension). The pack format carries
    ``documents``, the output of pack_documents."""
    if fmt == "json":
        return json.dumps({"nodes": view["nodes"], "edges": view["edges"]}, indent=2, ensure_ascii=False), "application/json", "json"
    if fmt == "csv":
        lines = ["kind,id,type,label,subsidiary,source,target,status"]
        for n in view["nodes"]:
            lines.append(",".join(_csv(x) for x in ("node", n["id"], n["type"], n["label"], n.get("subsidiary") or "", "", "", "")))
        for e in view["edges"]:
            lines.append(",".join(_csv(x) for x in ("edge", e["id"], e["type"], "", "", e["source"], e["target"], e["status"])))
        return "\n".join(lines) + "\n", "text/csv", "csv"
    if fmt == "graphml":
        from xml.sax.saxutils import escape
        out = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
               '  <key id="type" for="all" attr.name="type" attr.type="string"/>',
               '  <key id="label" for="node" attr.name="label" attr.type="string"/>',
               '  <key id="subsidiary" for="node" attr.name="subsidiary" attr.type="string"/>',
               '  <key id="status" for="edge" attr.name="status" attr.type="string"/>',
               '  <graph id="neuralmesh" edgedefault="directed">']
        for n in view["nodes"]:
            out.append(f'    <node id="{escape(n["id"], {chr(34): "&quot;"})}"><data key="type">{escape(str(n["type"]))}</data>'
                       f'<data key="label">{escape(n["label"])}</data><data key="subsidiary">{escape(n.get("subsidiary") or "")}</data></node>')
        for e in view["edges"]:
            out.append(f'    <edge id="{escape(e["id"], {chr(34): "&quot;"})}" source="{escape(e["source"], {chr(34): "&quot;"})}" '
                       f'target="{escape(e["target"], {chr(34): "&quot;"})}"><data key="type">{escape(e["type"])}</data>'
                       f'<data key="status">{escape(e["status"])}</data></edge>')
        out += ["  </graph>", "</graphml>"]
        return "\n".join(out) + "\n", "application/xml", "graphml"
    if fmt in export_formats.templates():
        return export_formats.render(fmt, view, lambda s: company_label(s) if s else "")
    if fmt == "pack":
        if not documents:
            raise KeyError("pack")
        return json.dumps({**packgen.FORMAT, "documents": documents}, indent=2, ensure_ascii=False), "application/json", "pack.json"
    raise KeyError(fmt)


def file_name(text: str) -> str:
    """A name as a file name: letters, digits and underscores."""
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "graph"


def _csv(value: Any) -> str:
    text = str(value)
    return '"' + text.replace('"', '""') + '"' if any(c in text for c in ',"\n') else text


def record_of(node: str, doc_id: str) -> dict | None:
    for status in ("accepted", "rejected", "removed"):
        for record in packgen.contributions_of(node, status):
            if record["document"]["id"] == doc_id:
                return record
    return None


def _mark_removed(node: str, record: dict, user: dict) -> None:
    """The record stays with status "removed", who removed it and when, so the upload history is complete."""
    record["status"] = "removed"
    record["removed"] = {"by_role": "Mesh admin", "by_company": str(user.get("company", "")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _write_atomic(_folder(node) / f"{record['document']['id'].split(':', 1)[1]}.json", record)


def _write_raw_atomic(path: Path, contents: bytes) -> None:
    tmp = path.with_suffix(".json.rollback.tmp")
    try:
        tmp.write_bytes(contents)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _domain_of_record(node: str, record: dict) -> str | None:
    code = record["document"]["datapoint"].split(":", 1)[1]
    # a pack file that Git set back does not hold the item any more: its rows still have to leave the search index
    return datapoints_of(node).get(code, {}).get("domain") or (packgen.domain_of(code) if code[:1] in packgen.DOMAIN_OF_LETTER else None)


@_one_at_a_time
def remove_upload(node: str, doc_id: str, user: dict, build_vectors: bool = True) -> dict[str, Any]:
    """Take one uploaded document out of the pack, the index and the export. Raises KeyError when there is no such upload."""
    record = record_of(node, doc_id)
    if record is None:
        raise KeyError(doc_id)

    record_path = _folder(node) / f"{doc_id.split(':', 1)[1]}.json"
    folder = _folder(node)
    try:
        snapshots = {record_path: record_path.read_bytes()}
        children = []
        for path in sorted(folder.glob("*.json")):
            raw = path.read_bytes()
            candidate = json.loads(raw)
            if candidate.get("status") == "accepted" and candidate.get("document", {}).get("supersedes") == doc_id:
                snapshots[path] = raw
                children.append((path, candidate))
    except (OSError, ValueError) as exc:
        raise UploadRefused(f"Could not snapshot the upload records for {doc_id}: {exc}") from exc

    domain = _domain_of_record(node, record)
    predecessor = record.get("document", {}).get("supersedes")
    index_path = packgen.DATA / node / "index.db"
    pack_path = packgen.DATA / node / "packs" / domain / "pack.json" if domain else None

    def pack_index_state() -> dict[Path, bytes | None]:
        paths = [index_path, index_path.with_name(index_path.name + "-wal")]
        if pack_path is not None:
            paths.append(pack_path)
        return {path: path.read_bytes() if path.is_file() else None for path in paths}

    try:
        before_state = pack_index_state() if domain else {}
    except OSError as exc:
        raise UploadRefused(f"Could not snapshot {node}'s pack and index before removal: {exc}") from exc
    try:
        for path, child in children:
            if predecessor:
                child["document"]["supersedes"] = predecessor
            else:
                child["document"].pop("supersedes", None)
            _write_atomic(path, child)
        _mark_removed(node, record, user)
        if domain:
            packgen.rebuild_domain_pack(node, domain, build_vectors=build_vectors)
    except Exception as exc:
        rollback_errors = []
        for path, contents in snapshots.items():
            try:
                _write_raw_atomic(path, contents)
            except OSError as rollback_exc:
                rollback_errors.append(f"restore {path.name}: {rollback_exc}")

        state_changed = False
        if domain:
            try:
                state_changed = pack_index_state() != before_state
            except OSError as rollback_exc:
                rollback_errors.append(f"inspect {node}.{domain} state: {rollback_exc}")
                state_changed = True
        if state_changed:
            try:
                packgen.rebuild_domain_pack(node, domain, build_vectors=False)
            except Exception as rollback_exc:
                rollback_errors.append(f"rebuild {node}.{domain}: {rollback_exc}")

        reason = str(exc).removeprefix("Pack validation failed: ") or type(exc).__name__
        if rollback_errors:
            reason += " (rollback issues: " + "; ".join(rollback_errors) + ")"
        raise UploadRefused(reason) from exc
    return public(record, node)


@_one_at_a_time
def drop_graph(graph_id: str, user: dict, build_vectors: bool = True) -> dict[str, Any]:
    """Take every input of a context graph out of the packs, the indexes and the export, with one rebuild per pack. Each
    record stays, marked removed. A pack whose rebuild fails is named in ``failed`` and the other packs are still
    rebuilt. A second drop of the same graph removes nothing more and rebuilds its packs again, which repairs a failed
    one. Raises KeyError when no record carries the graph id."""
    accepted = [(node, r) for node, r in _all_records() if graph_ref(r)["id"] == graph_id]
    removed_before = [(node, r) for node, r in _all_records(("removed",)) if graph_ref(r)["id"] == graph_id]
    if not accepted and not removed_before:
        raise KeyError(graph_id)
    removed = []
    for node, record in accepted:
        _mark_removed(node, record, user)
        removed.append(public(record, node))
    packs = {(node, domain) for node, record in accepted + removed_before if (domain := _domain_of_record(node, record))}
    rebuilt, failed = [], {}
    for node, domain in sorted(packs):
        try:
            packgen.rebuild_domain_pack(node, domain, build_vectors=build_vectors)
            rebuilt.append(f"{node}.{domain}")
        except Exception as exc:  # noqa: BLE001 - the other packs are still rebuilt, and the failure is reported
            failed[f"{node}.{domain}"] = str(exc).removeprefix("Pack validation failed: ") or type(exc).__name__
    return {"graph": graph_ref((accepted or removed_before)[0][1]), "removed": removed, "rebuilt": rebuilt, "failed": failed}


@_one_at_a_time
def clear_graph(graph_id: str, user: dict) -> dict[str, Any]:
    """Take a context graph with no input left off the list. Its removed records stay on disk, marked cleared with who
    and when, and are no longer listed. KeyError when no record carries the id, ValueError while an input is still in
    the graph (drop the graph first)."""
    removed = [(node, r) for node, r in _all_records(("removed",)) if graph_ref(r)["id"] == graph_id and not r.get("cleared")]
    if any(graph_ref(r)["id"] == graph_id for _, r in _all_records()):
        raise ValueError("The graph still has inputs. Drop the graph first.")
    if not removed:
        raise KeyError(graph_id)
    stamp = {"by_role": "Mesh admin", "by_company": str(user.get("company", "")), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for node, record in removed:
        record["cleared"] = stamp
        _write_atomic(_folder(node) / f"{record['document']['id'].split(':', 1)[1]}.json", record)
    return {"graph": graph_ref(removed[0][1]), "cleared": len(removed)}
