from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .index import count_messages, get_message, index_mail, parse_date_bound, reset_cache, search_messages
from .mailbox import MAX_INDEX_BODY_CHARS, default_cache_path, default_mail_root, iter_emlx_paths, latest_mail_version, parse_emlx
from .vector import (
    DEFAULT_CHUNK_CHARS,
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_MAX_CHUNKS_PER_MESSAGE,
    DEFAULT_RERANKER_MODEL,
    semantic_search,
    vector_index,
)
from .mcp import main as mcp_main


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"tw-mail: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tw-mail",
        description="Read-only Apple Mail filesystem and vector search for agents.",
    )
    parser.add_argument("--version", action="version", version=f"tw-mail {__version__}")
    parser.add_argument("--mail-root", type=Path, default=default_mail_root(), help="Apple Mail root directory.")
    parser.add_argument("--cache", type=Path, default=default_cache_path(), help="tw-mail cache database path.")

    subparsers = parser.add_subparsers(required=True)

    doctor = subparsers.add_parser("doctor", help="Inspect local Mail/cache access without modifying Mail.")
    doctor.set_defaults(func=cmd_doctor)

    index = subparsers.add_parser("index", help="Build or refresh the read-only search cache.")
    index.add_argument("--all-versions", action="store_true", help="Scan all Mail V* directories, not just the latest.")
    index.add_argument("--limit", type=int, help="Index at most this many messages.")
    index.add_argument("--no-prune", action="store_true", help="Do not remove cache rows for missing source files.")
    index.add_argument("--force", action="store_true", help="Re-parse messages even when source mtime and size are unchanged.")
    index.add_argument("--max-body-chars", type=int, default=MAX_INDEX_BODY_CHARS, help="Maximum body characters to store in the index. show --body can still read more from source.")
    index.add_argument("--commit-every", type=int, default=1000, help="Commit cache updates after this many messages.")
    index.add_argument("--progress-every", type=int, default=1000, help="Print progress to stderr after this many messages. Use 0 to disable.")
    index.set_defaults(func=cmd_index)

    search = subparsers.add_parser("search", help="Search indexed mail.")
    search.add_argument("query", help="Search text. Use --raw-fts for SQLite FTS syntax.")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--since", help="Inclusive ISO date or datetime.")
    search.add_argument("--until", help="Inclusive ISO date or datetime.")
    search.add_argument("--mailbox", help="Mailbox name substring.")
    search.add_argument("--raw-fts", action="store_true", help="Pass query through as raw SQLite FTS.")
    search.add_argument("--json", action="store_true")
    search.set_defaults(func=cmd_search)

    vector = subparsers.add_parser("vector-index", help="Build or refresh local embedding vectors for indexed mail.")
    vector.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    vector.add_argument("--limit", type=int, help="Vector-index at most this many indexed messages.")
    vector.add_argument("--chunk-chars", type=int, default=DEFAULT_CHUNK_CHARS)
    vector.add_argument("--chunk-overlap", type=int, default=DEFAULT_CHUNK_OVERLAP)
    vector.add_argument("--max-chunks-per-message", type=int, default=DEFAULT_MAX_CHUNKS_PER_MESSAGE)
    vector.add_argument("--batch-size", type=int, default=64)
    vector.add_argument("--no-ann", action="store_true", help="Skip building the HNSW ANN sidecar index.")
    vector.add_argument("--progress-every", type=int, default=100, help="Print progress to stderr after this many messages. Use 0 to disable.")
    vector.set_defaults(func=cmd_vector_index)

    context = subparsers.add_parser("context", help="Return vector-ranked, reranked email context for agents.")
    context.add_argument("query")
    context.add_argument("--limit", type=int, default=8)
    context.add_argument("--candidates", type=int, default=40)
    context.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    context.add_argument("--reranker-model", default=DEFAULT_RERANKER_MODEL)
    context.add_argument("--no-rerank", action="store_true")
    context.add_argument("--no-ann", action="store_true", help="Use exact vector scan instead of the HNSW ANN sidecar.")
    context.add_argument("--ann-ef", type=int, default=200, help="HNSW search breadth. Higher values trade speed for recall.")
    context.add_argument("--since")
    context.add_argument("--until")
    context.add_argument("--mailbox")
    context.add_argument("--json", action="store_true")
    context.set_defaults(func=cmd_context)

    show = subparsers.add_parser("show", help="Show one indexed message by doc_id, Message-ID, or path.")
    show.add_argument("identifier")
    show.add_argument("--body", action="store_true", help="Include body text.")
    show.add_argument("--max-body-chars", type=int, default=8000)
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_show)

    reset = subparsers.add_parser("reset", help="Delete the tw-mail cache.")
    reset.set_defaults(func=cmd_reset)

    mcp = subparsers.add_parser("mcp", help="Run the tw-mail MCP stdio server.")
    mcp.set_defaults(func=cmd_mcp)

    return parser


def cmd_doctor(args: argparse.Namespace) -> int:
    mail_root = args.mail_root.expanduser()
    cache = args.cache.expanduser()
    latest = latest_mail_version(mail_root)
    sample_count = 0
    if latest:
        for sample_count, _path in enumerate(iter_emlx_paths(mail_root), start=1):
            if sample_count >= 1000:
                break

    print(f"mail_root: {mail_root}")
    print(f"mail_root_exists: {mail_root.exists()}")
    print(f"latest_mail_version: {latest or ''}")
    print(f"sample_emlx_count_capped_at_1000: {sample_count}")
    print(f"cache: {cache}")
    print(f"cache_exists: {cache.exists()}")
    if cache.exists():
        print(f"indexed_messages: {count_messages(cache)}")
    print("mail_write_policy: never writes inside mail_root")

    if not mail_root.exists() or latest is None:
        print("status: Mail root was not found or contains no V* directory", file=sys.stderr)
        return 2
    if sample_count == 0:
        print("status: no .emlx messages found; Mail may not have downloaded local messages", file=sys.stderr)
        return 3
    print("status: ok")
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    stats = index_mail(
        args.mail_root.expanduser(),
        args.cache.expanduser(),
        all_versions=args.all_versions,
        limit=args.limit,
        prune=not args.no_prune,
        force=args.force,
        max_body_chars=args.max_body_chars,
        commit_every=args.commit_every,
        progress_every=args.progress_every or None,
        progress_stream=sys.stderr,
    )
    print(
        f"seen={stats.seen} indexed={stats.indexed} unchanged={stats.unchanged} "
        f"failed={stats.failed} pruned={stats.pruned}"
    )
    return 0 if stats.failed == 0 else 1


def cmd_search(args: argparse.Namespace) -> int:
    rows = search_messages(
        args.query,
        args.cache.expanduser(),
        limit=args.limit,
        since_ts=parse_date_bound(args.since),
        until_ts=parse_date_bound(args.until, end_of_day=True),
        mailbox=args.mailbox,
        raw_fts=args.raw_fts,
    )
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        print_table(rows)
    return 0


def cmd_vector_index(args: argparse.Namespace) -> int:
    stats = vector_index(
        args.cache.expanduser(),
        model=args.model,
        limit=args.limit,
        chunk_chars=args.chunk_chars,
        chunk_overlap=args.chunk_overlap,
        max_chunks_per_message=args.max_chunks_per_message,
        batch_size=args.batch_size,
        build_ann=not args.no_ann,
        progress_every=args.progress_every or None,
        progress_stream=sys.stderr,
    )
    print(
        f"messages_seen={stats.messages_seen} messages_indexed={stats.messages_indexed} "
        f"messages_unchanged={stats.messages_unchanged} chunks_indexed={stats.chunks_indexed} "
        f"chunks_skipped_by_cap={stats.chunks_skipped_by_cap} ann_indexed={stats.ann_indexed}"
    )
    if stats.ann_error:
        print(f"ann_warning={stats.ann_error}", file=sys.stderr)
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    rows = semantic_search(
        args.query,
        args.cache.expanduser(),
        model=args.model,
        reranker_model=args.reranker_model,
        rerank=not args.no_rerank,
        use_ann=not args.no_ann,
        ann_ef=args.ann_ef,
        limit=args.limit,
        candidates=args.candidates,
        since=args.since,
        until=args.until,
        mailbox=args.mailbox,
    )
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for row in rows:
            score = row.get("rerank_score", row.get("vector_score", 0.0))
            print(f"{row['chunk_id']}  score={score:.4f}  {row.get('subject', '')}")
            print(f"  From: {row.get('from_addr', '')}")
            print(f"  Date: {row.get('date_header', '')}")
            print(f"  Mailbox: {row.get('mailbox', '')}")
            print(f"  doc_id: {row.get('doc_id', '')}")
            print(f"  {row.get('text', '')[:500].replace(chr(10), ' ')}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    row = get_message(args.identifier, args.cache.expanduser())
    if row is None:
        print(f"not found: {args.identifier}", file=sys.stderr)
        return 2

    parsed = parse_emlx(Path(row["path"]), mail_root=args.mail_root.expanduser(), max_body_chars=None)
    result: dict[str, Any] = {
        "doc_id": row["doc_id"],
        "message_id": parsed.message_id,
        "subject": parsed.subject,
        "from": parsed.from_addr,
        "to": parsed.to_addr,
        "cc": parsed.cc_addr,
        "date": parsed.date_header,
        "mailbox": parsed.mailbox,
        "path": str(parsed.path),
    }
    if args.body:
        result["body"] = parsed.body[: args.max_body_chars]

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for key, value in result.items():
            if key == "body":
                print("\nBody:\n")
                print(value)
            else:
                print(f"{key}: {value}")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    path = reset_cache(args.cache.expanduser())
    print(f"deleted cache: {path}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    return mcp_main(["--mail-root", str(args.mail_root), "--cache", str(args.cache)])


def print_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("No results.")
        return
    for row in rows:
        print(f"{row['doc_id']}  {row.get('date_header', '')}  {row.get('subject', '')}")
        print(f"  From: {row.get('from_addr', '')}")
        print(f"  Mailbox: {row.get('mailbox', '')}")
        snippet = (row.get("snippet") or "").replace("\n", " ").strip()
        if snippet:
            print(f"  {snippet}")


if __name__ == "__main__":
    raise SystemExit(main())
