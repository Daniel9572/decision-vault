#!/usr/bin/env python3
"""Isolated FastEmbed worker for the optional semantic retrieval channel."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


def _load_texts(path: Path) -> list[str]:
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    texts = payload.get("texts") if isinstance(payload, dict) else None
    if not isinstance(texts, list) or not all(isinstance(item, str) for item in texts):
        raise ValueError("input JSON must contain a string array named 'texts'")
    return texts


def main() -> int:
    parser = argparse.ArgumentParser(description="FastEmbed JSON worker")
    parser.add_argument("--model", required=True)
    parser.add_argument("--cache-dir", required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    from fastembed import TextEmbedding

    texts = _load_texts(Path(args.input))
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    model = TextEmbedding(model_name=args.model, cache_dir=str(cache_dir))
    vectors: list[list[float]] = []
    for raw_vector in model.embed(texts, batch_size=32):
        vector = [float(value) for value in raw_vector]
        norm = math.sqrt(sum(value * value for value in vector))
        if norm <= 0:
            raise ValueError("embedding model returned a zero vector")
        vectors.append([value / norm for value in vector])
    Path(args.output).write_text(
        json.dumps({"vectors": vectors}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
