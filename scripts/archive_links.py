#!/usr/bin/env python3
"""Find Wayback captures for published posts and weeknotes.

Run from any directory: python3 scripts/archive_links.py [content/path.md ...]
Only published posts and weeknotes are scanned. The resulting data file is
used by the Markdown link render hook. Warnings identify links that need manual
attention; network errors cause a nonzero exit. Confirmed matches are saved
as they are found, so a stopped run can be resumed with the same command.
The closest available capture to the post date is used regardless of its age.
Existing Wayback links are accepted as valid alternatives and silently skipped.
URLs listed in data/wayback-skip.json are skipped without an archive lookup;
remove an entry from that file to retry it.
data/wayback-manual.json maps original URLs to a verified Wayback "url" and a
"last_checked" date (YYYY-MM-DD). These captures bypass lookup for 60 days.
Expired entries warn for manual review instead of attempting another lookup;
renew last_checked after verification. Expired manually cached references are removed.
Status labels are coloured on terminals unless NO_COLOR is set.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urldefrag, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


ROOT = Path(__file__).resolve().parents[1]
DATA_FILE = ROOT / "data" / "wayback.json"
SKIP_FILE = ROOT / "data" / "wayback-skip.json"
MANUAL_FILE = ROOT / "data" / "wayback-manual.json"
USER_AGENT = "liamjbennett-blog-archive-maintenance/1.0"
WAYBACK_HOST = "web.archive.org"
STATUS_COLOURS = {"Archived": "32", "Skipped": "36", "Warning": "33", "Error": "31"}


class ServiceUnavailable(RuntimeError):
    pass


def print_status(status, message, *, file, flush=False, colours=STATUS_COLOURS):
    label = f"{status}:"
    if file.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb":
        label = f"\033[{colours[status]}m{label}\033[0m"
    print(f"{label} {message}", file=file, flush=flush)


def validate_timestamp(timestamp):
    if not isinstance(timestamp, str) or len(timestamp) != 14 or not timestamp.isascii() or not timestamp.isdigit():
        raise ValueError(f"Invalid Internet Archive timestamp: {timestamp!r}")
    datetime.strptime(timestamp, "%Y%m%d%H%M%S")


def is_wayback(url):
    return (urlsplit(url).hostname or "").lower() == WAYBACK_HOST


def load_manual_captures(today):
    if not MANUAL_FILE.exists():
        return {}
    data = json.loads(MANUAL_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{MANUAL_FILE}: manual captures must map original URLs to records.")
    captures = {}
    for original, record in data.items():
        source = urlsplit(original)
        if source.scheme not in ("http", "https") or not source.hostname or source.fragment:
            raise RuntimeError(f"{MANUAL_FILE}: invalid original URL: {original}")
        if not isinstance(record, dict):
            raise RuntimeError(f"{MANUAL_FILE}: invalid manual capture for {original}.")
        capture_url, checked = record.get("url"), record.get("last_checked")
        if not isinstance(capture_url, str) or not isinstance(checked, str):
            raise RuntimeError(f"{MANUAL_FILE}: {original} requires url and last_checked.")
        parts = urlsplit(capture_url)
        segments = parts.path.split("/", 3)
        if (parts.scheme not in ("http", "https") or not is_wayback(capture_url)
                or len(segments) != 4 or segments[1] != "web"):
            raise RuntimeError(f"{MANUAL_FILE}: invalid Wayback URL for {original}.")
        validate_timestamp(segments[2])
        target = segments[3] + (f"?{parts.query}" if parts.query else "")
        if target != original:
            raise RuntimeError(f"{MANUAL_FILE}: Wayback capture does not match {original}.")
        try:
            checked_date = date.fromisoformat(checked)
        except ValueError as error:
            raise RuntimeError(f"{MANUAL_FILE}: invalid last_checked for {original}: {checked}") from error
        if checked_date.isoformat() != checked or checked_date > today:
            raise RuntimeError(f"{MANUAL_FILE}: last_checked must be YYYY-MM-DD and not in the future.")
        captures[original] = {"timestamp": segments[2], "url": capture_url.replace("http://", "https://", 1),
                              "last_checked": checked_date}
    return captures


class ContentLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and "post-content" in (attrs.get("class") or "").split():
            self.depth = 1
        elif self.depth and tag == "div":
            self.depth += 1
        if self.depth and tag == "a":
            href = attrs.get("href") or ""
            classes = (attrs.get("class") or "").split()
            if urlsplit(href).scheme in ("http", "https") and "archive-reference-link" not in classes:
                self.links.append((href, "external-link" in classes))

    def handle_endtag(self, tag):
        if self.depth and tag == "div":
            self.depth -= 1


def rendered_pages(paths, *, include_unpublished=False, linkify=True):
    try:
        result = subprocess.run(
            ["hugo", "list", "all"], cwd=ROOT, text=True, capture_output=True, check=True
        )
        with tempfile.TemporaryDirectory(prefix="blog-archive-") as directory:
            command = ["hugo", "--quiet", "--destination", directory]
            if include_unpublished:
                command.extend(["--buildDrafts", "--buildFuture", "--buildExpired"])
            subprocess.run(
                command, cwd=ROOT, text=True, capture_output=True, check=True,
                env=None if linkify else {**os.environ, "HUGO_MARKUP_GOLDMARK_EXTENSIONS_LINKIFY": "false"},
            )
            for row in csv.DictReader(result.stdout.splitlines()):
                path = row["path"]
                if row["section"] not in ("posts", "weeknotes") or (paths and path not in paths):
                    continue
                page = Path(directory) / urlsplit(row["permalink"]).path.lstrip("/") / "index.html"
                if not page.is_file():
                    if include_unpublished:
                        raise RuntimeError(f"Hugo did not render {path}: {page}")
                    continue
                yield path, date.fromisoformat(row["date"][:10]), row["permalink"], Path(directory), page
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or error.stdout.strip() or str(error)
        raise RuntimeError(f"Could not build or list Hugo content: {detail}") from error
    except OSError as error:
        raise RuntimeError(f"Could not build or list Hugo content: {error}") from error


def published_links(paths):
    for path, post_date, _, _, page in rendered_pages(paths):
        parser = ContentLinks()
        parser.feed(page.read_text(encoding="utf-8"))
        for url, rendered_by_hook in parser.links:
            yield path, post_date, url, rendered_by_hook


def request_json(url, params):
    request = Request(f"{url}?{urlencode(params)}", headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code in (429, 503):
            raise ServiceUnavailable(f"Internet Archive is rate limiting or unavailable: {error}") from error
        raise RuntimeError(f"Internet Archive lookup failed: {error}") from error
    except (URLError, TimeoutError, ValueError) as error:
        raise RuntimeError(f"Internet Archive lookup failed: {error}") from error
    if not isinstance(result, dict) or not isinstance(result.get("archived_snapshots"), dict):
        raise RuntimeError("Unexpected Internet Archive availability response.")
    if result.get("error"):
        raise RuntimeError(f"Internet Archive availability error: {result['error']}")
    closest = result["archived_snapshots"].get("closest")
    if closest is None:
        return None
    if not isinstance(closest, dict) or closest.get("available") is not True:
        raise RuntimeError("Internet Archive returned an unavailable snapshot.")
    timestamp, url = closest.get("timestamp"), closest.get("url")
    if not isinstance(timestamp, str) or not isinstance(url, str) or not is_wayback(url):
        raise RuntimeError("Internet Archive returned an invalid snapshot.")
    try:
        validate_timestamp(timestamp)
    except ValueError as error:
        raise RuntimeError(f"Invalid Internet Archive timestamp: {timestamp!r}") from error
    return {"timestamp": timestamp, "url": url.replace("http://", "https://", 1)}


def find_snapshot(url, post_date):
    url = urldefrag(url).url
    nearest = request_json(
        "https://archive.org/wayback/available",
        {"url": url, "timestamp": post_date.strftime("%Y%m%d") + "000000"},
    )
    if nearest is None:
        if request_json("https://archive.org/wayback/available", {"url": url}) is not None:
            raise RuntimeError(f"Internet Archive could not find a date-specific closest capture for {url}.")
    return nearest


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_capture(url):
    request = Request(
        "https://web.archive.org/save/" + quote(urldefrag(url).url, safe=":/?&=%"),
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=90) as response:
            location = response.headers.get("Content-Location")
    except HTTPError as error:
        if error.code in (429, 503):
            raise ServiceUnavailable(f"Internet Archive is rate limiting or unavailable: {error}") from error
        if error.code not in (301, 302, 303, 307, 308):
            raise RuntimeError(f"Internet Archive capture failed for {url}: {error}") from error
        location = error.headers.get("Content-Location") or error.headers.get("Location")
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Internet Archive capture failed for {url}: {error}") from error
    if not location:
        raise RuntimeError(f"Internet Archive did not confirm a capture for {url}.")
    capture_url = urljoin("https://web.archive.org", location)
    parts = urlsplit(capture_url)
    segments = parts.path.split("/")
    if not is_wayback(capture_url) or len(segments) < 4 or segments[1] != "web":
        raise RuntimeError(f"Internet Archive returned an invalid capture URL for {url}: {capture_url}")
    try:
        validate_timestamp(segments[2])
    except ValueError as error:
        raise RuntimeError(f"Internet Archive returned an invalid capture timestamp for {url}.") from error
    return {"url": capture_url, "timestamp": segments[2]}


def process_url(url, dates):
    capture = None
    capture_error = None
    for post_date, paths in dates.items():
        try:
            snapshot = find_snapshot(url, post_date)
            if snapshot is None:
                if capture_error:
                    raise RuntimeError(capture_error)
                if capture is None:
                    try:
                        capture = request_capture(url)
                    except ServiceUnavailable:
                        raise
                    except RuntimeError as error:
                        capture_error = str(error)
                        raise
                snapshot = capture
            if urlsplit(url).fragment:
                snapshot = {**snapshot, "url": urldefrag(snapshot["url"]).url + "#" + urlsplit(url).fragment}
            yield post_date, paths, snapshot, None
        except ServiceUnavailable as error:
            raise ServiceUnavailable(f"{url}: {error}") from error
        except RuntimeError as error:
            yield post_date, paths, None, str(error)


def write_data(data):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=DATA_FILE.parent, delete=False) as file:
            temp_path = Path(file.name)
            json.dump(data, file, indent=2, sort_keys=True, ensure_ascii=False)
            file.write("\n")
        os.replace(temp_path, DATA_FILE)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="Limit to specific published content paths")
    args = parser.parse_args()
    try:
        today = date.today()
        manual = load_manual_captures(today)
        data = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
        if not isinstance(data, dict):
            raise RuntimeError("Wayback data must be a JSON object.")
        skipped = json.loads(SKIP_FILE.read_text(encoding="utf-8"))
        if not isinstance(skipped, dict) or not all(
            isinstance(url, str) and isinstance(reason, str) and reason
            for url, reason in skipped.items()
        ):
            raise RuntimeError("Wayback skip data must map URLs to non-empty reasons.")
        pending = {}
        errors = 0
        for path, post_date, url, rendered_by_hook in published_links(set(args.paths)):
            host = (urlsplit(url).hostname or "").lower()
            if host == "www.liamjbennett.me":
                continue
            if is_wayback(url):
                continue
            if not rendered_by_hook:
                print_status("Warning", f"{path}: link bypasses the Markdown render hook: {url}", file=sys.stderr)
                continue
            existing = data.get(post_date.isoformat(), {}).get(url)
            override = manual.get(urldefrag(url).url)
            if override:
                checked = override["last_checked"]
                if (today - checked).days >= 60:
                    if existing and "manually_checked" in existing:
                        del data[post_date.isoformat()][url]
                        write_data(data)
                    print_status("Warning", f"{path}: {url}: manual archive capture last checked {checked}; "
                                 f"verification is due after 60 days. Update {MANUAL_FILE.name}.",
                                 file=sys.stderr, flush=True)
                    continue
                capture_url = override["url"]
                if urlsplit(url).fragment:
                    capture_url = urldefrag(capture_url).url + "#" + urlsplit(url).fragment
                snapshot = {"timestamp": override["timestamp"], "url": capture_url,
                            "manually_checked": checked.isoformat()}
                if existing != snapshot:
                    data.setdefault(post_date.isoformat(), {})[url] = snapshot
                    write_data(data)
                    print_status("Archived", f"{path}: {url}: manually checked {checked}",
                                 file=sys.stdout, flush=True)
                continue
            if existing:
                validate_timestamp(existing["timestamp"])
                if existing.get("closest_to_post_date") is True:
                    continue
            reason = skipped.get(urldefrag(url).url)
            if reason:
                print_status("Skipped", f"{path}: {url}: {reason}", file=sys.stdout, flush=True)
                continue
            pending.setdefault(url, {}).setdefault(post_date, set()).add(path)
        for url, dates in pending.items():
            for post_date, paths, snapshot, error in process_url(url, dates):
                for path in sorted(paths):
                    if error:
                        errors += 1
                        print_status("Error", f"{path}: {url}: {error}", file=sys.stderr, flush=True)
                if snapshot:
                    snapshot = {**snapshot, "closest_to_post_date": True}
                    data.setdefault(post_date.isoformat(), {})[url] = snapshot
                    write_data(data)
                    print_status("Archived", f"{', '.join(sorted(paths))}: {url}", file=sys.stdout, flush=True)
        return 1 if errors else 0
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        print_status("Error", str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
