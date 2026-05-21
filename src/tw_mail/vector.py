from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, TextIO

from .index import connect, parse_date_bound
from .mailbox import default_cache_path


DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
DEFAULT_CHUNK_CHARS = 1200
DEFAULT_CHUNK_OVERLAP = 160
DEFAULT_MAX_CHUNKS_PER_MESSAGE = 24


@dataclass(frozen=True)
class VectorIndexStats:
    messages_seen: int = 0
    messages_indexed: int = 0
    messages_unchanged: int = 0
    chunks_indexed: int = 0
    chunks_skipped_by_cap: int = 0
    ann_indexed: bool = False
    ann_path: str | None = None
    ann_error: str | None = None


@dataclass(frozen=True)
class AnnBuildStats:
    indexed: bool = False
    path: str | None = None
    count: int = 0
    error: str | None = None


@dataclass(frozen=True)
class LoadedAnnIndex:
    index: Any
    chunk_ids: list[str]
    count: int


def vector_index(
    cache_path: Path | None = None,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    limit: int | None = None,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    max_chunks_per_message: int = DEFAULT_MAX_CHUNKS_PER_MESSAGE,
    batch_size: int = 64,
    build_ann: bool = True,
    progress_every: int | None = None,
    progress_stream: TextIO | None = None,
) -> VectorIndexStats:
    np = _numpy()
    embedder = _embedder(model)
    conn = connect(cache_path)
    rows = conn.execute(
        """
        SELECT doc_id, subject, from_addr, date_header, date_ts, mailbox, rel_path,
               body, mtime_ns, size
        FROM messages
        ORDER BY COALESCE(date_ts, 0) DESC
        """
    ).fetchall()

    seen = indexed_messages = unchanged_messages = indexed_chunks = skipped_chunks = 0
    pending: list[tuple[str, str]] = []

    for row in rows:
        if limit is not None and seen >= limit:
            break
        seen += 1
        all_chunks = chunk_message(row, chunk_chars=chunk_chars, overlap=chunk_overlap)
        chunks = all_chunks[:max_chunks_per_message]
        skipped_chunks += max(0, len(all_chunks) - len(chunks))
        existing = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM chunks c
            JOIN vectors v ON v.chunk_id = c.chunk_id
            WHERE c.doc_id = ? AND c.mtime_ns = ? AND c.size = ? AND v.model = ?
            """,
            (row["doc_id"], row["mtime_ns"], row["size"], model),
        ).fetchone()["count"]
        if existing == len(chunks) and existing > 0:
            unchanged_messages += 1
            if progress_every and seen % progress_every == 0 and progress_stream is not None:
                print(
                    f"messages_seen={seen} messages_indexed={indexed_messages} "
                    f"messages_unchanged={unchanged_messages} chunks_indexed={indexed_chunks}",
                    file=progress_stream,
                    flush=True,
                )
            continue

        _delete_doc_vectors(conn, row["doc_id"], model)
        for idx, text in enumerate(chunks):
            chunk_id = f"{row['doc_id']}:{idx}"
            conn.execute(
                """
                INSERT INTO chunks (
                    chunk_id, doc_id, chunk_index, text, subject, from_addr,
                    date_header, date_ts, mailbox, rel_path, mtime_ns, size
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_id,
                    row["doc_id"],
                    idx,
                    text,
                    row["subject"],
                    row["from_addr"],
                    row["date_header"],
                    row["date_ts"],
                    row["mailbox"],
                    row["rel_path"],
                    row["mtime_ns"],
                    row["size"],
                ),
            )
            pending.append((chunk_id, text))
            if len(pending) >= batch_size:
                indexed_chunks += _embed_pending(conn, embedder, np, pending, model)
                pending.clear()
        indexed_messages += 1
        if progress_every and seen % progress_every == 0 and progress_stream is not None:
            print(
                f"messages_seen={seen} messages_indexed={indexed_messages} "
                f"messages_unchanged={unchanged_messages} chunks_indexed={indexed_chunks}",
                file=progress_stream,
                flush=True,
            )

    if pending:
        indexed_chunks += _embed_pending(conn, embedder, np, pending, model)

    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", ("vector_model", model))
    conn.commit()
    conn.close()

    ann_stats = AnnBuildStats()
    if build_ann:
        ann_stats = build_ann_index(cache_path, model=model)

    return VectorIndexStats(
        messages_seen=seen,
        messages_indexed=indexed_messages,
        messages_unchanged=unchanged_messages,
        chunks_indexed=indexed_chunks,
        chunks_skipped_by_cap=skipped_chunks,
        ann_indexed=ann_stats.indexed,
        ann_path=ann_stats.path,
        ann_error=ann_stats.error,
    )


def build_ann_index(
    cache_path: Path | None = None,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    ef_construction: int = 200,
    m: int = 16,
) -> AnnBuildStats:
    try:
        hnswlib = _hnswlib()
        np = _numpy()
    except RuntimeError as exc:
        return AnnBuildStats(error=str(exc))

    resolved_cache = _resolved_cache_path(cache_path)
    conn = connect(resolved_cache)
    rows = conn.execute(
        """
        SELECT chunk_id, dim, vector
        FROM vectors
        WHERE model = ?
        ORDER BY rowid
        """,
        (model,),
    ).fetchall()
    if not rows:
        conn.close()
        return AnnBuildStats(error=f"no vectors found for model: {model}")

    dim = int(rows[0]["dim"])
    if any(int(row["dim"]) != dim for row in rows):
        conn.close()
        return AnnBuildStats(error=f"mixed vector dimensions found for model: {model}")

    matrix = np.vstack([np.frombuffer(row["vector"], dtype="float32", count=dim) for row in rows]).astype("float32")
    labels = np.arange(len(rows), dtype=np.int64)

    index = hnswlib.Index(space="cosine", dim=dim)
    index.init_index(max_elements=len(rows), ef_construction=ef_construction, M=m)
    index.add_items(matrix, labels)
    index.set_ef(min(max(50, len(rows)), 400))

    ann_path, meta_path = _ann_paths(resolved_cache, model)
    ann_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_ann = ann_path.with_suffix(ann_path.suffix + ".tmp")
    tmp_meta = meta_path.with_suffix(meta_path.suffix + ".tmp")
    index.save_index(str(tmp_ann))

    meta = {
        "version": 1,
        "model": model,
        "dim": dim,
        "count": len(rows),
        "space": "cosine",
        "signature": _vector_signature(conn, model),
        "chunk_ids": [row["chunk_id"] for row in rows],
    }
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_ann.replace(ann_path)
    tmp_meta.replace(meta_path)
    conn.close()
    return AnnBuildStats(indexed=True, path=str(ann_path), count=len(rows))


def semantic_search(
    query: str,
    cache_path: Path | None = None,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    reranker_model: str = DEFAULT_RERANKER_MODEL,
    rerank: bool = True,
    use_ann: bool = True,
    ann_ef: int = 200,
    limit: int = 8,
    candidates: int = 40,
    since: str | None = None,
    until: str | None = None,
    mailbox: str | None = None,
) -> list[dict[str, Any]]:
    np = _numpy()
    embedder = _embedder(model)
    query_vec = _normalize(np.asarray(list(embedder.embed([query]))[0], dtype="float32"), np)

    conn = connect(cache_path)
    filters: list[str] = []
    params: list[Any] = []
    since_ts = parse_date_bound(since)
    until_ts = parse_date_bound(until, end_of_day=True)
    if since_ts is not None:
        filters.append("(c.date_ts IS NULL OR c.date_ts >= ?)")
        params.append(since_ts)
    if until_ts is not None:
        filters.append("(c.date_ts IS NULL OR c.date_ts <= ?)")
        params.append(until_ts)
    if mailbox:
        filters.append("c.mailbox LIKE ?")
        params.append(f"%{mailbox}%")

    target = max(candidates, limit)
    scored: list[dict[str, Any]] | None = None
    if use_ann:
        scored = _ann_candidates(
            conn,
            np,
            query_vec,
            _resolved_cache_path(cache_path),
            model,
            filters,
            params,
            target=target,
            ef=ann_ef,
        )
    if scored is None:
        scored = _exact_candidates(conn, np, query_vec, model, filters, params)
    conn.close()

    scored.sort(key=lambda item: item["vector_score"], reverse=True)
    top = scored[:target]
    if rerank and top:
        top = rerank_results(query, top, reranker_model)
    return top[:limit]


def _exact_candidates(
    conn: sqlite3.Connection,
    np: Any,
    query_vec: Any,
    model: str,
    filters: list[str],
    params: list[Any],
) -> list[dict[str, Any]]:
    where = ["v.model = ?", *filters]
    rows = conn.execute(
        f"""
        SELECT c.*, v.vector, v.dim
        FROM chunks c
        JOIN vectors v ON v.chunk_id = c.chunk_id
        WHERE {" AND ".join(where)}
        """,
        [model, *params],
    ).fetchall()
    if not rows:
        return []

    dims = {int(row["dim"]) for row in rows}
    if len(dims) != 1:
        raise RuntimeError(f"mixed vector dimensions found for model: {model}")
    dim = dims.pop()
    matrix = np.vstack([np.frombuffer(row["vector"], dtype="float32", count=dim) for row in rows]).astype("float32")
    scores = matrix @ query_vec
    scored: list[dict[str, Any]] = []
    for row, score in zip(rows, scores):
        item = dict(row)
        item.pop("vector", None)
        item["vector_score"] = float(score)
        item["retrieval"] = "exact"
        scored.append(item)
    return scored


def _ann_candidates(
    conn: sqlite3.Connection,
    np: Any,
    query_vec: Any,
    cache_path: Path,
    model: str,
    filters: list[str],
    params: list[Any],
    *,
    target: int,
    ef: int,
) -> list[dict[str, Any]] | None:
    ann = _load_ann_index(conn, cache_path, model, ef=max(ef, target))
    if ann is None:
        return None

    scored: list[dict[str, Any]] = []
    k = min(ann.count, max(target * 4, ef, target))
    while True:
        labels, distances = ann.index.knn_query(np.asarray([query_vec], dtype="float32"), k=k)
        pairs: list[tuple[str, float]] = []
        for label, distance in zip(labels[0], distances[0]):
            label_int = int(label)
            if 0 <= label_int < len(ann.chunk_ids):
                pairs.append((ann.chunk_ids[label_int], 1.0 - float(distance)))

        scored = _hydrate_ann_pairs(conn, pairs, filters, params)
        if len(scored) >= target or k >= ann.count:
            break
        k = min(ann.count, max(k + 1, k * 2))
    return scored


def _hydrate_ann_pairs(
    conn: sqlite3.Connection,
    pairs: list[tuple[str, float]],
    filters: list[str],
    params: list[Any],
) -> list[dict[str, Any]]:
    if not pairs:
        return []
    chunk_ids = [chunk_id for chunk_id, _score in pairs]
    placeholders = ", ".join("?" for _ in chunk_ids)
    where = [f"c.chunk_id IN ({placeholders})", *filters]
    rows = conn.execute(
        f"""
        SELECT c.*
        FROM chunks c
        WHERE {" AND ".join(where)}
        """,
        [*chunk_ids, *params],
    ).fetchall()
    row_by_id = {row["chunk_id"]: dict(row) for row in rows}
    hydrated: list[dict[str, Any]] = []
    for chunk_id, score in pairs:
        item = row_by_id.get(chunk_id)
        if item is None:
            continue
        item["vector_score"] = score
        item["retrieval"] = "ann"
        hydrated.append(item)
    return hydrated


def _load_ann_index(conn: sqlite3.Connection, cache_path: Path, model: str, *, ef: int) -> LoadedAnnIndex | None:
    try:
        hnswlib = _hnswlib()
    except RuntimeError:
        return None

    ann_path, meta_path = _ann_paths(cache_path, model)
    if not ann_path.exists() or not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    chunk_ids = meta.get("chunk_ids")
    if (
        meta.get("version") != 1
        or meta.get("model") != model
        or meta.get("space") != "cosine"
        or not isinstance(chunk_ids, list)
        or len(chunk_ids) != int(meta.get("count") or -1)
        or meta.get("signature") != _vector_signature(conn, model)
    ):
        return None

    index = hnswlib.Index(space="cosine", dim=int(meta["dim"]))
    index.load_index(str(ann_path), max_elements=int(meta["count"]))
    index.set_ef(min(max(ef, 50), max(int(meta["count"]), 50)))
    return LoadedAnnIndex(index=index, chunk_ids=[str(chunk_id) for chunk_id in chunk_ids], count=int(meta["count"]))


def rerank_results(query: str, rows: list[dict[str, Any]], model: str = DEFAULT_RERANKER_MODEL) -> list[dict[str, Any]]:
    encoder = _reranker(model)
    texts = [row["text"] for row in rows]
    scores = _rerank_scores(encoder, query, texts)
    reranked: list[dict[str, Any]] = []
    for row, score in zip(rows, scores):
        item = dict(row)
        item["rerank_score"] = float(score)
        reranked.append(item)
    reranked.sort(key=lambda item: item["rerank_score"], reverse=True)
    return reranked


def chunk_message(row: sqlite3.Row, *, chunk_chars: int, overlap: int) -> list[str]:
    prefix = "\n".join(
        part
        for part in (
            f"Subject: {row['subject']}",
            f"From: {row['from_addr']}",
            f"Date: {row['date_header']}",
            f"Mailbox: {row['mailbox']}",
        )
        if part.split(": ", 1)[1]
    )
    body = (row["body"] or "").strip()
    text = f"{prefix}\n\n{body}".strip()
    if not text:
        return []
    paragraphs = [part.strip() for part in text.splitlines() if part.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        addition = paragraph if not current else f"{current}\n{paragraph}"
        if len(addition) <= chunk_chars:
            current = addition
            continue
        if current:
            chunks.append(current)
        current = paragraph
        while len(current) > chunk_chars:
            chunks.append(current[:chunk_chars])
            current = current[max(0, chunk_chars - overlap) :]
    if current:
        chunks.append(current)
    return chunks


def _embed_pending(conn: sqlite3.Connection, embedder: Any, np: Any, pending: list[tuple[str, str]], model: str) -> int:
    texts = [text for _chunk_id, text in pending]
    embeddings = list(embedder.embed(texts))
    for (chunk_id, _text), embedding in zip(pending, embeddings):
        vector = _normalize(np.asarray(embedding, dtype="float32"), np)
        conn.execute(
            """
            INSERT OR REPLACE INTO vectors(chunk_id, model, dim, vector)
            VALUES (?, ?, ?, ?)
            """,
            (chunk_id, model, int(vector.shape[0]), vector.astype("float32").tobytes()),
        )
    conn.commit()
    return len(embeddings)


def _delete_doc_vectors(conn: sqlite3.Connection, doc_id: str, model: str) -> None:
    chunk_ids = [row["chunk_id"] for row in conn.execute("SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,))]
    for chunk_id in chunk_ids:
        conn.execute("DELETE FROM vectors WHERE chunk_id = ? AND model = ?", (chunk_id, model))
    conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))


def _normalize(vector: Any, np: Any) -> Any:
    norm = float(np.linalg.norm(vector))
    if norm == 0:
        return vector
    return vector / norm


def _embedder(model: str) -> Any:
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise RuntimeError("fastembed is required for vector search. Install tw-mail with vector dependencies.") from exc
    return TextEmbedding(model_name=model)


def _reranker(model: str) -> Any:
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
    except ImportError as exc:
        raise RuntimeError("fastembed reranker support is required for reranking.") from exc
    return TextCrossEncoder(model_name=model)


def _rerank_scores(encoder: Any, query: str, texts: list[str]) -> Iterable[float]:
    if hasattr(encoder, "rerank"):
        scores = list(encoder.rerank(query, texts))
    else:
        scores = list(encoder.rerank_pairs([(query, text) for text in texts]))
    for score in scores:
        if hasattr(score, "score"):
            yield float(score.score)
        else:
            yield float(score)


def _resolved_cache_path(cache_path: Path | None) -> Path:
    return (cache_path or default_cache_path()).expanduser()


def _ann_paths(cache_path: Path, model: str) -> tuple[Path, Path]:
    model_key = hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]
    ann_dir = cache_path.parent / f"{cache_path.name}.ann"
    return ann_dir / f"{model_key}.hnsw", ann_dir / f"{model_key}.json"


def _vector_signature(conn: sqlite3.Connection, model: str) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS count,
            COALESCE(MAX(rowid), 0) AS max_rowid,
            COALESCE(SUM(dim), 0) AS dim_sum,
            COALESCE(SUM(LENGTH(vector)), 0) AS bytes_sum
        FROM vectors
        WHERE model = ?
        """,
        (model,),
    ).fetchone()
    return {
        "count": int(row["count"]),
        "max_rowid": int(row["max_rowid"]),
        "dim_sum": int(row["dim_sum"]),
        "bytes_sum": int(row["bytes_sum"]),
    }


def _hnswlib() -> Any:
    try:
        import hnswlib
    except ImportError as exc:
        raise RuntimeError("hnswlib is required for ANN vector search. Install tw-mail with current dependencies.") from exc
    return hnswlib


def _numpy() -> Any:
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("numpy is required for vector search.") from exc
    return np
