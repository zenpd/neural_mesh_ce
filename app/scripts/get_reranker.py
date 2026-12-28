"""Put the local reranker (knowledge/reranker.py) in place: two files, 91 MB, Apache 2.0.

    python -m scripts.get_reranker                 # from huggingface.co, one fixed revision
    python -m scripts.get_reranker --from <folder> # from a folder that holds them, for a machine without internet

Both ways compare the files with the fingerprints below, so what runs is what was measured. The files go to
.neuralmesh/models/ms-marco-MiniLM-L-6-v2, or to NEURALMESH_RERANKER_MODEL_DIR when it is set.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import urllib.request
from pathlib import Path

from knowledge import reranker

REVISION = "a09144355adeed5f58c8ed011d209bf8ee5a1fec"
SOURCE = f"https://huggingface.co/Xenova/ms-marco-MiniLM-L-6-v2/resolve/{REVISION}"
FILES = {  # name here: (path in the source, sha256)
    "model.onnx": ("onnx/model.onnx", "c623d0bcb99f4622beb413eaef00cfbe5db20df9f1dd982da4b4f26022881870"),
    "tokenizer.json": ("tokenizer.json", "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"),
}


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch(target: Path, folder: Path | None = None) -> list[str]:
    """Bring the missing files to ``target``. Returns the names that were written."""
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, (path, expected) in FILES.items():
        place = target / name
        if place.is_file() and fingerprint(place) == expected:
            continue
        tmp = target / f".{name}.tmp"
        if folder is not None:
            shutil.copyfile(next((p for p in (folder / path, folder / name) if p.is_file()), folder / name), tmp)
        else:
            with urllib.request.urlopen(f"{SOURCE}/{path}", timeout=60) as response, tmp.open("wb") as fh:  # noqa: S310 - a fixed https address
                shutil.copyfileobj(response, fh)
        if fingerprint(tmp) != expected:
            tmp.unlink()
            raise SystemExit(f"{name} is not the file that was measured, so it was not kept.")
        os.replace(tmp, place)
        written.append(name)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="folder", type=Path, help="a folder that holds model.onnx and tokenizer.json")
    target = Path(os.getenv("NEURALMESH_RERANKER_MODEL_DIR") or reranker.default_dir())
    written = fetch(target, parser.parse_args().folder)
    print(f"{', '.join(written) if written else 'Nothing to do, both files are'} in {target}")


if __name__ == "__main__":
    main()
