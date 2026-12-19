import contextlib
import io
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request
from unittest.mock import patch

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
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
        else:
            status = {
                "/ok": 200,
                "/head-blocked": 405 if head else 200,
                "/missing": 404,
                "/gone": 410,
                "/forbidden": 403,
            }.get(self.path, 500)
            self.send_response(status)
        self.end_headers()


class DeadLinkTests(unittest.TestCase):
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
        self.assertEqual(checker.check_external(self.base + "/missing"), ("DEAD", "HTTP 404"))
        self.assertEqual(checker.check_external(self.base + "/gone"), ("DEAD", "HTTP 410"))
        self.assertEqual(checker.check_external(self.base + "/forbidden"), ("UNCHECKED", "HTTP 403"))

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
                    None if url == "https://blog.test/podroll" else ("DEAD", "HTTP 404")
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
            self.assertIn("fragment not found", output.getvalue())
            self.assertIn("2 dead, 0 unverified", output.getvalue())

    def test_unreachable_url_is_unverified(self):
        with patch.object(checker, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = TimeoutError("timed out")
            self.assertEqual(checker.check_external("https://example.test/"), ("UNCHECKED", "timed out"))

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
