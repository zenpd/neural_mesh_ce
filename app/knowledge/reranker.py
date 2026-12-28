"""Local reranker: ms-marco-MiniLM-L-6-v2 through ONNX Runtime, so no text leaves the process.

It reads the question and a passage together and gives points for how well the passage fits. That is more exact than the
search, which compares two finished vectors, and too slow for a whole store, so it orders only what the search found:
20 passages take about 0.1 seconds. The points have no fixed range. About 0 and more is a good fit, below -10 is none.

The folder holds model.onnx and tokenizer.json. ``python -m scripts.get_reranker`` puts them there. Without them the
order of the search stays as it is.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import numpy as np

NAME = "ms-marco-MiniLM-L-6-v2"
MAX_TOKENS = 512
BATCH = 16
_lock = threading.Lock()
_model = None


def default_dir() -> Path:
    return Path(__file__).resolve().parents[1] / ".neuralmesh" / "models" / NAME


def model_dir() -> Path | None:
    configured = os.getenv("NEURALMESH_RERANKER_MODEL_DIR")
    path = Path(configured) if configured else default_dir()
    return path if (path / "model.onnx").is_file() and (path / "tokenizer.json").is_file() else None


def available() -> bool:
    return model_dir() is not None


class _CrossEncoder:
    def __init__(self, path: Path) -> None:
        import onnxruntime
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = onnxruntime.InferenceSession(str(path / "model.onnx"), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}

    def scores(self, question: str, passages: list[str]) -> list[float]:
        order = sorted(range(len(passages)), key=lambda i: len(passages[i]))  # a like length in one batch needs less padding
        out = [0.0] * len(passages)
        for start in range(0, len(order), BATCH):
            part = order[start:start + BATCH]
            batch = self.tokenizer.encode_batch([(question, passages[i]) for i in part])
            feed = {"input_ids": np.array([e.ids for e in batch], dtype=np.int64),
                    "attention_mask": np.array([e.attention_mask for e in batch], dtype=np.int64),
                    "token_type_ids": np.array([e.type_ids for e in batch], dtype=np.int64)}
            points = self.session.run(None, {k: v for k, v in feed.items() if k in self.inputs})[0].reshape(-1)
            for i, value in zip(part, points):
                out[i] = float(value)
        return out


def scores(question: str, passages: list[str]) -> list[float] | None:
    """The points of each passage for the question, in the order given. None when the model is not installed."""
    global _model
    if not passages:
        return []
    with _lock:
        if _model is None:
            path = model_dir()
            if path is None:
                return None
            _model = _CrossEncoder(path)
        return _model.scores(question, passages)
