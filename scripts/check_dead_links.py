#!/usr/bin/env python3
"""Check links in posts and weeknotes, including drafts and expired content.

Run from any directory: python3 scripts/check_dead_links.py [content/path.md ...]
Internal links and fragments are checked against a temporary Hugo build.
If an internal path is absent, the deployed site is checked for redirects.
HTTP links are checked once per URL, except archive.org links, which are ignored.
External fragments and non-HTTP links cannot be checked. Exit 1 if a link is
dead or could not be verified.
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPException
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from archive_links import rendered_pages


USER_AGENT = "liamjbennett-blog-link-checker/1.0"
TIMEOUT = 15


def is_archive_url(url):
    host = (urlsplit(url).hostname or "").rstrip(".")
    return host == "archive.org" or host.endswith(".archive.org")


class ArchiveRedirect(Exception):
    pass


class SkipArchiveRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if is_archive_url(newurl):
            raise ArchiveRedirect
        return super().redirect_request(request, fp, code, msg, headers, newurl)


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
    opener = build_opener(SkipArchiveRedirects())
    for method in ("HEAD", "GET"):
        headers = {"User-Agent": USER_AGENT}
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        try:
            request = Request(url, headers=headers, method=method)
            with opener.open(request, timeout=TIMEOUT) as response:
                status = response.status
            if 200 <= status < 400:
                return None
            return "UNCHECKED", f"HTTP {status}"
        except ArchiveRedirect:
            return None
        except HTTPError as error:
            status = error.code
            error.close()
            if method == "HEAD":
                continue
            return ("DEAD" if status in (404, 410) else "UNCHECKED"), f"HTTP {status}"
        except (URLError, TimeoutError, OSError, ValueError, HTTPException) as error:
            return "UNCHECKED", str(error)
    raise RuntimeError(f"No HTTP result for {url}")


def report(kind, url, detail, paths):
    print(f"{kind}: {url} ({detail})")
    for path in sorted(paths):
        print(f"  {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="Limit to specific content paths")
    args = parser.parse_args()
    try:
        external = {}
        local = {}
        anchor_cache = {}
        seen_paths = set()
        skipped = 0
        skipped_archive = 0
        for path, _, permalink, root, page in rendered_pages(set(args.paths), include_unpublished=True):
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
                    if urlsplit(url).hostname == site_host:
                        if url not in local:
                            result = check_local(url, root, anchor_cache)
                            if result and result[0] == "REMOTE":
                                external.setdefault(urldefrag(url).url, set()).add(path)
                                continue
                            local[url] = (result, set())
                        local[url][1].add(path)
                    else:
                        external.setdefault(urldefrag(url).url, set()).add(path)
                except ValueError as error:
                    local.setdefault(href, (("UNCHECKED", str(error)), set()))[1].add(path)
        missing_paths = set(args.paths) - seen_paths
        if missing_paths:
            raise RuntimeError(f"Content paths not found: {', '.join(sorted(missing_paths))}")

        dead = unchecked = 0
        for url, (result, paths) in sorted(local.items()):
            if result:
                kind, detail = result
                report(kind, url, detail, paths)
                dead += kind == "DEAD"
                unchecked += kind == "UNCHECKED"

        print(f"Checking {len(external)} external URLs...", file=sys.stderr, flush=True)
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(check_external, url): url for url in external}
            for future in as_completed(futures):
                url = futures[future]
                result = future.result()
                if result:
                    kind, detail = result
                    report(kind, url, detail, external[url])
                    dead += kind == "DEAD"
                    unchecked += kind == "UNCHECKED"
        print(f"Checked {len(local)} local and {len(external)} external URLs: "
              f"{dead} dead, {unchecked} unverified; {skipped} non-HTTP and "
              f"{skipped_archive} archive.org links skipped.")
        return 1 if dead or unchecked else 0
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
