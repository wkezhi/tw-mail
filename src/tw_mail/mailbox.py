from __future__ import annotations

import hashlib
import html
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable


MAX_INDEX_BODY_CHARS = 100_000


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip_depth += 1
        if tag in {"br", "p", "div", "li", "tr"}:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip_depth:
            self._skip_depth -= 1
        if tag in {"p", "div", "li", "tr"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


@dataclass(frozen=True)
class ParsedMail:
    doc_id: str
    path: Path
    rel_path: str
    account: str
    mailbox: str
    message_id: str
    subject: str
    from_addr: str
    to_addr: str
    cc_addr: str
    date_header: str
    date_ts: int | None
    body: str
    mtime_ns: int
    size: int


def default_mail_root() -> Path:
    configured = os.environ.get("TW_MAIL_ROOT") or os.environ.get("AGENT_MAIL_ROOT")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Library" / "Mail"


def default_cache_path() -> Path:
    configured = os.environ.get("TW_MAIL_CACHE") or os.environ.get("AGENT_MAIL_CACHE")
    if configured:
        return Path(configured).expanduser()
    cache_root = os.environ.get("XDG_CACHE_HOME")
    if cache_root:
        return Path(cache_root).expanduser() / "tw-mail" / "index.sqlite"
    return Path.home() / "Library" / "Caches" / "tw-mail" / "index.sqlite"


def mail_versions(mail_root: Path) -> list[Path]:
    versions = [p for p in mail_root.glob("V*") if p.is_dir()]

    def key(path: Path) -> tuple[int, str]:
        suffix = path.name[1:]
        return (int(suffix) if suffix.isdigit() else -1, path.name)

    return sorted(versions, key=key)


def latest_mail_version(mail_root: Path) -> Path | None:
    versions = mail_versions(mail_root)
    return versions[-1] if versions else None


def iter_emlx_paths(mail_root: Path, all_versions: bool = False) -> Iterable[Path]:
    roots = mail_versions(mail_root) if all_versions else []
    if not all_versions:
        latest = latest_mail_version(mail_root)
        roots = [latest] if latest else []
    for root in roots:
        yield from root.rglob("*.emlx")


def parse_emlx(path: Path, mail_root: Path | None = None, max_body_chars: int | None = MAX_INDEX_BODY_CHARS) -> ParsedMail:
    raw = path.read_bytes()
    message_bytes = _extract_rfc822_bytes(raw)
    message = BytesParser(policy=policy.default).parsebytes(message_bytes)
    body = extract_body_text(message)
    if max_body_chars is not None:
        body = body[:max_body_chars]

    stat = path.stat()
    root = mail_root or default_mail_root()
    rel_path = _relative_path(path, root)
    return ParsedMail(
        doc_id=doc_id_for_path(rel_path),
        path=path,
        rel_path=rel_path,
        account=_account_for_path(path),
        mailbox=_mailbox_for_path(path),
        message_id=_header(message, "Message-ID"),
        subject=_header(message, "Subject"),
        from_addr=_header(message, "From"),
        to_addr=_header(message, "To"),
        cc_addr=_header(message, "Cc"),
        date_header=_header(message, "Date"),
        date_ts=_date_ts(_header(message, "Date")),
        body=normalize_text(body),
        mtime_ns=stat.st_mtime_ns,
        size=stat.st_size,
    )


def doc_id_for_path(rel_path: str) -> str:
    return hashlib.sha256(rel_path.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def extract_body_text(message: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if message.is_multipart():
        for part in message.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            if disposition == "attachment":
                continue
            content_type = part.get_content_type()
            text = _part_text(part)
            if not text:
                continue
            if content_type == "text/plain":
                plain_parts.append(text)
            elif content_type == "text/html":
                html_parts.append(html_to_text(text))
    else:
        content_type = message.get_content_type()
        text = _part_text(message)
        if content_type == "text/html":
            html_parts.append(html_to_text(text))
        else:
            plain_parts.append(text)

    return "\n\n".join(plain_parts or html_parts)


def html_to_text(value: str) -> str:
    extractor = _HTMLTextExtractor()
    extractor.feed(value)
    return html.unescape(extractor.text())


def normalize_text(value: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", value).strip()


def _extract_rfc822_bytes(raw: bytes) -> bytes:
    first_newline = raw.find(b"\n")
    if first_newline == -1:
        return raw
    first_line = raw[:first_newline].strip()
    rest = raw[first_newline + 1 :]
    if first_line.isdigit():
        expected = int(first_line)
        if 0 < expected <= len(rest):
            return rest[:expected]
    return rest


def _part_text(part: Message) -> str:
    try:
        content = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    return content if isinstance(content, str) else ""


def _header(message: Message, name: str) -> str:
    value = message.get(name, "")
    return str(value).strip()


def _date_ts(value: str) -> int | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _relative_path(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())


def _account_for_path(path: Path) -> str:
    parts = path.parts
    for idx, part in enumerate(parts):
        if re.fullmatch(r"V\d+", part) and idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _mailbox_for_path(path: Path) -> str:
    for part in reversed(path.parts):
        if part.endswith(".mbox"):
            return part[:-5]
    return ""


def iso_from_ts(value: int | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
