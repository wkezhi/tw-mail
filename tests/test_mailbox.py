from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tw_mail.index import get_message, index_mail, search_messages
from tw_mail.mailbox import parse_emlx


SAMPLE_RFC822 = b"""Message-ID: <sample-1@example.test>
Date: Wed, 20 May 2026 10:30:00 -0700
From: Sender <sender@example.test>
To: Recipient <recipient@example.test>
Subject: Renewal invoice for testing
Content-Type: text/plain; charset=utf-8

This is a synthetic renewal invoice message.
It contains no real personal data.
"""


class MailboxTests(unittest.TestCase):
    def test_parse_emlx_plain_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Mail"
            message_path = root / "V10" / "ACCOUNT" / "Inbox.mbox" / "Data" / "Messages" / "1.emlx"
            message_path.parent.mkdir(parents=True)
            message_path.write_bytes(str(len(SAMPLE_RFC822)).encode() + b"\n" + SAMPLE_RFC822 + b"\n<?xml version=\"1.0\"?>")

            parsed = parse_emlx(message_path, mail_root=root)

            self.assertEqual(parsed.subject, "Renewal invoice for testing")
            self.assertEqual(parsed.mailbox, "Inbox")
            self.assertIn("synthetic renewal invoice", parsed.body)

    def test_index_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Mail"
            cache = Path(tmp) / "cache.sqlite"
            message_path = root / "V10" / "ACCOUNT" / "Inbox.mbox" / "Data" / "Messages" / "1.emlx"
            message_path.parent.mkdir(parents=True)
            message_path.write_bytes(str(len(SAMPLE_RFC822)).encode() + b"\n" + SAMPLE_RFC822)

            stats = index_mail(root, cache)
            results = search_messages("renewal invoice", cache)

            self.assertEqual(stats.indexed, 1)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["subject"], "Renewal invoice for testing")
            self.assertIsNotNone(get_message(results[0]["doc_id"], cache))


if __name__ == "__main__":
    unittest.main()
