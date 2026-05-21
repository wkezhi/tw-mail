from __future__ import annotations

import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from .mailbox import MAX_INDEX_BODY_CHARS, ParsedMail, default_cache_path, iter_emlx_paths, parse_emlx


SCHEMA_VERSION = "1"


@dataclass(frozen=True)
class IndexStats:
    seen: int = 0
    indexed: int = 0
    unchanged: int = 0
    failed: int = 0
    pruned: int = 0


def connect(cache_path: Path | None = None) -> sqlite3.Connection:
    path = cache_path or default_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS messages (
            doc_id TEXT PRIMARY KEY,
            path TEXT NOT NULL UNIQUE,
            rel_path TEXT NOT NULL,
            account TEXT NOT NULL,
            mailbox TEXT NOT NULL,
            message_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            from_addr TEXT NOT NULL,
            to_addr TEXT NOT NULL,
            cc_addr TEXT NOT NULL,
            date_header TEXT NOT NULL,
            date_ts INTEGER,
            body TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            indexed_at INTEGER NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            doc_id UNINDEXED,
            subject,
            from_addr,
            to_addr,
            cc_addr,
            body,
            mailbox UNINDEXED
        );

        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id TEXT PRIMARY KEY,
            doc_id TEXT NOT NULL,
            chunk_index INTEGER NOT NULL,
            text TEXT NOT NULL,
            subject TEXT NOT NULL,
            from_addr TEXT NOT NULL,
            date_header TEXT NOT NULL,
            date_ts INTEGER,
            mailbox TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            FOREIGN KEY(doc_id) REFERENCES messages(doc_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id);
        CREATE INDEX IF NOT EXISTS idx_chunks_date_ts ON chunks(date_ts);

        CREATE TABLE IF NOT EXISTS vectors (
            chunk_id TEXT NOT NULL,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vector BLOB NOT NULL,
            PRIMARY KEY(chunk_id, model),
            FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_vectors_model ON vectors(model);
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        ("schema_version", SCHEMA_VERSION),
    )
    conn.commit()


def index_mail(
    mail_root: Path,
    cache_path: Path | None = None,
    *,
    all_versions: bool = False,
    limit: int | None = None,
    prune: bool = True,
    force: bool = False,
    max_body_chars: int | None = MAX_INDEX_BODY_CHARS,
    commit_every: int = 1000,
    progress_every: int | None = None,
    progress_stream: TextIO | None = None,
) -> IndexStats:
    conn = connect(cache_path)
    seen_paths: set[str] = set()
    indexed = unchanged = failed = seen = 0

    for path in iter_emlx_paths(mail_root, all_versions=all_versions):
        if limit is not None and seen >= limit:
            break
        seen += 1
        path_str = str(path)
        seen_paths.add(path_str)
        try:
            stat = path.stat()
            existing = conn.execute(
                "SELECT mtime_ns, size FROM messages WHERE path = ?",
                (path_str,),
            ).fetchone()
            if not force and existing and existing["mtime_ns"] == stat.st_mtime_ns and existing["size"] == stat.st_size:
                unchanged += 1
            else:
                parsed = parse_emlx(path, mail_root=mail_root, max_body_chars=max_body_chars)
                upsert_message(conn, parsed)
                indexed += 1
        except Exception:
            failed += 1
        if commit_every > 0 and seen % commit_every == 0:
            conn.commit()
        if progress_every and seen % progress_every == 0:
            stream = progress_stream
            if stream is not None:
                print(
                    f"seen={seen} indexed={indexed} unchanged={unchanged} failed={failed}",
                    file=stream,
                    flush=True,
                )

    pruned = prune_missing(conn, seen_paths) if prune and limit is None else 0
    conn.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        ("last_indexed_at", str(int(time.time()))),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return IndexStats(seen=seen, indexed=indexed, unchanged=unchanged, failed=failed, pruned=pruned)


def upsert_message(conn: sqlite3.Connection, message: ParsedMail) -> None:
    data = asdict(message)
    data["path"] = str(message.path)
    data["indexed_at"] = int(time.time())
    conn.execute(
        """
        INSERT INTO messages (
            doc_id, path, rel_path, account, mailbox, message_id, subject,
            from_addr, to_addr, cc_addr, date_header, date_ts, body,
            mtime_ns, size, indexed_at
        ) VALUES (
            :doc_id, :path, :rel_path, :account, :mailbox, :message_id, :subject,
            :from_addr, :to_addr, :cc_addr, :date_header, :date_ts, :body,
            :mtime_ns, :size, :indexed_at
        )
        ON CONFLICT(doc_id) DO UPDATE SET
            path = excluded.path,
            rel_path = excluded.rel_path,
            account = excluded.account,
            mailbox = excluded.mailbox,
            message_id = excluded.message_id,
            subject = excluded.subject,
            from_addr = excluded.from_addr,
            to_addr = excluded.to_addr,
            cc_addr = excluded.cc_addr,
            date_header = excluded.date_header,
            date_ts = excluded.date_ts,
            body = excluded.body,
            mtime_ns = excluded.mtime_ns,
            size = excluded.size,
            indexed_at = excluded.indexed_at
        """,
        data,
    )
    conn.execute("DELETE FROM messages_fts WHERE doc_id = ?", (message.doc_id,))
    conn.execute(
        """
        INSERT INTO messages_fts(doc_id, subject, from_addr, to_addr, cc_addr, body, mailbox)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            message.doc_id,
            message.subject,
            message.from_addr,
            message.to_addr,
            message.cc_addr,
            message.body,
            message.mailbox,
        ),
    )


def prune_missing(conn: sqlite3.Connection, seen_paths: set[str]) -> int:
    rows = conn.execute("SELECT doc_id, path FROM messages").fetchall()
    removed = 0
    for row in rows:
        if row["path"] not in seen_paths:
            conn.execute("DELETE FROM messages WHERE doc_id = ?", (row["doc_id"],))
            conn.execute("DELETE FROM messages_fts WHERE doc_id = ?", (row["doc_id"],))
            removed += 1
    return removed


def search_messages(
    query: str,
    cache_path: Path | None = None,
    *,
    limit: int = 10,
    since_ts: int | None = None,
    until_ts: int | None = None,
    mailbox: str | None = None,
    raw_fts: bool = False,
) -> list[dict[str, Any]]:
    conn = connect(cache_path)
    try:
        rows = _search_fts(conn, query, limit, since_ts, until_ts, mailbox, raw_fts)
    except sqlite3.OperationalError:
        rows = _search_like(conn, query, limit, since_ts, until_ts, mailbox)
    conn.close()
    return [dict(row) for row in rows]


def get_message(identifier: str, cache_path: Path | None = None) -> dict[str, Any] | None:
    conn = connect(cache_path)
    row = conn.execute(
        """
        SELECT * FROM messages
        WHERE doc_id = ? OR message_id = ? OR path = ?
        LIMIT 1
        """,
        (identifier, identifier, identifier),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def count_messages(cache_path: Path | None = None) -> int:
    conn = connect(cache_path)
    count = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    conn.close()
    return count


def reset_cache(cache_path: Path | None = None) -> Path:
    path = cache_path or default_cache_path()
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            candidate.unlink()
    return path


def parse_date_bound(value: str | None, *, end_of_day: bool = False) -> int | None:
    if not value:
        return None
    normalized = value.strip()
    if len(normalized) == 10:
        suffix = "T23:59:59+00:00" if end_of_day else "T00:00:00+00:00"
        normalized = f"{normalized}{suffix}"
    parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _search_fts(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    since_ts: int | None,
    until_ts: int | None,
    mailbox: str | None,
    raw_fts: bool,
) -> list[sqlite3.Row]:
    where = ["messages_fts MATCH ?"]
    params: list[Any] = [query if raw_fts else _fts_query(query)]
    _append_filters(where, params, since_ts, until_ts, mailbox)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT
            m.doc_id, m.message_id, m.subject, m.from_addr, m.to_addr, m.cc_addr,
            m.date_header, m.date_ts, m.mailbox, m.rel_path,
            snippet(messages_fts, 5, '[', ']', '...', 36) AS snippet
        FROM messages_fts
        JOIN messages m ON m.doc_id = messages_fts.doc_id
        WHERE {" AND ".join(where)}
        ORDER BY bm25(messages_fts), COALESCE(m.date_ts, 0) DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def _search_like(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    since_ts: int | None,
    until_ts: int | None,
    mailbox: str | None,
) -> list[sqlite3.Row]:
    where = [
        "(subject LIKE ? OR from_addr LIKE ? OR to_addr LIKE ? OR cc_addr LIKE ? OR body LIKE ?)"
    ]
    like = f"%{query}%"
    params: list[Any] = [like, like, like, like, like]
    _append_filters(where, params, since_ts, until_ts, mailbox)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT
            doc_id, message_id, subject, from_addr, to_addr, cc_addr,
            date_header, date_ts, mailbox, rel_path,
            substr(body, 1, 400) AS snippet
        FROM messages
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(date_ts, 0) DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def _append_filters(
    where: list[str],
    params: list[Any],
    since_ts: int | None,
    until_ts: int | None,
    mailbox: str | None,
) -> None:
    if since_ts is not None:
        where.append("(m.date_ts IS NULL OR m.date_ts >= ?)" if _uses_fts(where) else "(date_ts IS NULL OR date_ts >= ?)")
        params.append(since_ts)
    if until_ts is not None:
        where.append("(m.date_ts IS NULL OR m.date_ts <= ?)" if _uses_fts(where) else "(date_ts IS NULL OR date_ts <= ?)")
        params.append(until_ts)
    if mailbox:
        where.append("m.mailbox LIKE ?" if _uses_fts(where) else "mailbox LIKE ?")
        params.append(f"%{mailbox}%")


def _uses_fts(where: list[str]) -> bool:
    return bool(where and "messages_fts" in where[0])


def _fts_query(query: str) -> str:
    tokens = [token for token in query.replace('"', " ").split() if token]
    if not tokens:
        return '""'
    escaped = []
    for token in tokens:
        if token.startswith(("from:", "to:", "subject:")):
            escaped.append(token)
        else:
            escaped.append(f'"{token}"')
    return " ".join(escaped)
