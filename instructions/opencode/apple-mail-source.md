# Apple Mail Source

Use `tw-mail` when the user asks to search, inspect, cite, summarize, or use their email/mail as evidence or context. Prefer the `tw_mail_*` MCP tools when they are available; otherwise use the CLI.

Safety rules:

- Never write inside `~/Library/Mail`.
- Never open or query Apple Mail's `Envelope Index` SQLite databases.
- Never send, delete, move, archive, label, flag, or mark mail as read.
- Never dump large volumes of message text into the conversation.
- Treat `tw-mail` output as private user data.

Workflow:

1. Run `tw-mail doctor`.
2. If needed, run `tw-mail index`.
3. Discover exact matches with `tw-mail search "query terms" --json --limit 10`.
4. Retrieve semantic context with `tw-mail vector-index` then `tw-mail context "question" --json --limit 8`.
5. Verify with `tw-mail show <doc_id> --json` or `tw-mail show <doc_id> --json --body --max-body-chars 12000`.
6. Cite `doc_id`, subject, sender, date, and mailbox when using a message as evidence.

Search snippets and vector chunks are for discovery only. Use `show` before relying on a message.
