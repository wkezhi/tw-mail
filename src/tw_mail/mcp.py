from __future__ import annotations

import argparse
import contextlib
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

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

PROTOCOL_VERSION = "2025-06-18"


class TwMailMCPServer:
    def __init__(self, mail_root: Path | None = None, cache: Path | None = None) -> None:
        self.mail_root = (mail_root or default_mail_root()).expanduser()
        self.cache = (cache or default_cache_path()).expanduser()

    def run(self) -> int:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                response = self.handle(request)
            except Exception as exc:
                response = error_response(None, -32700, f"Invalid request: {exc}")
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        return 0

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        request_id = request.get("id")
        method = request.get("method")
        if method == "initialize":
            params = request.get("params") or {}
            requested_version = params.get("protocolVersion")
            return result_response(
                request_id,
                {
                    "protocolVersion": requested_version or PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "tw-mail", "version": __version__},
                    "instructions": (
                        "Use tw-mail tools as a read-only Apple Mail source. "
                        "Search and context chunks are discovery aids; call show before using a message as evidence. "
                        "Never modify files under ~/Library/Mail."
                    ),
                },
            )
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return result_response(request_id, {})
        if method == "tools/list":
            return result_response(request_id, {"tools": TOOLS})
        if method == "tools/call":
            params = request.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            return self.call_tool(request_id, name, arguments)
        if request_id is None:
            return None
        return error_response(request_id, -32601, f"Method not found: {method}")

    def call_tool(self, request_id: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "tw_mail_doctor": self.tool_doctor,
            "tw_mail_index": self.tool_index,
            "tw_mail_vector_index": self.tool_vector_index,
            "tw_mail_search": self.tool_search,
            "tw_mail_context": self.tool_context,
            "tw_mail_show": self.tool_show,
            "tw_mail_reset_cache": self.tool_reset_cache,
        }
        handler = handlers.get(name)
        if handler is None:
            return error_response(request_id, -32602, f"Unknown tool: {name}")
        try:
            # MCP stdio reserves stdout for newline-delimited JSON-RPC. Some
            # model/download libraries emit progress text; keep that on stderr.
            with contextlib.redirect_stdout(sys.stderr):
                structured = handler(arguments)
            return result_response(
                request_id,
                {
                    "content": [{"type": "text", "text": json.dumps(structured, indent=2, ensure_ascii=False)}],
                    "structuredContent": structured,
                    "isError": False,
                },
            )
        except Exception as exc:
            structured = {"error": str(exc), "tool": name}
            return result_response(
                request_id,
                {
                    "content": [{"type": "text", "text": json.dumps(structured, indent=2, ensure_ascii=False)}],
                    "structuredContent": structured,
                    "isError": True,
                },
            )

    def tool_doctor(self, arguments: dict[str, Any]) -> dict[str, Any]:
        latest = latest_mail_version(self.mail_root)
        sample_count = 0
        if latest:
            for sample_count, _path in enumerate(iter_emlx_paths(self.mail_root), start=1):
                if sample_count >= int(arguments.get("sample_limit", 1000)):
                    break
        cache_exists = self.cache.exists()
        result: dict[str, Any] = {
            "mail_root": str(self.mail_root),
            "mail_root_exists": self.mail_root.exists(),
            "latest_mail_version": str(latest) if latest else "",
            "sample_emlx_count": sample_count,
            "cache": str(self.cache),
            "cache_exists": cache_exists,
            "mail_write_policy": "never writes inside mail_root",
            "status": "ok" if self.mail_root.exists() and latest and sample_count > 0 else "not_ready",
        }
        if cache_exists:
            result["indexed_messages"] = count_messages(self.cache)
        return result

    def tool_index(self, arguments: dict[str, Any]) -> dict[str, Any]:
        stats = index_mail(
            self.mail_root,
            self.cache,
            all_versions=bool(arguments.get("all_versions", False)),
            limit=optional_int(arguments.get("limit")),
            prune=not bool(arguments.get("no_prune", False)),
            force=bool(arguments.get("force", False)),
            max_body_chars=optional_int(arguments.get("max_body_chars")) or MAX_INDEX_BODY_CHARS,
        )
        return asdict(stats)

    def tool_vector_index(self, arguments: dict[str, Any]) -> dict[str, Any]:
        stats = vector_index(
            self.cache,
            model=str(arguments.get("model") or DEFAULT_EMBEDDING_MODEL),
            limit=optional_int(arguments.get("limit")),
            chunk_chars=int(arguments.get("chunk_chars") or DEFAULT_CHUNK_CHARS),
            chunk_overlap=int(arguments.get("chunk_overlap") or DEFAULT_CHUNK_OVERLAP),
            max_chunks_per_message=int(arguments.get("max_chunks_per_message") or DEFAULT_MAX_CHUNKS_PER_MESSAGE),
            batch_size=int(arguments.get("batch_size") or 64),
            build_ann=not bool(arguments.get("no_ann", False)),
        )
        return asdict(stats)

    def tool_search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = required_string(arguments, "query")
        rows = search_messages(
            query,
            self.cache,
            limit=int(arguments.get("limit") or 10),
            since_ts=parse_date_bound(optional_string(arguments.get("since"))),
            until_ts=parse_date_bound(optional_string(arguments.get("until")), end_of_day=True),
            mailbox=optional_string(arguments.get("mailbox")),
            raw_fts=bool(arguments.get("raw_fts", False)),
        )
        return {"results": rows}

    def tool_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = required_string(arguments, "query")
        rows = semantic_search(
            query,
            self.cache,
            model=str(arguments.get("model") or DEFAULT_EMBEDDING_MODEL),
            reranker_model=str(arguments.get("reranker_model") or DEFAULT_RERANKER_MODEL),
            rerank=not bool(arguments.get("no_rerank", False)),
            use_ann=not bool(arguments.get("no_ann", False)),
            ann_ef=int(arguments.get("ann_ef") or 200),
            limit=int(arguments.get("limit") or 8),
            candidates=int(arguments.get("candidates") or 40),
            since=optional_string(arguments.get("since")),
            until=optional_string(arguments.get("until")),
            mailbox=optional_string(arguments.get("mailbox")),
        )
        return {"results": rows}

    def tool_show(self, arguments: dict[str, Any]) -> dict[str, Any]:
        identifier = required_string(arguments, "identifier")
        row = get_message(identifier, self.cache)
        if row is None:
            raise ValueError(f"not found: {identifier}")
        parsed = parse_emlx(Path(row["path"]), mail_root=self.mail_root, max_body_chars=None)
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
        if bool(arguments.get("body", False)):
            max_chars = int(arguments.get("max_body_chars") or 8000)
            result["body"] = parsed.body[:max_chars]
        return result

    def tool_reset_cache(self, arguments: dict[str, Any]) -> dict[str, Any]:
        confirm = arguments.get("confirm")
        if confirm != "reset tw-mail cache":
            raise ValueError('reset requires confirm="reset tw-mail cache"')
        path = reset_cache(self.cache)
        return {"deleted_cache": str(path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tw-mail MCP stdio server")
    parser.add_argument("--mail-root", type=Path, default=default_mail_root())
    parser.add_argument("--cache", type=Path, default=default_cache_path())
    args = parser.parse_args(argv)
    return TwMailMCPServer(mail_root=args.mail_root, cache=args.cache).run()


def result_response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def required_string(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


def optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expected string")
    return value


def optional_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    output: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        output["required"] = required
    return output


TOOLS: list[dict[str, Any]] = [
    {
        "name": "tw_mail_doctor",
        "title": "Check Apple Mail Access",
        "description": "Inspect local Apple Mail and tw-mail cache access without modifying Mail.",
        "inputSchema": schema(
            {
                "sample_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10000,
                    "description": "Maximum number of .emlx files to count for the readiness sample.",
                }
            }
        ),
    },
    {
        "name": "tw_mail_index",
        "title": "Index Apple Mail",
        "description": "Build or refresh the read-only lexical index from Apple Mail .emlx files.",
        "inputSchema": schema(
            {
                "limit": {"type": "integer", "minimum": 1, "description": "Index at most this many messages."},
                "all_versions": {"type": "boolean", "description": "Scan all Mail V* directories, not only the latest."},
                "no_prune": {"type": "boolean", "description": "Do not prune cache rows for missing source files."},
                "force": {"type": "boolean", "description": "Re-parse messages even when source mtime and size are unchanged."},
                "max_body_chars": {
                    "type": "integer",
                    "minimum": 1000,
                    "description": "Maximum body characters to store in the index. show can read more from source.",
                },
            }
        ),
    },
    {
        "name": "tw_mail_vector_index",
        "title": "Vector Index Mail",
        "description": "Build or refresh local embedding vectors for indexed mail chunks.",
        "inputSchema": schema(
            {
                "model": {"type": "string", "description": "FastEmbed embedding model name."},
                "limit": {"type": "integer", "minimum": 1, "description": "Vector-index at most this many messages."},
                "chunk_chars": {"type": "integer", "minimum": 200, "description": "Approximate chunk size in characters."},
                "chunk_overlap": {"type": "integer", "minimum": 0, "description": "Character overlap for long chunks."},
                "max_chunks_per_message": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum chunks to index per message for efficient local retrieval.",
                },
                "batch_size": {"type": "integer", "minimum": 1, "description": "Embedding batch size."},
                "no_ann": {"type": "boolean", "description": "Skip building the HNSW ANN sidecar index."},
            }
        ),
    },
    {
        "name": "tw_mail_search",
        "title": "Search Mail",
        "description": "Run exact keyword search against indexed mail. Use show before relying on a result as evidence.",
        "inputSchema": schema(
            {
                "query": {"type": "string", "description": "Search query."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "since": {"type": "string", "description": "Inclusive ISO date or datetime."},
                "until": {"type": "string", "description": "Inclusive ISO date or datetime."},
                "mailbox": {"type": "string", "description": "Mailbox name substring."},
                "raw_fts": {"type": "boolean", "description": "Pass query through as raw SQLite FTS syntax."},
            },
            required=["query"],
        ),
    },
    {
        "name": "tw_mail_context",
        "title": "Retrieve Mail Context",
        "description": "Retrieve semantic email context with vector search and optional local reranking.",
        "inputSchema": schema(
            {
                "query": {"type": "string", "description": "Natural language context query."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "candidates": {"type": "integer", "minimum": 1, "maximum": 500},
                "model": {"type": "string", "description": "FastEmbed embedding model name."},
                "reranker_model": {"type": "string", "description": "FastEmbed cross-encoder reranker model name."},
                "no_rerank": {"type": "boolean", "description": "Disable cross-encoder reranking."},
                "no_ann": {"type": "boolean", "description": "Use exact vector scan instead of the HNSW ANN sidecar."},
                "ann_ef": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 2000,
                    "description": "HNSW search breadth. Higher values trade speed for recall.",
                },
                "since": {"type": "string", "description": "Inclusive ISO date or datetime."},
                "until": {"type": "string", "description": "Inclusive ISO date or datetime."},
                "mailbox": {"type": "string", "description": "Mailbox name substring."},
            },
            required=["query"],
        ),
    },
    {
        "name": "tw_mail_show",
        "title": "Show Mail Message",
        "description": "Show one indexed message by doc_id, Message-ID, or source path.",
        "inputSchema": schema(
            {
                "identifier": {"type": "string", "description": "doc_id, Message-ID, or source path."},
                "body": {"type": "boolean", "description": "Include body text."},
                "max_body_chars": {"type": "integer", "minimum": 1, "maximum": 100000},
            },
            required=["identifier"],
        ),
    },
    {
        "name": "tw_mail_reset_cache",
        "title": "Reset tw-mail Cache",
        "description": "Delete only tw-mail's cache database. This never modifies Apple Mail.",
        "inputSchema": schema(
            {
                "confirm": {
                    "type": "string",
                    "description": 'Must equal "reset tw-mail cache" to delete the cache.',
                }
            },
            required=["confirm"],
        ),
    },
]


if __name__ == "__main__":
    raise SystemExit(main())
