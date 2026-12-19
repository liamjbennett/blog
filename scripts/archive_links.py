#!/usr/bin/env python3
"""Find Wayback captures for published posts and weeknotes.

Run from any directory: python3 scripts/archive_links.py [content/path.md ...]
Only published posts and weeknotes are scanned. The resulting data file is
used by the Markdown link render hook. Warnings identify links that need manual
attention; network errors cause a nonzero exit. Confirmed matches are saved
as they are found, so a stopped run can be resumed with the same command.
IMDb, Goodreads and youtu.be links use the closest capture regardless of age;
other links require a capture within one calendar month of the post date.
"""

import argparse
import calendar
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
USER_AGENT = "liamjbennett-blog-archive-maintenance/1.0"
WAYBACK_HOST = "web.archive.org"
CLOSEST_CAPTURE_DOMAINS = ("imdb.com", "goodreads.com", "youtu.be")


class ServiceUnavailable(RuntimeError):
    pass


def shift_month(day, offset):
    month = day.year * 12 + day.month - 1 + offset
    year, month = divmod(month, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def in_window(post_date, timestamp):
    if len(timestamp) != 14 or not timestamp.isascii() or not timestamp.isdigit():
        raise ValueError(f"Invalid Internet Archive timestamp: {timestamp!r}")
    capture_date = datetime.strptime(timestamp, "%Y%m%d%H%M%S").date()
    return shift_month(post_date, -1) <= capture_date <= shift_month(post_date, 1)


def is_wayback(url):
    return (urlsplit(url).hostname or "").lower() == WAYBACK_HOST


def use_closest_capture(url):
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in CLOSEST_CAPTURE_DOMAINS)


def valid_capture(url, post_date, timestamp):
    within_window = in_window(post_date, timestamp)
    return within_window or use_closest_capture(url)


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


def rendered_pages(paths, *, include_unpublished=False):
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
        datetime.strptime(timestamp, "%Y%m%d%H%M%S")
    except ValueError as error:
        raise RuntimeError(f"Invalid Internet Archive timestamp: {timestamp!r}") from error
    return {"timestamp": timestamp, "url": url.replace("http://", "https://", 1)}


def find_snapshot(url, post_date):
    url = urldefrag(url).url

    def lookup(day, time="000000"):
        return request_json(
            "https://archive.org/wayback/available",
            {"url": url, "timestamp": day.strftime("%Y%m%d") + time},
        )

    nearest = lookup(post_date)
    if nearest is None:
        nearest = request_json("https://archive.org/wayback/available", {"url": url})
        if nearest is not None and use_closest_capture(url):
            raise RuntimeError(f"Internet Archive could not find a date-specific closest capture for {url}.")
    if nearest is None or valid_capture(url, post_date, nearest["timestamp"]):
        return nearest, nearest is not None
    # Calendar-month windows may have different lengths on either side.
    for boundary, time in ((shift_month(post_date, -1), "000000"), (shift_month(post_date, 1), "235959")):
        candidate = lookup(boundary, time)
        if candidate and in_window(post_date, candidate["timestamp"]):
            return candidate, True
    return nearest, False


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
        datetime.strptime(segments[2], "%Y%m%d%H%M%S")
    except ValueError as error:
        raise RuntimeError(f"Internet Archive returned an invalid capture timestamp for {url}.") from error
    return {"url": capture_url, "timestamp": segments[2]}


def process_url(url, dates):
    capture = None
    capture_error = None
    for post_date, paths in dates.items():
        try:
            snapshot, valid = find_snapshot(url, post_date)
            warning = None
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
                valid = valid_capture(url, post_date, snapshot["timestamp"])
                if not valid:
                    warning = "new capture is outside the date window"
            elif not valid:
                warning = f"only out-of-window captures found (closest: {snapshot['timestamp']})"
            if valid and urlsplit(url).fragment:
                snapshot = {**snapshot, "url": urldefrag(snapshot["url"]).url + "#" + urlsplit(url).fragment}
            yield post_date, paths, snapshot if valid else None, warning, None
        except ServiceUnavailable as error:
            raise ServiceUnavailable(f"{url}: {error}") from error
        except RuntimeError as error:
            yield post_date, paths, None, None, str(error)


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
        data = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
        if not isinstance(data, dict):
            raise RuntimeError("Wayback data must be a JSON object.")
        pending = {}
        errors = 0
        for path, post_date, url, rendered_by_hook in published_links(set(args.paths)):
            host = (urlsplit(url).hostname or "").lower()
            if host == "www.liamjbennett.me":
                continue
            if is_wayback(url):
                print(f"Warning: {path}: existing Wayback link needs manual review: {url}", file=sys.stderr)
                continue
            if not rendered_by_hook:
                print(f"Warning: {path}: link bypasses the Markdown render hook: {url}", file=sys.stderr)
                continue
            existing = data.get(post_date.isoformat(), {}).get(url)
            if (existing and valid_capture(url, post_date, existing["timestamp"])
                    and (not use_closest_capture(url) or existing.get("closest_to_post_date") is True)):
                continue
            pending.setdefault(url, {}).setdefault(post_date, set()).add(path)
        for url, dates in pending.items():
            for post_date, paths, snapshot, warning, error in process_url(url, dates):
                for path in sorted(paths):
                    if warning:
                        print(f"Warning: {path}: {warning}: {url}", file=sys.stderr, flush=True)
                    if error:
                        errors += 1
                        print(f"Error: {path}: {url}: {error}", file=sys.stderr, flush=True)
                if snapshot:
                    if use_closest_capture(url):
                        snapshot = {**snapshot, "closest_to_post_date": True}
                    data.setdefault(post_date.isoformat(), {})[url] = snapshot
                    write_data(data)
                    print(f"Archived: {', '.join(sorted(paths))}: {url}", flush=True)
        return 1 if errors else 0
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
