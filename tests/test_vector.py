from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path
from typing import Iterable

import numpy as np

import tw_mail.vector as vector
from tw_mail.index import index_mail


def emlx(message: bytes) -> bytes:
    return str(len(message)).encode() + b"\n" + message


RENEWAL_RFC822 = b"""Message-ID: <renewal@example.test>
Date: Wed, 20 May 2026 10:30:00 -0700
From: Vendor <vendor@example.test>
To: User <user@example.test>
Subject: Renewal timing
Content-Type: text/plain; charset=utf-8

The renewal invoice and timing details are ready.
"""

SECURITY_RFC822 = b"""Message-ID: <security@example.test>
Date: Wed, 20 May 2026 11:30:00 -0700
From: Security <security@example.test>
To: User <user@example.test>
Subject: Security review
Content-Type: text/plain; charset=utf-8

The SOC 2 security questionnaire is attached.
"""


class FakeEmbedder:
    def embed(self, texts: Iterable[str]) -> Iterable[np.ndarray]:
        for text in texts:
            lowered = text.lower()
            if "renewal" in lowered:
                yield np.array([1.0, 0.0], dtype="float32")
            elif "security" in lowered or "soc 2" in lowered:
                yield np.array([0.0, 1.0], dtype="float32")
            else:
                yield np.array([0.5, 0.5], dtype="float32")


class FakeHnswIndex:
    saved: dict[str, tuple[int, np.ndarray, np.ndarray]] = {}

    def __init__(self, space: str, dim: int) -> None:
        self.space = space
        self.dim = dim
        self.matrix: np.ndarray | None = None
        self.labels: np.ndarray | None = None

    def init_index(self, max_elements: int, ef_construction: int, M: int) -> None:
        self.max_elements = max_elements

    def add_items(self, matrix: np.ndarray, labels: np.ndarray) -> None:
        self.matrix = matrix
        self.labels = labels

    def set_ef(self, ef: int) -> None:
        self.ef = ef

    def save_index(self, path: str) -> None:
        assert self.matrix is not None
        assert self.labels is not None
        FakeHnswIndex.saved[path] = (self.dim, self.matrix.copy(), self.labels.copy())
        if path.endswith(".tmp"):
            FakeHnswIndex.saved[path[:-4]] = (self.dim, self.matrix.copy(), self.labels.copy())
        Path(path).write_bytes(b"fake-hnsw")

    def load_index(self, path: str, max_elements: int) -> None:
        self.dim, self.matrix, self.labels = FakeHnswIndex.saved[path]

    def knn_query(self, query: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        assert self.matrix is not None
        assert self.labels is not None
        scores = self.matrix @ query[0]
        order = np.argsort(scores)[::-1][:k]
        return self.labels[order].reshape(1, -1), (1.0 - scores[order]).reshape(1, -1)


class VectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._real_embedder = vector._embedder
        self._real_hnswlib = vector._hnswlib
        vector._embedder = lambda _model: FakeEmbedder()
        vector._hnswlib = lambda: types.SimpleNamespace(Index=FakeHnswIndex)
        FakeHnswIndex.saved.clear()

    def tearDown(self) -> None:
        vector._embedder = self._real_embedder
        vector._hnswlib = self._real_hnswlib

    def test_vector_index_builds_ann_and_context_uses_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Mail"
            cache = Path(tmp) / "cache.sqlite"
            base = root / "V10" / "ACCOUNT" / "Inbox.mbox" / "Data" / "Messages"
            base.mkdir(parents=True)
            (base / "1.emlx").write_bytes(emlx(RENEWAL_RFC822))
            (base / "2.emlx").write_bytes(emlx(SECURITY_RFC822))
            index_mail(root, cache)

            stats = vector.vector_index(cache, model="fake-model")
            rows = vector.semantic_search(
                "renewal",
                cache,
                model="fake-model",
                rerank=False,
                use_ann=True,
                limit=1,
            )

            self.assertTrue(stats.ann_indexed)
            self.assertEqual(rows[0]["subject"], "Renewal timing")
            self.assertEqual(rows[0]["retrieval"], "ann")

    def test_context_exact_fallback_can_be_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Mail"
            cache = Path(tmp) / "cache.sqlite"
            base = root / "V10" / "ACCOUNT" / "Inbox.mbox" / "Data" / "Messages"
            base.mkdir(parents=True)
            (base / "1.emlx").write_bytes(emlx(RENEWAL_RFC822))
            (base / "2.emlx").write_bytes(emlx(SECURITY_RFC822))
            index_mail(root, cache)
            vector.vector_index(cache, model="fake-model", build_ann=False)

            rows = vector.semantic_search("security", cache, model="fake-model", rerank=False, use_ann=False, limit=1)

            self.assertEqual(rows[0]["subject"], "Security review")
            self.assertEqual(rows[0]["retrieval"], "exact")


if __name__ == "__main__":
    unittest.main()
