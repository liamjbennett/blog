#!/usr/bin/env python3
"""Check links in posts and weeknotes, including drafts and expired content.

Run from any directory: python3 scripts/check_dead_links.py [content/path.md ...]
Use --fix to replace links returning HTTP 404, timing out, or failing DNS lookup
with the closest Internet Archive capture to each post's date, and update links that follow
HTTP 308 redirects to a working final URL. Links that cannot be safely
rewritten or have no verifiable destination remain reported for manual review.
Internal links and fragments are checked against a temporary Hugo build.
If an internal path is absent, the deployed site is checked for redirects.
HTTP links are checked once per URL, except archive.org links, which are ignored.
External fragments and non-HTTP links cannot be checked. Exit 1 if a link is
dead or could not be verified.
Status labels are coloured on terminals unless NO_COLOR is set.
Plain-text URLs are ignored; explicit Markdown links, autolinks, and HTML anchors
are checked.
External checks use two workers, paced requests, and standard Accept headers.
GET requests omit Range; persistent HTTP 403 responses get one delayed retry.
Manually verified hostnames in data/dead-link-exclusions.json are skipped for
60 days after their last-checked date. The file maps exact hostnames (no scheme
or path) to YYYY-MM-DD dates, for example {"www.example.com": "2026-12-20"}.
Subdomains need their own entries. Expired entries are checked normally.
HTTP 403 responses for non-excluded hosts remain Unchanged; no browser is opened.
"""

import argparse
import html
import json
import os
import re
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time
from http.client import HTTPException
from html.parser import HTMLParser
from pathlib import Path
from socket import gaierror
from time import sleep
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urldefrag, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

import archive_links
from archive_links import rendered_pages


USER_AGENT = "liamjbennett-blog-link-checker/1.0"
TIMEOUT = 15
CDX_URL = "https://web.archive.org/cdx/search/cdx"
STATUS_LABELS = {"DEAD": "Dead", "UNCHECKED": "Unchanged", "FIXED": "Fixed", "SKIPPED": "Skipped"}
STATUS_COLOURS = {"Dead": "31", "Unchanged": "33", "Fixed": "32", "Skipped": "36"}


class ExternalResult(NamedTuple):
    kind: str
    detail: str
    fixable: bool


def is_archive_url(url):
    host = (urlsplit(url).hostname or "").rstrip(".")
    return host == "archive.org" or host.endswith(".archive.org")


class ArchiveRedirect(Exception):
    pass


class UnsafeRedirect(Exception):
    pass


class SkipArchiveRedirects(HTTPRedirectHandler):
    http_error_308 = HTTPRedirectHandler.http_error_302

    def __init__(self):
        super().__init__()
        self.saw_308 = False
        self.redirect_fragment = None

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if is_archive_url(newurl):
            raise ArchiveRedirect
        if code == 308 or self.saw_308:
            parts = urlsplit(newurl)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                raise UnsafeRedirect
        if code == 308:
            self.saw_308 = True
        location = headers.get("Location") or headers.get("URI") or ""
        if "#" in location:
            self.redirect_fragment = urlsplit(newurl).fragment
        # Python before 3.11 lacks 308 support; 307 has the same method semantics.
        redirected = super().redirect_request(
            request, fp, 307 if code == 308 else code, msg, headers, newurl
        )
        if redirected is not None and request.get_method() == "HEAD":
            redirected.method = "HEAD"
        return redirected


class PageLinks(HTMLParser):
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
        if self.depth and tag == "a" and attrs.get("href") is not None:
            self.links.append(attrs["href"])

    def handle_endtag(self, tag):
        if self.depth and tag == "div":
            self.depth -= 1


class PageAnchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.anchors.add(attrs["id"])
        if tag == "a" and attrs.get("name"):
            self.anchors.add(attrs["name"])


def check_local(url, root, anchor_cache):
    parts = urlsplit(url)
    target = (root / unquote(parts.path).lstrip("/")).resolve()
    if not target.is_relative_to(root.resolve()):
        return "UNCHECKED", "path escapes the Hugo output directory"
    if target.is_dir():
        target /= "index.html"
    if not target.is_file():
        return "REMOTE", "not found in the Hugo output"
    if parts.fragment:
        if target.suffix.lower() not in (".html", ".htm"):
            return "UNCHECKED", "cannot verify a fragment in a non-HTML file"
        if target not in anchor_cache:
            parser = PageAnchors()
            try:
                parser.feed(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as error:
                return "UNCHECKED", f"could not read target page: {error}"
            anchor_cache[target] = parser.anchors
        if unquote(parts.fragment) not in anchor_cache[target]:
            return "DEAD", "fragment not found in the Hugo output"
    return None


def check_external(url):
    for attempt, (method, delay) in enumerate((("HEAD", 0.5), ("GET", 1), ("GET", 2))):
        sleep(delay)
        redirects = SkipArchiveRedirects()
        opener = build_opener(redirects)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        }
        try:
            request = Request(url, headers=headers, method=method)
            with opener.open(request, timeout=TIMEOUT) as response:
                status = response.status
                if 200 <= status < 300 and redirects.saw_308:
                    final = urldefrag(response.geturl()).url
                    parts = urlsplit(final)
                    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                        return ExternalResult("UNCHECKED", "unsafe HTTP 308 redirect destination", False)
                    if redirects.redirect_fragment is not None:
                        final += "#" + redirects.redirect_fragment
                    return ExternalResult("REDIRECT", final, True)
            if 200 <= status < 400:
                return None
            return ExternalResult("UNCHECKED", f"HTTP {status}", False)
        except ArchiveRedirect:
            return None
        except UnsafeRedirect:
            return ExternalResult("UNCHECKED", "unsafe HTTP 308 redirect destination", False)
        except HTTPError as error:
            status = error.code
            detail = f"HTTP {status}"
            if status == 308:
                headers = error.headers or {}
                if not (headers.get("Location") or headers.get("URI")):
                    detail += "; redirect destination missing"
                elif "infinite loop" in str(error).lower():
                    detail += "; redirect loop"
            error.close()
            if method == "HEAD" or (status == 403 and attempt < 2):
                continue
            return ExternalResult("DEAD" if status in (404, 410) else "UNCHECKED",
                                  detail, status == 404)
        except (URLError, TimeoutError, OSError, ValueError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            return ExternalResult("UNCHECKED", str(error), isinstance(reason, (TimeoutError, gaierror)))
    raise RuntimeError(f"No HTTP result for {url}")


def load_exclusions(today):
    path = archive_links.ROOT / "data" / "dead-link-exclusions.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path}: exclusions must map hostnames to YYYY-MM-DD dates")
    exclusions = {}
    seen = set()
    for host, checked in data.items():
        normalized = host.lower().rstrip(".")
        labels = normalized.split(".")
        if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", normalized)
                or len(normalized) > 253
                or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                       for label in labels)):
            raise RuntimeError(f"{path}: invalid hostname {host!r}; use no scheme, port, or path")
        if normalized in seen:
            raise RuntimeError(f"{path}: duplicate hostname {host!r}")
        seen.add(normalized)
        if not isinstance(checked, str):
            raise RuntimeError(f"{path}: last-checked date for {host!r} must be YYYY-MM-DD")
        try:
            checked_date = date.fromisoformat(checked)
        except ValueError as error:
            raise RuntimeError(f"{path}: invalid last-checked date for {host!r}: {checked!r}") from error
        if checked_date.isoformat() != checked or checked_date > today:
            raise RuntimeError(f"{path}: last-checked date for {host!r} must be YYYY-MM-DD and not in the future")
        if (today - checked_date).days < 60:
            exclusions[normalized] = checked_date
    return exclusions


def closest_archive(url, post_date):
    timestamp = datetime.combine(post_date, time.min)
    candidates = []
    for boundary, limit in (("to", "-1"), ("from", "1")):
        params = {
            "url": url,
            "output": "json",
            "fl": "timestamp,statuscode,mimetype",
            "filter": "statuscode:^(200|-)$",
            boundary: timestamp.strftime("%Y%m%d%H%M%S"),
            "limit": limit,
        }
        request = Request(f"{CDX_URL}?{urlencode(params)}", headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read()
            rows = json.loads(body) if body.strip() else []
            if not isinstance(rows, list) or (rows and rows[0] != ["timestamp", "statuscode", "mimetype"]):
                raise ValueError("unexpected archive index response")
            for row in rows[1:]:
                if not isinstance(row, list) or len(row) != 3:
                    raise ValueError("invalid archive index record")
                captured, status, mime = row
                archive_links.validate_timestamp(captured)
                capture_date = datetime.strptime(captured, "%Y%m%d%H%M%S")
                if (boundary == "to" and capture_date > timestamp) or (
                    boundary == "from" and capture_date < timestamp
                ):
                    raise ValueError("archive index returned a capture outside the requested range")
                if status != "200" and not (status == "-" and mime == "warc/revisit"):
                    raise ValueError("unexpected archive index status")
                candidates.append(captured)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, HTTPException) as error:
            raise RuntimeError(f"Internet Archive lookup failed: {error}") from error
    if not candidates:
        return None
    nearest = min(candidates, key=lambda value: (
        abs(datetime.strptime(value, "%Y%m%d%H%M%S") - timestamp), value,
    ))
    archived = f"https://web.archive.org/web/{nearest}/{url}"
    for method in ("HEAD", "GET"):
        headers = {"User-Agent": USER_AGENT}
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        request = Request(archived, headers=headers, method=method)
        try:
            with urlopen(request, timeout=30) as response:
                if not 200 <= response.status < 300 or not archive_links.is_wayback(response.geturl()):
                    raise RuntimeError("archive capture did not return an archived page")
            break
        except HTTPError as error:
            error.close()
            if method == "HEAD" and error.code in (405, 501):
                continue
            raise RuntimeError(f"Internet Archive capture could not be verified: {error}") from error
        except (URLError, TimeoutError, OSError, ValueError, HTTPException) as error:
            raise RuntimeError(f"Internet Archive capture could not be verified: {error}") from error
    return archived


INLINE_LINK = re.compile(
    r'(?<!\\)(?P<image>!)?\[(?:\\.|[^\[\]\\\r\n])*\]\([ \t]*'
    r'(?:<(?P<angle>[^<>\r\n]+)>|(?P<bare>(?:\\.|[^\s()<>\\]|\((?:\\.|[^()\\])*\))+))'
    r'(?:[ \t\r\n]+(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\((?:\\.|[^()\\])*\)))?'
    r'[ \t\r\n]*\)'
)
REFERENCE_DEFINITION = re.compile(
    r'(?m)^ {0,3}\[(?P<label>(?:\\.|[^\[\]\\\r\n])+)\]:[ \t]*'
    r'(?:<(?P<angle>[^<>\r\n]+)>|(?P<bare>(?:\\.|[^\s()<>\\]|\((?:\\.|[^()\\])*\))+))'
    r'(?=[ \t\r\n]|$)[^\r\n]*'
)
REFERENCE_LINK = re.compile(
    r'(?<![!\\])\[(?P<label>(?:\\.|[^\[\]\\\r\n])+)\]'
    r'(?:\[(?P<reference>(?:\\.|[^\[\]\\\r\n])*)\])?(?!\()'
)
REFERENCE_IMAGE = re.compile(
    r'(?<!\\)!\[(?P<label>(?:\\.|[^\[\]\\\r\n])*)\]'
    r'(?:\[(?P<reference>(?:\\.|[^\[\]\\\r\n])*)\])?'
)
HTML_LINK = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*(?:"(?P<double>[^"]*)"|\'(?P<single>[^\']*)\')[^>]*>',
    re.IGNORECASE,
)
AUTOLINK = re.compile(r'(?<![\w(="\'])<(?P<url>https?://[^<>\s]+)>', re.IGNORECASE)


def masked_markdown(source):
    masked = list(source)

    def hide(start, end):
        for index in range(start, end):
            if masked[index] not in "\r\n":
                masked[index] = " "

    front_matter = re.match(r'\A(?:---|\+\+\+)[ \t]*\r?\n.*?\r?\n(?:---|\+\+\+)[ \t]*(?:\r?\n|\Z)',
                            source, re.DOTALL)
    if front_matter:
        hide(*front_matter.span())
    fence = None
    offset = 0
    for line in source.splitlines(keepends=True):
        marker = re.match(r'(?: {0,3}>[ \t]?)* {0,3}(`{3,}|~{3,})', line)
        if fence:
            hide(offset, offset + len(line))
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = None
        elif marker:
            fence = marker.group(1)
            hide(offset, offset + len(line))
        elif re.match(r'(?: {0,3}>[ \t]?)*(?: {4}|\t)', line):
            hide(offset, offset + len(line))
        offset += len(line)
    for pattern in (
        r'<!--.*?(?:-->|\Z)',
        r'<(pre|code|script|style)\b[^>]*>.*?</\1\s*>',
        r'\{\{<.*?>\}\}|\{\{%.*?%\}\}',
    ):
        for match in re.finditer(pattern, "".join(masked), re.IGNORECASE | re.DOTALL):
            hide(*match.span())
    for match in re.finditer(r'(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)', "".join(masked), re.DOTALL):
        hide(*match.span())
    return masked


def rewrite_links(source, permalink, url, expected, replacement):
    masked = masked_markdown(source)
    found = Counter()
    changes = []
    replacement_url, replacement_fragment = urldefrag(replacement)

    def target_for(fragment):
        selected = replacement_fragment if "#" in replacement else fragment
        return replacement_url + (f"#{selected}" if selected else "")

    def decode(value):
        return html.unescape(re.sub(r'\\([!"#$%&\'()*+,\-./:;<=>?@\[\\\]^_`{|}~])', r'\1', value))

    def label(value):
        return " ".join(decode(value).split()).casefold()

    def hide(match):
        for index in range(*match.span()):
            if masked[index] not in "\r\n":
                masked[index] = " "

    def collect(match, group, style):
        value = match.group(group)
        if value is None:
            return
        resolved = urljoin(permalink, decode(value))
        base, fragment = urldefrag(resolved)
        if base != url:
            return
        found[resolved] += 1
        target = target_for(fragment)
        if style == "html":
            target = html.escape(target, quote=True)
        elif style == "autolink":
            text = re.sub(r'([\\\[\]])', r'\\\1', value)
            target = re.sub(r'([()\\])', r'\\\1', target)
            changes.append((match.start(), match.end(), f"[{text}]({target})"))
            return
        elif style == "markdown":
            target = re.sub(r'([()\\])', r'\\\1', target)
        changes.append((match.start(group), match.end(group), target))

    definitions = {}
    for match in REFERENCE_DEFINITION.finditer("".join(masked)):
        group = "angle" if match.group("angle") is not None else "bare"
        definitions.setdefault(label(match.group("label")), (match, group))
        hide(match)

    for pattern, groups in (
        (INLINE_LINK, (("angle", "angle"), ("bare", "markdown"))),
        (HTML_LINK, (("double", "html"), ("single", "html"))),
        (AUTOLINK, (("url", "autolink"),)),
    ):
        for match in pattern.finditer("".join(masked)):
            if not (pattern is INLINE_LINK and match.group("image")):
                for group, style in groups:
                    collect(match, group, style)
            hide(match)

    changed_definitions = set()
    image_definitions = set()
    for match in REFERENCE_IMAGE.finditer("".join(masked)):
        image_definitions.add(label(match.group("reference") or match.group("label")))
        hide(match)
    for match in REFERENCE_LINK.finditer("".join(masked)):
        reference = label(match.group("reference") or match.group("label"))
        definition = definitions.get(reference)
        if definition:
            target, group = definition
            previous = len(changes)
            collect(target, group, "angle" if group == "angle" else "markdown")
            if len(changes) != previous:
                if reference in image_definitions:
                    raise RuntimeError("link shares a reference definition with an image")
                if reference in changed_definitions:
                    changes.pop()
                changed_definitions.add(reference)
        hide(match)

    if found != Counter(expected):
        raise RuntimeError("could not safely locate every link in the Markdown source")
    for start, end, replacement in sorted(changes, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source


def write_source(path, original, updated):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(updated.encode("utf-8"))
        os.chmod(temporary, path.stat().st_mode)
        if path.read_bytes() != original:
            raise RuntimeError("source changed while preparing the fix")
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def report(kind, url, detail, paths):
    archive_links.print_status(STATUS_LABELS[kind], f"{url} ({detail})",
                               file=sys.stdout, colours=STATUS_COLOURS)
    for path in sorted(paths):
        print(f"  {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix", action="store_true",
                        help="Fix 308 redirects and replace 404, timed-out, or DNS-failed links with archived copies")
    parser.add_argument("paths", nargs="*", help="Limit to specific content paths")
    args = parser.parse_args()
    try:
        exclusions = load_exclusions(date.today())
        excluded = {}
        external = {}
        references = {}
        local = {}
        anchor_cache = {}
        seen_paths = set()
        skipped = 0
        skipped_archive = 0
        for path, post_date, permalink, root, page in rendered_pages(
            set(args.paths), include_unpublished=True, linkify=False
        ):
            seen_paths.add(path)
            content = PageLinks()
            content.feed(page.read_text(encoding="utf-8"))
            site_host = urlsplit(permalink).hostname
            for href in content.links:
                try:
                    scheme = urlsplit(href).scheme.lower()
                    if scheme and scheme not in ("http", "https"):
                        skipped += 1
                        continue
                    url = urljoin(permalink, href)
                    if is_archive_url(url):
                        skipped_archive += 1
                        continue
                    host = (urlsplit(url).hostname or "").rstrip(".")
                    if host != site_host and host in exclusions:
                        excluded.setdefault(urldefrag(url).url, set()).add(path)
                        continue
                    if urlsplit(url).hostname == site_host:
                        if url not in local:
                            result = check_local(url, root, anchor_cache)
                            if result and result[0] == "REMOTE":
                                base = urldefrag(url).url
                                external.setdefault(base, set()).add(path)
                                references.setdefault(base, {}).setdefault(path, (post_date, permalink, []))[2].append(url)
                                continue
                            local[url] = (result, set())
                        local[url][1].add(path)
                    else:
                        base = urldefrag(url).url
                        external.setdefault(base, set()).add(path)
                        references.setdefault(base, {}).setdefault(path, (post_date, permalink, []))[2].append(url)
                except ValueError as error:
                    local.setdefault(href, (("UNCHECKED", str(error)), set()))[1].add(path)
        missing_paths = set(args.paths) - seen_paths
        if missing_paths:
            raise RuntimeError(f"Content paths not found: {', '.join(sorted(missing_paths))}")

        dead = unchecked = fixed = 0
        for url, paths in sorted(excluded.items()):
            checked = exclusions[(urlsplit(url).hostname or "").rstrip(".")]
            report("SKIPPED", url, f"manually checked {checked}; excluded for 60 days", paths)
        for url, (result, paths) in sorted(local.items()):
            if result:
                kind, detail = result
                report(kind, url, detail, paths)
                dead += kind == "DEAD"
                unchecked += kind == "UNCHECKED"

        print(f"Checking {len(external)} external URLs...", file=sys.stderr, flush=True)
        snapshots = {}
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {executor.submit(check_external, url): url for url in external}
            for future in as_completed(futures):
                url = futures[future]
                result = future.result()
                if result:
                    kind, detail, fixable = result
                    if kind == "REDIRECT" and not args.fix:
                        continue
                    remaining = set(external[url])
                    if args.fix and fixable:
                        for path in sorted(external[url]):
                            post_date, permalink, expected = references[url][path]
                            if kind == "REDIRECT":
                                replacement, error = detail, None
                            else:
                                key = (url, post_date)
                                if key not in snapshots:
                                    try:
                                        snapshots[key] = (closest_archive(url, post_date), None)
                                    except RuntimeError as error:
                                        snapshots[key] = (None, str(error))
                                replacement, error = snapshots[key]
                            if not replacement:
                                report(kind, url, f"{detail}; {error or 'no archive capture found'}", {path})
                                continue
                            try:
                                source_path = archive_links.ROOT / path
                                if source_path.is_symlink():
                                    raise RuntimeError("cannot safely rewrite a symbolic link")
                                original = source_path.read_bytes()
                                source = original.decode("utf-8")
                                updated = rewrite_links(source, permalink, url, expected, replacement)
                                if kind == "REDIRECT" and updated == source:
                                    raise RuntimeError("redirect destination does not change the link")
                                write_source(source_path, original, updated)
                            except (OSError, UnicodeError, RuntimeError) as error:
                                report("UNCHECKED" if kind == "REDIRECT" else kind,
                                       url, f"{detail}; {error}", {path})
                                continue
                            report("FIXED", url, replacement, {path})
                            remaining.remove(path)
                            fixed += 1
                    else:
                        report(kind, url, detail, remaining)
                    if remaining:
                        dead += kind == "DEAD"
                        unchecked += kind in ("UNCHECKED", "REDIRECT")
        fixed_summary = f"{fixed} fixed, " if args.fix else ""
        print(f"Checked {len(local)} local and {len(external)} external URLs: "
              f"{fixed_summary}{dead} dead, {unchecked} unchanged; {skipped} non-HTTP and "
              f"{skipped_archive} archive.org links skipped; {len(excluded)} manually verified URLs skipped.")
        return 1 if dead or unchecked else 0
    except (OSError, RuntimeError, ValueError) as error:
        archive_links.print_status("Error", str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
