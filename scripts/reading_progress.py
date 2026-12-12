#!/usr/bin/env python3
"""Print this week's weeknote "book pages read" line from Readwise Books.

Reading sessions from the last seven days are fetched through the Readwise MCP
server, which is the only API that exposes Readwise Books. Readwise records
progress as a fraction of the book, so pages are calculated from the book's
total page count. The start page continues from the last page recorded in the
previous weeknote, and that weeknote's Goodreads link is reused when it is the
same book; otherwise the link is looked up on Goodreads.

The Readwise token is read from READWISE_TOKEN or op://Private/Readwise/token.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


MCP_URL = "https://mcp2.readwise.io/mcp"
OP_REFERENCE = "op://Private/Readwise/token"
GOODREADS = "https://www.goodreads.com"
WEEKNOTES_DIR = Path(__file__).resolve().parents[1] / "content" / "weeknotes"
WEEKNOTE_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})-weeknote-\d+\.md$")
BOOK_LINE = re.compile(
    r"^\* [\d,]+ book pages read \("
    r"(?:\[(?P<linked_title>[^\]]+)\]\((?P<url>[^)\s]+)\)|(?P<title>.+?))"
    r" - p?(?P<start>[\d,]+)-p?(?P<end>[\d,]+)\)(?P<finished> - Finished)?$"
)
SERIES_SUFFIX = re.compile(r"\s*\([^()]*#\s*[\d.]+\)\s*$")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


@dataclass(frozen=True)
class PreviousBook:
    title: str
    url: str | None
    end_page: int
    finished: bool


def get_token() -> str:
    token = os.getenv("READWISE_TOKEN")
    if token:
        return token
    try:
        token = subprocess.check_output(["op", "read", OP_REFERENCE], text=True).strip()
    except FileNotFoundError as error:
        raise RuntimeError("1Password CLI (op) not found.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Could not read the Readwise token from {OP_REFERENCE}.") from error
    if not token:
        raise RuntimeError(f"Empty Readwise token in {OP_REFERENCE}.")
    return token


class ReadwiseMCP:
    """Minimal client for the Readwise MCP server's streamable HTTP transport."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.session_id: str | None = None
        self.next_id = 1
        self._post({
            "jsonrpc": "2.0",
            "id": self._id(),
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "blog-reading-progress", "version": "1.0"},
            },
        })
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def _post(self, message: dict) -> dict | None:
        headers = {
            "Authorization": f"Token {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = Request(MCP_URL, data=json.dumps(message).encode(), headers=headers, method="POST")
        try:
            with urlopen(request, timeout=60) as response:
                self.session_id = response.headers.get("Mcp-Session-Id") or self.session_id
                body = response.read().decode()
        except HTTPError as error:
            raise RuntimeError(f"HTTP {error.code} returned by the Readwise MCP server.") from error
        except (URLError, TimeoutError) as error:
            raise RuntimeError(f"Could not connect to the Readwise MCP server: {error}") from error
        if "id" not in message:
            return None
        return parse_mcp_response(body, message["id"])

    def call(self, tool: str, arguments: dict) -> dict:
        response = self._post({
            "jsonrpc": "2.0",
            "id": self._id(),
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        })
        result = response.get("result") if response else None
        if not isinstance(result, dict):
            raise RuntimeError(f"Readwise {tool} returned no result.")
        if result.get("isError"):
            raise RuntimeError(f"Readwise {tool} failed: {tool_text(result)}")
        data = result.get("structuredContent")
        if data is None:
            try:
                data = json.loads(tool_text(result))
            except json.JSONDecodeError as error:
                raise RuntimeError(f"Readwise {tool} returned invalid JSON.") from error
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected Readwise {tool} response.")
        return data


def parse_mcp_response(body: str, request_id: int) -> dict:
    """Return the JSON-RPC response from a JSON or server-sent events body."""
    candidates = [body]
    candidates += [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
    for candidate in candidates:
        try:
            message = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            if "error" in message:
                raise RuntimeError(f"Readwise MCP error: {message['error']}")
            return message
    raise RuntimeError("No response received from the Readwise MCP server.")


def tool_text(result: dict) -> str:
    content = result.get("content") or []
    return "".join(item.get("text", "") for item in content if isinstance(item, dict))


def list_sessions(client: ReadwiseMCP, since: datetime) -> list[dict]:
    sessions = []
    arguments = {"started_after": since.isoformat(), "order": "started_at", "limit": 1000}
    seen_cursors = set()
    while True:
        data = client.call("books_list_sessions", arguments)
        page = data.get("results")
        if not isinstance(page, list):
            raise RuntimeError("Unexpected Readwise sessions response.")
        sessions.extend(item for item in page if isinstance(item, dict))
        cursor = data.get("next_cursor")
        if not cursor:
            return sessions
        if cursor in seen_cursors:
            raise RuntimeError("Repeated pagination cursor from Readwise.")
        seen_cursors.add(cursor)
        arguments = {**arguments, "cursor": cursor}


def list_books(client: ReadwiseMCP, book_ids: list[int]) -> dict[int, dict]:
    data = client.call("books_list_books", {"ids": book_ids, "limit": len(book_ids)})
    books = data.get("results")
    if not isinstance(books, list):
        raise RuntimeError("Unexpected Readwise books response.")
    return {book["id"]: book for book in books if isinstance(book, dict) and "id" in book}


def clean_title(title: str) -> str:
    return SERIES_SUFFIX.sub("", " ".join(title.split())).strip()


def same_title(first: str, second: str) -> bool:
    first, second = clean_title(first).casefold(), clean_title(second).casefold()
    return first == second or first.split(":")[0].strip() == second.split(":")[0].strip()


def previous_book(weeknotes_dir: Path, before: date) -> PreviousBook | None:
    """Return the book line from the latest weeknote dated before `before`."""
    weeknotes = []
    for path in weeknotes_dir.glob("*/*-weeknote-*.md"):
        match = WEEKNOTE_NAME.match(path.name)
        if match and date.fromisoformat(match.group(1)) < before:
            weeknotes.append(path)
    for path in sorted(weeknotes, key=lambda item: item.name, reverse=True):
        for line in path.read_text().splitlines():
            match = BOOK_LINE.match(line.strip())
            if match:
                return PreviousBook(
                    title=match["linked_title"] or match["title"],
                    url=match["url"],
                    end_page=int(match["end"].replace(",", "")),
                    finished=bool(match["finished"]),
                )
    return None


def author_names(book: dict) -> list[str]:
    author = book.get("author") or (book.get("product") or {}).get("author") or ""
    if isinstance(author, list):
        author = " ".join(str(name) for name in author)
    return [part.casefold() for part in re.findall(r"[\w'-]+", str(author)) if len(part) > 2]


def goodreads_search(query: str) -> list[dict]:
    url = f"{GOODREADS}/book/auto_complete?{urlencode({'format': 'json', 'q': query})}"
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=30) as response:
            results = json.load(response)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    return [item for item in results if isinstance(item, dict) and isinstance(item.get("bookUrl"), str)] \
        if isinstance(results, list) else []


def goodreads_url(title: str, authors: list[str]) -> str | None:
    """Find the best Goodreads match, preferring results by the same author."""
    fallback = None
    for query in (title, " ".join([title, *authors[-1:]])):
        results = goodreads_search(query)
        for result in results:
            result_author = str((result.get("author") or {}).get("name", "")).casefold()
            if not authors or any(name in result_author for name in authors):
                return GOODREADS + result["bookUrl"].split("?")[0]
        if results and fallback is None:
            fallback = GOODREADS + results[0]["bookUrl"].split("?")[0]
    return fallback


def total_pages(book: dict) -> int:
    product = book.get("product") or {}
    for value in (book.get("manual_total_pages"), product.get("num_pages"), product.get("page_count")):
        if isinstance(value, int) and value > 0:
            return value
    raise RuntimeError(f"Readwise has no page count for {clean_title(book.get('title', 'book'))!r}.")


def format_line(pages: int, title: str, url: str | None, start: int, end: int, finished: bool) -> str:
    escaped = re.sub(r"([\\`*_\[\]])", r"\\\1", title)
    book = f"[{escaped}]({url})" if url else escaped
    return f"* {pages} book pages read ({book} - p{start}-{end})" + (" - Finished" if finished else "")


def build_lines(sessions: list[dict], books: dict[int, dict], previous: PreviousBook | None) -> list[str]:
    by_book: dict[int, list[dict]] = {}
    for session in sorted(sessions, key=lambda item: item.get("started_at") or ""):
        if session.get("percent_at_end") is not None:
            by_book.setdefault(session["book_id"], []).append(session)

    lines = []
    for book_id, book_sessions in by_book.items():
        book = books.get(book_id)
        if not book:
            raise RuntimeError(f"Readwise book {book_id} not found.")
        title = clean_title(book.get("title") or (book.get("product") or {}).get("title") or "")
        pages_total = total_pages(book)
        end = round(max(s["percent_at_end"] for s in book_sessions) * pages_total)
        continuing = previous is not None and not previous.finished and same_title(title, previous.title)
        if continuing:
            start, url = previous.end_page, previous.url or goodreads_url(title, author_names(book))
        else:
            start = round(min(s.get("percent_at_start") or 0 for s in book_sessions) * pages_total)
            url = goodreads_url(title, author_names(book))
        pages = max(end - start, 0)
        finished = book.get("status") == "finished" or end >= pages_total
        lines.append(format_line(pages, title, url, start, start + pages, finished))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--weeknotes-dir", type=Path, default=WEEKNOTES_DIR, help="Weeknotes content directory.")
    args = parser.parse_args()
    try:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        client = ReadwiseMCP(get_token())
        sessions = list_sessions(client, now - timedelta(days=7))
        book_ids = sorted({s["book_id"] for s in sessions if isinstance(s.get("book_id"), int)})
        if not book_ids:
            print("No Readwise reading sessions in the last 7 days.", file=sys.stderr)
            return 0
        previous = previous_book(args.weeknotes_dir, now.astimezone().date())
        lines = build_lines(sessions, list_books(client, book_ids), previous)
        print("\n".join(lines))
        return 0
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
