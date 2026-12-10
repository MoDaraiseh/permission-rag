"""Embedding backends. Both produce L2-normalised 1024-dim vectors.

* BGEM3Embedder - BAAI/bge-m3 dense vectors (multilingual; Arabic-ready for M4).
* HashEmbedder  - deterministic feature hashing, no model download. Used by the
                  test suite: permission enforcement must hold regardless of
                  embedding quality, so tests should not depend on a 2 GB model.

Retrieval only compares vectors that share `embedding_model`, so a corpus
embedded with one backend is never searched with the other.
"""
from __future__ import annotations

import hashlib
import math
import re
from functools import lru_cache
from itertools import pairwise
from typing import Protocol

import numpy as np

DIM = 1024


class Embedder(Protocol):
    name: str
    dim: int

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class BGEM3Embedder:
    name = "BAAI/bge-m3"
    dim = DIM

    def __init__(self, device: str | None = None, batch_size: int = 8) -> None:
        from sentence_transformers import SentenceTransformer  # heavy import, lazy

        self._model = SentenceTransformer(self.name, device=device)
        self._batch = batch_size

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._model.encode(texts, batch_size=self._batch, normalize_embeddings=True,
                                  convert_to_numpy=True, show_progress_bar=len(texts) > 64)

    def embed_query(self, text: str) -> np.ndarray:
        # bge-m3 needs no query instruction prefix.
        return self.embed_documents([text])[0]


_TOKEN = re.compile(r"\w+", re.UNICODE)


class HashEmbedder:
    """Signed feature hashing over unigrams + bigrams, log-scaled TF."""

    name = "hash-v1"
    dim = DIM

    def _vec(self, text: str) -> np.ndarray:
        toks = [t.lower() for t in _TOKEN.findall(text)]
        feats = toks + [f"{a}_{b}" for a, b in pairwise(toks)]
        v = np.zeros(self.dim, dtype=np.float32)
        counts: dict[str, int] = {}
        for f in feats:
            counts[f] = counts.get(f, 0) + 1
        for f, c in counts.items():
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self.dim] += (1.0 if (h >> 63) & 1 else -1.0) * (1.0 + math.log(c))
        n = np.linalg.norm(v)
        if n == 0:
            v[0] = 1.0  # empty text: arbitrary but valid unit vector
            return v
        return v / n

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.stack([self._vec(t) for t in texts]) if texts else np.zeros((0, self.dim), np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


@lru_cache
def get_embedder(kind: str) -> Embedder:
    kind = kind.lower()
    if kind in {"bge-m3", "baai/bge-m3", "bge"}:
        return BGEM3Embedder()
    if kind in {"hash", "hash-v1"}:
        return HashEmbedder()
    raise ValueError(f"unknown embedder {kind!r} (use 'bge-m3' or 'hash')")
