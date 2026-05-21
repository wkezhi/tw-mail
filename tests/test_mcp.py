from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tw_mail.index import index_mail
from tw_mail.mcp import TwMailMCPServer


SAMPLE_RFC822 = b"""Message-ID: <mcp-sample@example.test>
Date: Wed, 20 May 2026 10:30:00 -0700
From: Vendor <vendor@example.test>
To: User <user@example.test>
Subject: MCP searchable fixture
Content-Type: text/plain; charset=utf-8

This synthetic message is searchable through the MCP interface.
"""


class MCPTests(unittest.TestCase):
    def test_initialize_tools_list_and_search_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Mail"
            cache = Path(tmp) / "cache.sqlite"
            message_path = root / "V10" / "ACCOUNT" / "Inbox.mbox" / "Data" / "Messages" / "1.emlx"
            message_path.parent.mkdir(parents=True)
            message_path.write_bytes(str(len(SAMPLE_RFC822)).encode() + b"\n" + SAMPLE_RFC822)
            index_mail(root, cache)

            server = TwMailMCPServer(mail_root=root, cache=cache)
            init = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                }
            )
            tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            search = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "tw_mail_search", "arguments": {"query": "searchable"}},
                }
            )

            self.assertEqual(init["result"]["serverInfo"]["name"], "tw-mail")
            self.assertIn("tools", tools["result"])
            self.assertFalse(search["result"]["isError"])
            self.assertEqual(search["result"]["structuredContent"]["results"][0]["subject"], "MCP searchable fixture")


if __name__ == "__main__":
    unittest.main()

