# tw-mail

`tw-mail` is a read-only CLI for letting coding agents use Apple Mail as a local information source without touching Mail's private databases or mutating mail state.

It scans Apple Mail `.emlx` message files from the filesystem, parses RFC 822 email content with Python's standard library, and builds a separate SQLite cache under the user's cache directory. The cache supports exact keyword search with SQLite FTS plus local vector search, HNSW approximate nearest neighbor retrieval, and reranking with small open-source ONNX models through FastEmbed.

Agents query that cache through a small CLI instead of poking around in `~/Library/Mail` directly.

## Why This Exists

Coding agents are useful when they can answer questions from the real information you already have: renewal notices, vendor threads, investor intros, receipts, support messages, contracts, and operational context. Email often has the missing source material.

The risky version is giving an agent broad access to webmail or letting it experiment against Apple Mail internals. Webmail access usually means OAuth tokens, network APIs, rate limits, account-specific permission scopes, and provider-specific behavior. Apple Mail internals include live SQLite indexes and state that Mail owns.

`tw-mail` takes the boring path:

- read message files from disk
- build separate lexical and vector indexes outside Mail
- expose narrow `doctor`, `index`, `vector-index`, `search`, `context`, and `show` commands
- make agents cite message metadata instead of editing or moving mail
- never write inside the Apple Mail library

## Why Filesystem Mail Beats Webmail for Agents

Filesystem access has practical advantages for local agents:

- Local-first: no OAuth app, browser session, API token, or hosted integration is required.
- Provider-neutral: Apple Mail already aggregates Gmail, iCloud, Exchange, IMAP, and other accounts into one local store.
- Offline-capable: downloaded mail remains searchable without network access.
- Stable evidence: `.emlx` files preserve original headers and message content in a parseable format.
- Lower blast radius: the tool reads files and writes only its own cache, not labels, flags, drafts, or server-side mail state.
- Better agent ergonomics: agents use deterministic CLI commands and ranked context retrieval instead of brittle web UI automation.
- Less API drift: filesystem parsing is simpler than tracking changing webmail APIs and permission models.

The tradeoff is that only locally downloaded messages can be indexed. If Apple Mail has not downloaded a message body, `tw-mail` cannot invent it. Open Mail and let the relevant mailbox sync first.

## Safety Model

Hard rules:

- `tw-mail` never writes to `~/Library/Mail`.
- `tw-mail` never opens or updates Apple Mail's `Envelope Index` SQLite databases.
- `tw-mail` never sends, deletes, moves, archives, labels, marks read, or flags mail.
- The only persistent write is the tool's own cache, by default:

```sh
~/Library/Caches/tw-mail/index.sqlite
```

That cache can contain message text and embedding vectors. Treat it as private local data. Delete it with:

```sh
tw-mail reset
```

## Install

From GitHub:

```sh
python3 -m pip install --user "git+https://github.com/wkezhi/tw-mail.git"
```

From a checkout:

```sh
python3 -m pip install --user -e .
```

Then verify:

```sh
tw-mail doctor
```

macOS may require Full Disk Access for your terminal app before anything can read `~/Library/Mail`.

## Usage

Find Apple Mail and count candidate messages:

```sh
tw-mail doctor
```

Build or refresh the local search cache:

```sh
tw-mail index
```

Build or refresh the local vector cache:

```sh
tw-mail vector-index
```

`vector-index` also builds a small HNSW sidecar next to the SQLite cache for fast semantic retrieval. Use `--no-ann` to skip the sidecar and keep only the exact vector scan fallback.

For an initial smoke test:

```sh
tw-mail index --limit 100
tw-mail vector-index --limit 100
```

For large mailboxes, the index stores the first 20,000 body characters by default and commits every 1,000 messages. Vector indexing caps each message at 24 chunks by default. `tw-mail show --body --max-body-chars ...` re-reads the source `.emlx` when deeper inspection is needed.

Search:

```sh
tw-mail search "invoice renewal" --limit 10
tw-mail search "from:example.com" --json
tw-mail search "policy" --since 2026-01-01 --mailbox Inbox
```

Retrieve semantic context, with vector search followed by local reranking:

```sh
tw-mail context "what did this vendor say about renewal timing?" --limit 8
tw-mail context "messages about SOC 2 and security review" --json
tw-mail context "intro from seed investor" --since 2026-01-01 --mailbox Inbox
```

`context` uses the HNSW ANN sidecar automatically when it is present and fresh, then falls back to an exact NumPy vector scan when the sidecar is missing or stale. Use `--no-ann` to force exact search, or `--ann-ef` to raise/lower the HNSW search breadth.

Show one result:

```sh
tw-mail show <doc_id>
tw-mail show <doc_id> --json
tw-mail show <doc_id> --body --max-body-chars 12000
```

Reset the cache:

```sh
tw-mail reset
```

## MCP Server

`tw-mail` ships a dependency-free stdio MCP server. It exposes the same safe surface as the CLI:

- `tw_mail_doctor`
- `tw_mail_index`
- `tw_mail_vector_index`
- `tw_mail_search`
- `tw_mail_context`
- `tw_mail_show`
- `tw_mail_reset_cache`

Run it directly:

```sh
tw-mail-mcp
```

Or through the main CLI:

```sh
tw-mail mcp
```

Codex:

```sh
codex mcp add tw-mail -- tw-mail-mcp
```

Claude Code:

```sh
claude mcp add --scope user tw-mail -- tw-mail-mcp
```

OpenCode config:

```json
{
  "mcp": {
    "tw-mail": {
      "type": "local",
      "command": ["tw-mail-mcp"],
      "enabled": true
    }
  }
}
```

The MCP server follows the same safety model as the CLI: it writes only to the `tw-mail` cache and never writes inside `~/Library/Mail`.

## Agent Skills

This repo includes reusable instructions:

- `skills/apple-mail-source/SKILL.md` for Codex, Claude Code, and Pi-style skill loaders.
- `instructions/opencode/apple-mail-source.md` for OpenCode's instruction list.

Install them locally:

```sh
scripts/install-agent-instructions.sh
```

The installer copies the skill into common local agent config directories, adds the OpenCode instruction file to `~/.config/opencode/opencode.json` when that config exists, and best-effort configures the `tw-mail` MCP server for Codex, Claude Code, and OpenCode.

## Agent Usage Contract

Agents should:

1. Run `tw-mail doctor`.
2. Run `tw-mail index` if the cache is missing or stale.
3. Run `tw-mail vector-index` when semantic recall is needed.
4. Use `tw-mail search ... --json` for exact discovery.
5. Use `tw-mail context ... --json` for ranked context retrieval.
6. Use `tw-mail show <doc_id> --json` for evidence.
7. Cite `doc_id`, subject, sender, date, and mailbox when using a message as a source.

When MCP is available, agents should prefer the equivalent `tw_mail_*` MCP tools over shelling out because the structured results are easier to validate and less likely to flood the conversation.

Agents must not:

- edit files under `~/Library/Mail`
- query Apple Mail's live SQLite databases
- use shell pipelines that dump huge volumes of private mail into context
- infer facts from snippets when `show` is needed
- send or modify mail through another channel as part of this tool

## Configuration

Environment variables:

- `TW_MAIL_ROOT`: override Apple Mail root. Default: `~/Library/Mail`.
- `TW_MAIL_CACHE`: override cache database path. Default: platform cache directory.

The older `AGENT_MAIL_ROOT` and `AGENT_MAIL_CACHE` names are also accepted as aliases.

Examples:

```sh
TW_MAIL_ROOT=/Volumes/Backup/Mail tw-mail index
TW_MAIL_CACHE=/tmp/tw-mail.sqlite tw-mail search "receipt"
```

## Local Models

`tw-mail` uses lightweight open-source models through FastEmbed:

- Embeddings: `BAAI/bge-small-en-v1.5`
- Reranking: `Xenova/ms-marco-MiniLM-L-6-v2`
- ANN retrieval: `hnswlib` with cosine distance over locally stored embeddings

The first vector command may download model files into the normal Hugging Face/FastEmbed cache on the local machine. After that, search runs in-process with no server and no mailbox data sent to an external API.

The model choices are intentionally small enough for local agent workflows while still giving much better recall than keyword search alone. You can override them:

```sh
tw-mail vector-index --model BAAI/bge-small-en-v1.5
tw-mail context "question" --model BAAI/bge-small-en-v1.5 --reranker-model Xenova/ms-marco-MiniLM-L-6-v2
```

## How It Works

Apple Mail stores local message bodies as `.emlx` files. Each `.emlx` file starts with a byte count followed by the RFC 822 message. `tw-mail` reads that RFC 822 payload, extracts headers and text bodies, and stores normalized search records in its own SQLite database.

Search uses SQLite FTS5 when available and falls back to `LIKE` search if FTS5 is unavailable. The original `.emlx` path is retained in the cache so `show` can re-parse the source message when needed.

Vector retrieval is a second stage:

1. `tw-mail vector-index` chunks indexed messages into compact context blocks.
2. Each chunk is embedded locally and stored as a normalized float32 vector in SQLite.
3. `tw-mail vector-index` writes a model-specific HNSW ANN sidecar under `index.sqlite.ann/`.
4. `tw-mail context` embeds the query, retrieves nearest chunks from the ANN sidecar when it is fresh, and falls back to an exact NumPy vector scan otherwise.
5. By default, top vector candidates are reranked locally with a small cross-encoder before being returned to the agent.

This gives agents a TrueMemory-style source of context over email: installable, local, citation-friendly, and usable through shell commands.

## Limitations

- Attachments are not indexed.
- HTML mail is converted to rough text.
- Messages not downloaded by Apple Mail are unavailable.
- Extremely large message bodies are truncated in the index, though `show --body` can read more from source.
- Vector search is designed for local personal mail, not multi-tenant server search. HNSW ANN retrieval is fast, but highly restrictive date/mailbox filters may require a broader candidate search.
- First vector use may need internet access to download open-source model files.
- This is a local evidence/search tool, not a mail client.

## Development

Run tests:

```sh
python3 -m unittest discover -s tests -v
```

Run from source without installing:

```sh
python3 -m tw_mail.cli doctor
```
