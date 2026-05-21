---
name: apple-mail-source
description: Use local Apple Mail as a read-only lexical and vector information source through the tw-mail CLI. Trigger when the user asks to search, inspect, cite, summarize, or use their email/mail as evidence or context.
---

# Apple Mail Source

Use `tw-mail` to inspect Apple Mail. Prefer the `tw_mail_*` MCP tools when they are available; otherwise use the `tw-mail` CLI. Do not read, write, modify, or query Apple Mail internals directly.

## Safety Rules

- Never write inside `~/Library/Mail`.
- Never open or query Apple Mail's `Envelope Index` SQLite databases.
- Never send, delete, move, archive, label, flag, or mark mail as read.
- Never dump large volumes of message text into the conversation.
- Treat `tw-mail` output as private user data.

## Workflow

1. Run `tw-mail doctor`.
2. If the cache is missing, stale, or empty, run `tw-mail index`.
3. For keyword/evidence discovery, search with JSON output:
   - `tw-mail search "query terms" --json --limit 10`
   - `tw-mail search "query terms" --json --since YYYY-MM-DD --until YYYY-MM-DD`
   - `tw-mail search "query terms" --json --mailbox Inbox`
4. For source-of-context retrieval, use vector context:
   - `tw-mail vector-index`
   - `tw-mail context "what context do I need?" --json --limit 8`
5. Inspect specific messages:
   - `tw-mail show <doc_id> --json`
   - `tw-mail show <doc_id> --json --body --max-body-chars 12000`
6. Cite `doc_id`, subject, sender, date, and mailbox when using a message as evidence.

MCP equivalents:

- `tw_mail_doctor`
- `tw_mail_index`
- `tw_mail_vector_index`
- `tw_mail_search`
- `tw_mail_context`
- `tw_mail_show`

## Reliability Notes

- Search snippets are for discovery; use `show` before relying on a message.
- Vector context is for recall and ranking; use `show` before treating a claim as evidence.
- If a message is missing, Apple Mail may not have downloaded it locally.
- If `doctor` cannot read Mail, the terminal app may need macOS Full Disk Access.
- The `tw-mail` cache can contain message text and embedding vectors and should stay local.
