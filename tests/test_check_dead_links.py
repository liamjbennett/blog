import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import EAI_AGAIN, EAI_NONAME, gaierror
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_links
import check_dead_links as checker


class LinkHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_HEAD(self):
        self.respond(head=True)

    def do_GET(self):
        self.respond(head=False)

    def respond(self, head):
        redirects = {
            "/redirect": (302, "/ok"),
            "/legacy": (301, "/normalised/"),
            "/normalised/": (308, "/normalised"),
            "/normalised": (308, "/ok?answer=42"),
            "/permanent": (308, "/step?x=1"),
            "/permanent-get": (308, "/head-blocked"),
            "/step?x=1": (302, "/ok?answer=42"),
            "/fragment": (308, "/fragment-step#destination"),
            "/fragment-step": (302, "/ok?answer=42"),
            "/clear-fragment": (308, "/ok#"),
            "/loop": (308, "/loop"),
            "/permanent-missing": (308, "/missing"),
            "/permanent-archive": (308, "https://web.archive.org/web/123/https://example.test/"),
            "/permanent-ftp": (308, "ftp://example.test/file"),
            "/permanent-credentials": (308, "https://name:password@example.test/"),
        }
        if self.path == "/head-only" and head:
            self.send_response(308)
            self.send_header("Location", "/head-blocked")
        elif self.path in redirects:
            status, location = redirects[self.path]
            self.send_response(status)
            self.send_header("Location", location)
        else:
            status = {
                "/ok": 200,
                "/ok?answer=42": 200,
                "/head-blocked": 405 if head else 200,
                "/head-only": 200,
                "/missing": 404,
                "/gone": 410,
                "/forbidden": 403,
                "/no-location": 308,
            }.get(self.path, 500)
            if self.path == "/compatible":
                status = 403 if head else (
                    200 if self.headers.get("Accept") and self.headers.get("Accept-Language")
                    and not self.headers.get("Range") else 403
                )
            self.send_response(status)
        self.end_headers()


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class DeadLinkTests(unittest.TestCase):
    def setUp(self):
        sleeper = patch.object(checker, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), LinkHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def test_http_redirects_head_fallback_and_uncertain_errors(self):
        self.assertIsNone(checker.check_external(self.base + "/redirect"))
        self.assertIsNone(checker.check_external(self.base + "/head-blocked"))
        self.assertEqual(checker.check_external(self.base + "/missing"), ("DEAD", "HTTP 404", True))
        self.assertEqual(checker.check_external(self.base + "/gone"), ("DEAD", "HTTP 410", False))
        self.assertEqual(checker.check_external(self.base + "/forbidden"), ("UNCHECKED", "HTTP 403", False))

    def test_compatible_get_uses_standard_headers_without_range(self):
        self.assertIsNone(checker.check_external(self.base + "/compatible"))
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [0.5, 1])

    def test_forbidden_get_has_one_delayed_retry(self):
        for final_status in (200, 403, 404):
            with self.subTest(final_status=final_status), patch.object(checker, "build_opener") as build:
                self.sleep.reset_mock()
                requests = []

                def open_request(request, timeout):
                    requests.append(request)
                    status = 403 if len(requests) < 3 else final_status
                    if status != 200:
                        raise HTTPError(request.full_url, status, "Rejected", {}, io.BytesIO())
                    response = io.BytesIO()
                    response.status = 200
                    response.geturl = lambda: request.full_url
                    return response

                build.return_value.open.side_effect = open_request
                result = checker.check_external("https://example.test/")
                expected = {
                    200: None,
                    403: ("UNCHECKED", "HTTP 403", False),
                    404: ("DEAD", "HTTP 404", True),
                }[final_status]
                self.assertEqual(result, expected)
                self.assertEqual([request.get_method() for request in requests], ["HEAD", "GET", "GET"])
                self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [0.5, 1, 2])
                for request in requests:
                    self.assertIsNone(request.get_header("Range"))
                    self.assertIn("text/html", request.get_header("Accept"))
                    self.assertIn("en", request.get_header("Accept-language"))

    def test_browser_verifies_content_but_not_errors_or_challenges(self):
        class BrowserError(Exception):
            pass

        module = SimpleNamespace(Error=BrowserError)
        for status, title, error, expected in (
            (200, "An article", None, None),
            (403, "Forbidden", None, "browser returned HTTP 403"),
            (200, "Just a moment...", None, "browser encountered an access challenge"),
            (200, "An article", BrowserError("navigation timed out"), "browser verification failed"),
        ):
            with self.subTest(status=status, title=title, error=error):
                page = Mock()
                page.goto.return_value.status = status
                page.goto.side_effect = error
                page.title.return_value = title
                page.locator.return_value.count.return_value = 0
                page.locator.return_value.inner_text.return_value = "Actual article text"
                context = Mock()
                context.new_page.return_value = page
                with patch.dict(sys.modules, {"playwright.sync_api": module}):
                    result = checker.check_browser("https://example.test/", context)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result.kind, "UNCHECKED")
                    self.assertIn(expected, result.detail)
                    self.assertFalse(result.fixable)
                page.close.assert_called_once()

    def test_browser_fallback_only_verifies_persistent_403s(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.html"
            urls = ["https://example.test/ok", "https://example.test/blocked", "https://example.test/missing"]
            page.write_text('<div class="post-content">' + "".join(
                f'<a href="{url}">link</a>' for url in urls
            ) + "</div>")
            results = {
                urls[0]: checker.ExternalResult("UNCHECKED", "HTTP 403", False),
                urls[1]: checker.ExternalResult("UNCHECKED", "HTTP 403", False),
                urls[2]: checker.ExternalResult("DEAD", "HTTP 404", True),
            }
            output = io.StringIO()
            context = Mock()
            with (
                patch.object(sys, "argv", ["check_dead_links.py"]),
                patch.object(checker, "rendered_pages", return_value=[
                    ("content/posts/one.md", date(2020, 1, 1), "https://blog.test/one/", root, page),
                ]),
                patch.object(checker, "check_external", side_effect=results.get),
                patch.object(checker, "browser_verification",
                             return_value=contextlib.nullcontext(context)) as start,
                patch.object(checker, "check_browser", side_effect=lambda url, browser: (
                    None if url == urls[0] else checker.ExternalResult(
                        "UNCHECKED", "HTTP 403; browser encountered an access challenge", False
                    )
                )) as verify,
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 1)
            start.assert_called_once_with()
            self.assertEqual({call.args[0] for call in verify.call_args_list}, set(urls[:2]))
            self.assertTrue(all(call.args[1] is context for call in verify.call_args_list))
            self.assertNotIn("Unchanged: " + urls[0], output.getvalue())
            self.assertIn("1 dead, 1 unchanged", output.getvalue())

    def test_browser_reports_missing_playwright_explicitly(self):
        with (
            patch.dict(sys.modules, {"playwright.sync_api": None}),
            self.assertRaisesRegex(RuntimeError, "Browser verification requires Playwright"),
        ):
            with checker.browser_verification():
                self.fail("Missing Playwright must not silently disable verification")

    def test_browser_is_not_started_without_403s(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.html"
            page.write_text('<div class="post-content"><a href="https://example.test/">link</a></div>')
            with (
                patch.object(sys, "argv", ["check_dead_links.py"]),
                patch.object(checker, "rendered_pages", return_value=[
                    ("content/posts/one.md", date(2020, 1, 1), "https://blog.test/one/", root, page),
                ]),
                patch.object(checker, "check_external", return_value=None),
                patch.object(checker, "browser_verification") as start,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 0)
            start.assert_not_called()

    def test_permanent_redirects_require_a_working_final_destination(self):
        destination = self.base + "/ok?answer=42"
        self.assertEqual(checker.check_external(self.base + "/permanent"),
                         ("REDIRECT", destination, True))
        self.assertEqual(checker.check_external(self.base + "/legacy"),
                         ("REDIRECT", destination, True))
        self.assertEqual(checker.check_external(self.base + "/fragment"),
                         ("REDIRECT", destination + "#destination", True))
        self.assertEqual(checker.check_external(self.base + "/clear-fragment"),
                         ("REDIRECT", self.base + "/ok#", True))
        self.assertEqual(checker.check_external(self.base + "/permanent-get"),
                         ("REDIRECT", self.base + "/head-blocked", True))
        self.assertIsNone(checker.check_external(self.base + "/head-only"))
        self.assertEqual(checker.check_external(self.base + "/no-location"),
                         ("UNCHECKED", "HTTP 308; redirect destination missing", False))
        self.assertEqual(checker.check_external(self.base + "/loop"),
                         ("UNCHECKED", "HTTP 308; redirect loop", False))
        self.assertEqual(checker.check_external(self.base + "/permanent-missing"),
                         ("DEAD", "HTTP 404", True))
        self.assertIsNone(checker.check_external(self.base + "/permanent-archive"))
        for path in ("/permanent-ftp", "/permanent-credentials"):
            with self.subTest(path=path):
                self.assertEqual(checker.check_external(self.base + path),
                                 ("UNCHECKED", "unsafe HTTP 308 redirect destination", False))

    def test_permanent_redirect_preserves_head_method(self):
        handler = checker.SkipArchiveRedirects()
        request = Request(self.base + "/permanent", method="HEAD",
                          headers={"User-Agent": checker.USER_AGENT})
        redirected = handler.redirect_request(
            request, None, 308, "Permanent Redirect", {"Location": "/ok"}, self.base + "/ok"
        )
        self.assertEqual(redirected.get_method(), "HEAD")
        self.assertEqual(redirected.get_header("User-agent"), checker.USER_AGENT)

    def test_fix_permanent_redirects_preserves_fragments_and_is_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("layouts/_default", "content/posts", "content/weeknotes"):
                (root / name).mkdir(parents=True)
            (root / "hugo.toml").write_text('baseURL = "https://blog.test/"\n', encoding="utf-8")
            (root / "layouts/_default/single.html").write_text(
                '<div class="post-content">{{ .Content }}</div>', encoding="utf-8"
            )
            post = root / "content/posts/one.md"
            source = (
                '---\ntitle: One\ndate: 2020-01-01\n---\n'
                f'[first]({self.base}/permanent#first)\n'
                f'[second]({self.base}/permanent#second)\n'
                f'[override]({self.base}/fragment#original)\n'
                f'[clear]({self.base}/clear-fragment#original)\n'
                f'[temporary]({self.base}/redirect)\n'
            )
            post.write_text(source)
            expected = (
                source.replace(f"{self.base}/permanent#first", f"{self.base}/ok?answer=42#first")
                .replace(f"{self.base}/permanent#second", f"{self.base}/ok?answer=42#second")
                .replace(f"{self.base}/fragment#original", f"{self.base}/ok?answer=42#destination")
                .replace(f"{self.base}/clear-fragment#original", f"{self.base}/ok")
            )
            with patch.object(archive_links, "ROOT", root):
                for args, expected_source, fixed in (
                    ([], source, 0), (["--fix"], expected, 3), (["--fix"], expected, 0),
                ):
                    output = io.StringIO()
                    with (
                        self.subTest(args=args, fixed=fixed),
                        patch.object(sys, "argv", ["check_dead_links.py", *args]),
                        patch.object(checker, "closest_archive") as find,
                        contextlib.redirect_stdout(output),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        self.assertEqual(checker.main(), 0)
                    find.assert_not_called()
                    self.assertEqual(post.read_text(), expected_source)
                    self.assertEqual(output.getvalue().count("Fixed:"), fixed)

    def test_unrewritable_permanent_redirect_is_reported_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            post = root / "content/posts/one.md"
            post.parent.mkdir(parents=True)
            url = self.base + "/permanent"
            source = f"[nested [label]]({url})\n"
            post.write_text(source)
            page = root / "index.html"
            page.write_text(f'<div class="post-content"><a href="{url}">label</a></div>')
            output = io.StringIO()
            with (
                patch.object(sys, "argv", ["check_dead_links.py", "--fix"]),
                patch.object(archive_links, "ROOT", root),
                patch.object(checker, "rendered_pages", return_value=[
                    ("content/posts/one.md", date(2020, 1, 1), "https://blog.test/one/", root, page),
                ]),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 1)
            self.assertEqual(post.read_text(), source)
            self.assertIn("Unchanged:", output.getvalue())
            self.assertIn("could not safely locate every link", output.getvalue())
            self.assertNotIn("Fixed:", output.getvalue())

    def test_local_pages_and_fragments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "page").mkdir()
            (root / "page/index.html").write_text('<h1 id="hello">Hi</h1><a name="legacy"></a>')
            cache = {}
            self.assertIsNone(checker.check_local("https://blog.test/page/#hello", root, cache))
            self.assertIsNone(checker.check_local("https://blog.test/page/#legacy", root, cache))
            self.assertEqual(checker.check_local("https://blog.test/page/#missing", root, cache)[0], "DEAD")
            self.assertEqual(checker.check_local("https://blog.test/not-found/", root, cache)[0], "REMOTE")
            (root / "document.pdf").write_bytes(b"pdf")
            self.assertEqual(checker.check_local("https://blog.test/document.pdf#page=1", root, cache)[0],
                             "UNCHECKED")

    def test_rendered_pages_include_drafts_and_report_all_references(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("layouts/_default", "content/posts", "content/weeknotes"):
                (root / name).mkdir(parents=True)
            (root / "hugo.toml").write_text('baseURL = "https://blog.test/"\n', encoding="utf-8")
            (root / "layouts/_default/single.html").write_text(
                '<div class="post-content">{{ .Content }}</div>', encoding="utf-8"
            )
            (root / "content/posts/one.md").write_text(
                '---\ntitle: One\ndate: 2020-01-01\n---\n'
                f'[shared]({self.base}/missing#first)\n[internal](/weeknotes/draft/#present)\n'
                '[redirected](/podroll)\n',
                encoding="utf-8",
            )
            (root / "content/weeknotes/draft.md").write_text(
                '---\ntitle: Draft\ndate: 2099-01-01\ndraft: true\nexpiryDate: 2000-01-01\n---\n'
                f'## Present\n\n[shared]({self.base}/missing#second)\n[missing](#absent)\n',
                encoding="utf-8",
            )
            output, errors = io.StringIO(), io.StringIO()
            with (
                patch.object(sys, "argv", ["check_dead_links.py"]),
                patch.object(archive_links, "ROOT", root),
                patch.object(checker, "check_external", side_effect=lambda url: (
                    None if url == "https://blog.test/podroll" else checker.ExternalResult("DEAD", "HTTP 404", True)
                )) as check,
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
            ):
                self.assertEqual(checker.main(), 1)
            self.assertEqual({call.args[0] for call in check.call_args_list},
                             {self.base + "/missing", "https://blog.test/podroll"})
            self.assertEqual(check.call_count, 2)
            self.assertIn("content/posts/one.md", output.getvalue())
            self.assertIn("content/weeknotes/draft.md", output.getvalue())
            self.assertIn("Dead:", output.getvalue())
            self.assertIn("fragment not found", output.getvalue())
            self.assertIn("2 dead, 0 unchanged", output.getvalue())

    def test_unreachable_url_is_unverified(self):
        with patch.object(checker, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = TimeoutError("timed out")
            self.assertEqual(checker.check_external("https://example.test/"), ("UNCHECKED", "timed out", True))
            build_opener.return_value.open.side_effect = URLError(TimeoutError("timed out"))
            self.assertEqual(checker.check_external("https://example.test/"),
                             ("UNCHECKED", "<urlopen error timed out>", True))
            build_opener.return_value.open.side_effect = URLError("connection refused")
            self.assertEqual(checker.check_external("https://example.test/"),
                             ("UNCHECKED", "<urlopen error connection refused>", False))

    def test_plain_urls_are_ignored_and_preserved_when_fixing_explicit_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("layouts/_default", "content/posts", "content/weeknotes"):
                (root / name).mkdir(parents=True)
            (root / "hugo.toml").write_text(
                'baseURL = "https://blog.test/"\n[markup.goldmark.renderer]\nunsafe = true\n',
                encoding="utf-8",
            )
            (root / "layouts/_default/single.html").write_text(
                '<div class="post-content">{{ .Content }}</div>', encoding="utf-8"
            )
            url = "https://example.test/dead"
            plain = "http://forge-module-metrics.herokuapp.com/"
            archived = "https://web.archive.org/web/20200101000000/" + url
            source = (
                '---\ntitle: One\ndate: 2020-01-01\n---\n'
                f'{plain}\n\n{url}\n\n'
                f'[inline]({url}#inline)\n\n[reference][ref]\n\n[ref]: {url}#ref\n\n'
                f'<{url}#auto>\n\n<a href="{url}#html">{url}</a>\n\n'
                f'`[code]({plain})`\n\n![image]({plain})\n'
            )
            post = root / "content/posts/one.md"
            post.write_text(source)
            with patch.object(archive_links, "ROOT", root):
                for _, _, _, _, page in archive_links.rendered_pages(set()):
                    links = checker.PageLinks()
                    links.feed(page.read_text(encoding="utf-8"))
                    self.assertIn(plain, links.links)
                for fix in (False, True):
                    output = io.StringIO()
                    with (
                        self.subTest(fix=fix),
                        patch.object(sys, "argv", ["check_dead_links.py"] + (["--fix"] if fix else [])),
                        patch.object(checker, "check_external",
                                     return_value=checker.ExternalResult("DEAD", "HTTP 404", True)) as check,
                        patch.object(checker, "closest_archive", return_value=archived) as find,
                        contextlib.redirect_stdout(output),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        self.assertEqual(checker.main(), 0 if fix else 1)
                    check.assert_called_once_with(url)
                    if fix:
                        find.assert_called_once_with(url, date(2020, 1, 1))
                        expected = (
                            source.replace(f"]({url}#inline)", f"]({archived}#inline)")
                            .replace(f"[ref]: {url}#ref", f"[ref]: {archived}#ref")
                            .replace(f"<{url}#auto>", f"[{url}#auto]({archived}#auto)")
                            .replace(f'href="{url}#html"', f'href="{archived}#html"')
                        )
                        self.assertEqual(post.read_text(), expected)
                        self.assertIn("Fixed:", output.getvalue())
                    else:
                        find.assert_not_called()
                        self.assertEqual(post.read_text(), source)
                with (
                    patch.object(sys, "argv", ["check_dead_links.py", "--fix"]),
                    patch.object(checker, "check_external") as check,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(checker.main(), 0)
                check.assert_not_called()

    def test_dns_lookup_failures_are_fixable(self):
        for code in (EAI_NONAME, EAI_AGAIN):
            for wrapped in (False, True):
                error = gaierror(code, "DNS lookup failed")
                if wrapped:
                    error = URLError(error)
                with (
                    self.subTest(code=code, wrapped=wrapped),
                    patch.object(checker, "build_opener") as opener,
                ):
                    opener.return_value.open.side_effect = error
                    self.assertEqual(checker.check_external("https://example.test/"),
                                     ("UNCHECKED", str(error), True))

    def test_dns_fix_is_opt_in_and_requires_an_archive_capture(self):
        url = "https://example.test/page"
        archived = "https://web.archive.org/web/20200101000000/" + url
        for fix, capture in ((False, archived), (True, archived), (True, None)):
            with self.subTest(fix=fix, capture=capture), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                post = root / "content/posts/one.md"
                post.parent.mkdir(parents=True)
                source = f"[label]({url}#section)\n"
                post.write_text(source)
                page = root / "index.html"
                page.write_text(f'<div class="post-content"><a href="{url}#section">label</a></div>')
                output = io.StringIO()
                with (
                    patch.object(sys, "argv", ["check_dead_links.py"] + (["--fix"] if fix else [])),
                    patch.object(archive_links, "ROOT", root),
                    patch.object(checker, "rendered_pages", return_value=[
                        ("content/posts/one.md", date(2020, 1, 1), "https://blog.test/one/", root, page),
                    ]),
                    patch.object(checker, "build_opener") as opener,
                    patch.object(checker, "closest_archive", return_value=capture) as find,
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    opener.return_value.open.side_effect = URLError(gaierror(EAI_NONAME, "DNS lookup failed"))
                    self.assertEqual(checker.main(), 0 if fix and capture else 1)
                if fix:
                    find.assert_called_once_with(url, date(2020, 1, 1))
                else:
                    find.assert_not_called()
                if fix and capture:
                    self.assertEqual(post.read_text(), f"[label]({archived}#section)\n")
                    self.assertIn("Fixed:", output.getvalue())
                else:
                    self.assertEqual(post.read_text(), source)
                    self.assertIn("Unchanged:", output.getvalue())
                    self.assertNotIn("Fixed:", output.getvalue())
                    if fix:
                        self.assertIn("no archive capture found", output.getvalue())

    def test_closest_archive_includes_revisits_and_verifies_capture(self):
        requests = []
        url = "https://example.test/page"
        def open_request(request, timeout):
            requests.append(request.full_url)
            if request.full_url.startswith(checker.CDX_URL):
                params = parse_qs(urlsplit(request.full_url).query)
                capture = (["20240311043942", "-", "warc/revisit"] if "to" in params
                           else ["20240501120000", "200", "text/html"])
                return io.BytesIO(json.dumps([["timestamp", "statuscode", "mimetype"], capture]).encode())
            response = io.BytesIO()
            response.status = 200
            response.geturl = lambda: request.full_url
            return response
        with patch.object(checker, "urlopen", side_effect=open_request):
            archived = checker.closest_archive(url, date(2024, 3, 31))
        self.assertEqual(archived, "https://web.archive.org/web/20240311043942/https://example.test/page")
        self.assertEqual(requests[-1], archived)

    def test_archive_lookup_handles_no_results_and_errors(self):
        with patch.object(checker, "urlopen", side_effect=[io.BytesIO(b""), io.BytesIO(b"")]):
            self.assertIsNone(checker.closest_archive("https://example.test/page", date(2024, 3, 31)))
        with patch.object(checker, "urlopen", side_effect=URLError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "Internet Archive lookup failed"):
                checker.closest_archive("https://example.test/page", date(2024, 3, 31))

    def test_archive_verification_retries_get_when_head_is_unsupported(self):
        url = "https://example.test/page"
        result = [["timestamp", "statuscode", "mimetype"], ["20240311043942", "200", "text/html"]]
        methods = []
        def open_request(request, timeout):
            if request.full_url.startswith(checker.CDX_URL):
                params = parse_qs(urlsplit(request.full_url).query)
                return io.BytesIO(json.dumps(result if "to" in params else []).encode())
            methods.append(request.method)
            if request.method == "HEAD":
                raise HTTPError(request.full_url, 405, "Not Allowed", {}, io.BytesIO())
            response = io.BytesIO()
            response.status = 200
            response.geturl = lambda: request.full_url
            return response
        with patch.object(checker, "urlopen", side_effect=open_request):
            self.assertEqual(checker.closest_archive(url, date(2024, 3, 31)),
                             "https://web.archive.org/web/20240311043942/" + url)
        self.assertEqual(methods, ["HEAD", "GET"])

    def test_fix_rewrites_each_post_for_its_date_and_preserves_other_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("layouts/_default", "content/posts", "content/weeknotes"):
                (root / name).mkdir(parents=True)
            (root / "hugo.toml").write_text('baseURL = "https://blog.test/"\n', encoding="utf-8")
            (root / "layouts/_default/single.html").write_text(
                '<div class="post-content">{{ .Content }}</div>', encoding="utf-8"
            )
            url = "https://example.test/dead"
            original = (
                '---\r\ntitle: One\r\ndate: 2020-01-01\r\n---\r\n'
                f'[{url}]({url}#first "Title")\r\n'
                f'`[code]({url}#first)`\r\n'
                f'```\r\n[example]({url}#first)\r\n```\r\n'
            )
            first = root / "content/posts/one.md"
            first.write_bytes(original.encode())
            second = root / "content/weeknotes/two.md"
            second.write_text(
                f'---\ntitle: Two\ndate: 2021-01-01\n---\n[other]({url}#second)\n', encoding="utf-8"
            )
            output = io.StringIO()
            def closest(link, day):
                return f"https://web.archive.org/web/{day.year}0101000000/{link}"
            with (
                patch.object(sys, "argv", ["check_dead_links.py", "--fix"]),
                patch.object(archive_links, "ROOT", root),
                patch.object(checker, "check_external", return_value=checker.ExternalResult("DEAD", "HTTP 404", True)),
                patch.object(checker, "closest_archive", side_effect=closest) as find,
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 0)
                self.assertEqual(checker.main(), 0)
            self.assertEqual(find.call_count, 2)
            first_archive = f"https://web.archive.org/web/20200101000000/{url}#first"
            expected = original.replace(f']({url}#first "Title")', f']({first_archive} "Title")')
            self.assertEqual(first.read_bytes(), expected.encode())
            self.assertIn(f"[other](https://web.archive.org/web/20210101000000/{url}#second)",
                          second.read_text())
            self.assertEqual(output.getvalue().count("Fixed:"), 2)
            self.assertIn("2 fixed, 0 dead, 0 unchanged", output.getvalue())
            self.assertIn("0 fixed, 0 dead, 0 unchanged", output.getvalue())

    def test_fix_does_not_change_unsupported_link_or_missing_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("layouts/_default", "content/posts", "content/weeknotes"):
                (root / name).mkdir(parents=True)
            (root / "hugo.toml").write_text('baseURL = "https://blog.test/"\n', encoding="utf-8")
            (root / "layouts/_default/single.html").write_text(
                '<div class="post-content">{{ .Content }}</div>', encoding="utf-8"
            )
            source = ('---\ntitle: One\ndate: 2020-01-01\n---\n'
                      '[nested [label]](https://example.test/dead)\n'
                      '[missing](https://example.test/missing)\n'
                      '[unavailable](https://example.test/unavailable)\n')
            post = root / "content/posts/one.md"
            post.write_text(source)
            output = io.StringIO()
            def closest(url, day):
                if url.endswith("/unavailable"):
                    raise RuntimeError("Internet Archive lookup failed: unavailable")
                return None if url.endswith("/missing") else "https://web.archive.org/web/20200101000000/" + url
            with (
                patch.object(sys, "argv", ["check_dead_links.py", "--fix"]),
                patch.object(archive_links, "ROOT", root),
                patch.object(checker, "check_external", return_value=checker.ExternalResult("DEAD", "HTTP 404", True)),
                patch.object(checker, "closest_archive", side_effect=closest),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 1)
            self.assertEqual(post.read_text(), source)
            self.assertIn("could not safely locate every link", output.getvalue())
            self.assertIn("no archive capture found", output.getvalue())
            self.assertIn("Internet Archive lookup failed: unavailable", output.getvalue())
            self.assertNotIn("Fixed:", output.getvalue())

    def test_fix_handles_timeouts_but_not_other_unverified_errors_or_410(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            post = root / "content/posts/one.md"
            post.parent.mkdir(parents=True)
            original = (
                '[timeout](https://example.test/timeout)\n'
                '[forbidden](https://example.test/forbidden)\n'
                '[gone](https://example.test/gone)\n'
            )
            post.write_text(original)
            page = root / "index.html"
            page.write_text(
                '<div class="post-content">'
                '<a href="https://example.test/timeout">timeout</a>'
                '<a href="https://example.test/forbidden">forbidden</a>'
                '<a href="https://example.test/gone">gone</a></div>'
            )
            results = {
                "https://example.test/timeout": checker.ExternalResult("UNCHECKED", "timed out", True),
                "https://example.test/forbidden": checker.ExternalResult("UNCHECKED", "HTTP 403", False),
                "https://example.test/gone": checker.ExternalResult("DEAD", "HTTP 410", False),
            }
            archived = "https://web.archive.org/web/20200101000000/https://example.test/timeout"
            for fix in (False, True):
                output = io.StringIO()
                with (
                    self.subTest(fix=fix),
                    patch.object(sys, "argv", ["check_dead_links.py"] + (["--fix"] if fix else [])),
                    patch.object(archive_links, "ROOT", root),
                    patch.object(checker, "rendered_pages", return_value=[
                        ("content/posts/one.md", date(2020, 1, 1), "https://blog.test/one/", root, page),
                    ]),
                    patch.object(checker, "check_external", side_effect=results.get),
                    patch.object(checker, "browser_verification", return_value=contextlib.nullcontext(Mock())),
                    patch.object(checker, "check_browser", return_value=results["https://example.test/forbidden"]),
                    patch.object(checker, "closest_archive", return_value=archived) as find,
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(checker.main(), 1)
                    if fix:
                        find.assert_called_once_with("https://example.test/timeout", date(2020, 1, 1))
                        self.assertEqual(post.read_text(), original.replace("](https://example.test/timeout)",
                                                                           f"]({archived})"))
                        self.assertIn("Fixed: https://example.test/timeout", output.getvalue())
                        self.assertIn("Unchanged: https://example.test/forbidden", output.getvalue())
                        self.assertIn("Dead: https://example.test/gone", output.getvalue())
                        self.assertIn("1 fixed, 1 dead, 1 unchanged", output.getvalue())
                    else:
                        find.assert_not_called()
                        self.assertEqual(post.read_text(), original)
                        self.assertNotIn("Fixed:", output.getvalue())

    def test_status_labels_are_coloured_only_for_enabled_terminals(self):
        labels = (("DEAD", "Dead", "31"), ("UNCHECKED", "Unchanged", "33"), ("FIXED", "Fixed", "32"))
        for stream, environment, coloured in (
            (TerminalOutput(), {"TERM": "xterm", "NO_COLOR": ""}, True),
            (io.StringIO(), {"TERM": "xterm", "NO_COLOR": ""}, False),
            (TerminalOutput(), {"TERM": "xterm", "NO_COLOR": "1"}, False),
            (TerminalOutput(), {"TERM": "dumb", "NO_COLOR": ""}, False),
        ):
            with (
                self.subTest(environment=environment, tty=stream.isatty()),
                patch.dict(archive_links.os.environ, environment),
                contextlib.redirect_stdout(stream),
            ):
                for kind, _, _ in labels:
                    checker.report(kind, "https://example.test/", "detail", {"post.md"})
            expected = "".join(
                (f"\033[{colour}m{label}:\033[0m" if coloured else f"{label}:")
                + " https://example.test/ (detail)\n  post.md\n"
                for _, label, colour in labels
            )
            self.assertEqual(stream.getvalue(), expected)

    def test_fatal_error_colours_stderr_independently(self):
        errors = TerminalOutput()
        with (
            patch.dict(archive_links.os.environ, {"TERM": "xterm", "NO_COLOR": ""}),
            patch.object(sys, "argv", ["check_dead_links.py"]),
            patch.object(checker, "rendered_pages", side_effect=RuntimeError("unavailable")),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(checker.main(), 1)
        self.assertEqual(errors.getvalue(), "\033[31mError:\033[0m unavailable\n")

    def test_rewrite_preserves_text_across_common_link_forms(self):
        url = "https://example.test/page"
        archived = "https://web.archive.org/web/20200101000000/" + url
        source = (
            f'[label]({url} "title") [angle](<{url}>) <{url}> {url}.\n'
            f'<a href="{url}">HTML</a> ![image]({url})\n'
            f'`[code]({url})` <!-- [comment]({url}) -->\n'
        )
        updated = checker.rewrite_links(source, "https://blog.test/post/", url, [url] * 4, archived)
        self.assertIn(f'[label]({archived} "title") [angle](<{archived}>)', updated)
        self.assertIn(f'[{url}]({archived}) {url}.', updated)
        self.assertIn(f'<a href="{archived}">HTML</a> ![image]({url})', updated)
        self.assertIn(f'`[code]({url})` <!-- [comment]({url}) -->', updated)

    def test_reference_links_are_fixed_without_changing_quoted_code(self):
        url = "https://example.test/page"
        archived = "https://web.archive.org/web/20200101000000/" + url
        source = f'[label][ref] [ref][] [ref]\n\n[ref]: {url}\n\n> ```\n> [code]({url})\n> ```\n'
        updated = checker.rewrite_links(source, "https://blog.test/post/", url, [url] * 3, archived)
        self.assertEqual(updated, source.replace(f"[ref]: {url}", f"[ref]: {archived}"))

    def test_reference_shared_with_image_is_not_rewritten(self):
        url = "https://example.test/page"
        source = f'[label][ref] ![image][ref]\n\n[ref]: {url}\n'
        with self.assertRaisesRegex(RuntimeError, "shares a reference definition with an image"):
            checker.rewrite_links(source, "https://blog.test/post/", url, [url],
                                  "https://web.archive.org/web/20200101000000/" + url)

    def test_url_in_link_title_is_not_mistaken_for_a_destination(self):
        url = "https://example.test/dead"
        source = f'[other](https://example.test/ok "{url}") [nested [label]]({url})'
        with self.assertRaisesRegex(RuntimeError, "could not safely locate"):
            checker.rewrite_links(source, "https://blog.test/post/", url, [url],
                                  "https://web.archive.org/web/20200101000000/" + url)

    def test_archive_links_and_subdomains_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.html"
            page.write_text(
                '<div class="post-content">'
                '<a href="https://archive.org/">archive</a>'
                '<a href="//WEB.ARCHIVE.ORG/web/1/example">wayback</a>'
                '<a href="https://archive.org./">trailing dot</a>'
                '<a href="https://sub.archive.org/page">subdomain</a>'
                '<a href="https://archive.org.example.test/">other</a>'
                '<a href="https://notarchive.org/">other</a></div>',
                encoding="utf-8",
            )
            output = io.StringIO()
            with (
                patch.object(sys, "argv", ["check_dead_links.py"]),
                patch.object(checker, "rendered_pages", return_value=[
                    ("content/posts/one.md", None, "https://blog.test/posts/one/", root, page),
                ]),
                patch.object(checker, "check_external", return_value=None) as check,
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(checker.main(), 0)
            self.assertEqual({call.args[0] for call in check.call_args_list},
                             {"https://archive.org.example.test/", "https://notarchive.org/"})
            self.assertIn("4 archive.org links skipped", output.getvalue())

    def test_redirect_to_archive_is_not_followed(self):
        handler = checker.SkipArchiveRedirects()
        with self.assertRaises(checker.ArchiveRedirect):
            handler.redirect_request(Request("https://example.test/"), None, 302, "Found", {},
                                     "https://web.archive.org/web/123/https://example.test/")
        with patch.object(checker, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = checker.ArchiveRedirect
            self.assertIsNone(checker.check_external("https://example.test/"))
            build_opener.return_value.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
