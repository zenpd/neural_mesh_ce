"""Is a file a newer version of an input that is kept already? Upload input asks this when a file is chosen, and a folder
upload for each of its files. Code only compares. The person says whether the file takes the place of the earlier one: a
weekly note can keep its name and its title, and each of these notes is a document of its own.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# What people add to a name when they change a file: "note-v2", "note_final", "note rev 3", "note (1)". "Budget (2025)" is
# another document than "Budget (2024)", so a year is no such addition
_MARK = re.compile(r"(?:[\s_.-]{1,3}(?:v(?:er(?:sion)?)?[\s_.-]?\d{1,4}(?:[._]\d{1,4}){0,3}|rev[\s_.-]?\d{1,4}|final|new|latest|updated|draft|copy)"
                   r"|[\s_.-]{0,3}\(\d{1,2}\))$", re.IGNORECASE)
MATCHES = ("maybe", "sure", "same")


def plain_name(name: str) -> str:
    """A name without such an addition. A file without a heading takes its title from its name, so titles carry them too."""
    while (shorter := _MARK.sub("", name)) != name and shorter.strip(" _.-"):
        name = shorter
    return " ".join(re.split(r"[\s_-]+", name)).strip().casefold()


def stem_of(filename: str) -> str:
    """The plain name of a file: "note.md" and "note-v2 (1).md" are the same."""
    return plain_name(Path(filename).stem)


def earlier_versions(filename: str, title: str, sha256: str, text_sha256: str, graph_id: str | None = None) -> list[dict[str, Any]]:
    """The kept inputs this file may belong to, in every company, the closest first. "same": the file itself. "sure": the
    same name and the same title. "maybe": one of the two. Of equal ones an input of the graph ``graph_id`` comes first,
    then the newest. A file takes the place of a document of its own company only: the caller looks at "node_id"."""
    from services import uploads
    records = uploads._all_records()
    replaced = {r["document"].get("supersedes") for _, r in records}
    found: list[tuple[tuple, dict[str, Any]]] = []
    for owner, r in records:
        doc, upload, graph = r["document"], r["upload"], uploads.graph_ref(r)
        if doc["id"] in replaced:
            continue
        by_name = stem_of(upload.get("file") or "") == stem_of(filename)
        by_title = plain_name(str(doc.get("title", ""))) == plain_name(title)
        same = upload.get("sha256") == sha256 or upload.get("text_sha256") == text_sha256
        match = "same" if same else "sure" if by_name and by_title else "maybe" if by_name or by_title else None
        if match:
            found.append(((MATCHES.index(match), graph["id"] == graph_id, upload.get("at") or ""), {
                "id": doc["id"], "title": doc["title"], "file": upload.get("file"), "at": upload.get("at"), "node_id": owner,
                "company": uploads.company_label(owner), "item": doc["datapoint"].split(":", 1)[1], "graph": graph, "match": match}))
    return [version for _, version in sorted(found, key=lambda f: f[0], reverse=True)]
