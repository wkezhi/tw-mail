from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, TextIO

from .index import connect, parse_date_bound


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


def vector_index(
    cache_path: Path | None = None,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    limit: int | None = None,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    max_chunks_per_message: int = DEFAULT_MAX_CHUNKS_PER_MESSAGE,
    batch_size: int = 64,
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
    return VectorIndexStats(
        messages_seen=seen,
        messages_indexed=indexed_messages,
        messages_unchanged=unchanged_messages,
        chunks_indexed=indexed_chunks,
        chunks_skipped_by_cap=skipped_chunks,
    )


def semantic_search(
    query: str,
    cache_path: Path | None = None,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    reranker_model: str = DEFAULT_RERANKER_MODEL,
    rerank: bool = True,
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
    where = ["v.model = ?"]
    params: list[Any] = [model]
    since_ts = parse_date_bound(since)
    until_ts = parse_date_bound(until, end_of_day=True)
    if since_ts is not None:
        where.append("(c.date_ts IS NULL OR c.date_ts >= ?)")
        params.append(since_ts)
    if until_ts is not None:
        where.append("(c.date_ts IS NULL OR c.date_ts <= ?)")
        params.append(until_ts)
    if mailbox:
        where.append("c.mailbox LIKE ?")
        params.append(f"%{mailbox}%")

    rows = conn.execute(
        f"""
        SELECT c.*, v.vector, v.dim
        FROM chunks c
        JOIN vectors v ON v.chunk_id = c.chunk_id
        WHERE {" AND ".join(where)}
        """,
        params,
    ).fetchall()
    conn.close()

    scored: list[dict[str, Any]] = []
    for row in rows:
        vector = np.frombuffer(row["vector"], dtype="float32", count=row["dim"])
        score = float(np.dot(query_vec, vector))
        item = dict(row)
        item.pop("vector", None)
        item["vector_score"] = score
        scored.append(item)

    scored.sort(key=lambda item: item["vector_score"], reverse=True)
    top = scored[: max(candidates, limit)]
    if rerank and top:
        top = rerank_results(query, top, reranker_model)
    return top[:limit]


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


def _numpy() -> Any:
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("numpy is required for vector search.") from exc
    return np
