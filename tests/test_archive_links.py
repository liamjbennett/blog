import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_links as archive


class ArchiveLinksTests(unittest.TestCase):
    def test_calendar_month_window_includes_boundary_days(self):
        post_date = date(2024, 3, 31)
        self.assertTrue(archive.in_window(post_date, "20240229235959"))
        self.assertTrue(archive.in_window(post_date, "20240430235959"))
        self.assertFalse(archive.in_window(post_date, "20240228000000"))
        self.assertFalse(archive.in_window(post_date, "20240501000000"))

    @patch.object(archive, "request_json")
    def test_searches_both_boundaries_when_closest_is_outside_asymmetric_window(self, request):
        outside = {"timestamp": "20240227000000", "url": "https://web.archive.org/web/20240227000000/x"}
        inside = {"timestamp": "20240430235959", "url": "https://web.archive.org/web/20240430235959/x"}
        request.side_effect = [outside, outside, inside]
        self.assertEqual(archive.find_snapshot("https://example.com", date(2024, 3, 31)), (inside, True))
        self.assertEqual(request.call_args.args[1]["timestamp"], "20240430235959")

    @patch.object(archive, "request_json")
    def test_imdb_uses_closest_capture_outside_month_without_boundary_searches(self, request):
        closest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
        request.return_value = closest
        self.assertEqual(archive.find_snapshot("https://www.imdb.com/title/tt123/", date(2024, 1, 15)),
                         (closest, True))
        request.assert_called_once()
        self.assertTrue(archive.valid_capture("https://m.IMDb.com/title/tt123/", date(2024, 1, 15),
                                              closest["timestamp"]))
        self.assertFalse(archive.valid_capture("https://imdb.com.example.org/", date(2024, 1, 15),
                                               closest["timestamp"]))

    @patch.object(archive, "request_json")
    def test_imdb_does_not_treat_latest_as_closest_when_date_lookup_is_empty(self, request):
        request.side_effect = [None, {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}]
        with self.assertRaisesRegex(RuntimeError, "date-specific closest"):
            archive.find_snapshot("https://imdb.com/title/tt123/", date(2024, 1, 15))

    def test_goodreads_and_youtu_be_use_closest_capture(self):
        closest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
        for url in ("https://www.Goodreads.com/book/1", "https://youtu.be/video", "https://sub.youtu.be/video"):
            with self.subTest(url=url), patch.object(archive, "request_json", return_value=closest) as request:
                self.assertEqual(archive.find_snapshot(url, date(2024, 1, 15)), (closest, True))
                request.assert_called_once_with("https://archive.org/wayback/available",
                                                {"url": url, "timestamp": "20240115000000"})
        for url in ("https://goodreads.com.example.org/", "https://notgoodreads.com/", "https://youtube.com/"):
            with self.subTest(url=url):
                self.assertFalse(archive.valid_capture(url, date(2024, 1, 15), closest["timestamp"]))

    def test_goodreads_and_youtu_be_require_date_specific_result(self):
        latest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
        for url in ("https://www.goodreads.com/book/1", "https://youtu.be/video"):
            with self.subTest(url=url), patch.object(archive, "request_json", side_effect=[None, latest]):
                with self.assertRaisesRegex(RuntimeError, "date-specific closest"):
                    archive.find_snapshot(url, date(2024, 1, 15))

    def test_content_links_only_extracts_page_body_and_skips_generated_archive_links(self):
        parser = archive.ContentLinks()
        parser.feed(
            '<a href="https://outside.test">navigation</a><div class="post-content">'
            '<a class="external-link" href="https://example.com/?a=1&amp;b=2">Example</a>'
            '<span><a class="archive-reference-link" href="https://web.archive.org/web/1/x">archive</a></span>'
            '<div><a href="https://raw.test">raw</a></div></div>'
        )
        self.assertEqual(parser.links, [
            ("https://example.com/?a=1&b=2", True), ("https://raw.test", False),
        ])

    def test_main_saves_valid_capture_and_warns_for_old_and_new_outside_window(self):
        post_date = date(2024, 1, 15)
        valid = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://a.test"}
        old = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/https://b.test"}
        fresh = {"timestamp": "20261219000000", "url": "https://web.archive.org/web/20261219000000/https://c.test"}
        links = [("content/posts/a.md", post_date, f"https://{name}.test", True) for name in "abc"]
        with tempfile.TemporaryDirectory() as directory:
            data_file = Path(directory) / "wayback.json"
            errors = io.StringIO()
            with (
                patch.object(sys, "argv", ["archive_links.py"]),
                patch.object(archive, "DATA_FILE", data_file),
                patch.object(archive, "published_links", return_value=links),
                patch.object(archive, "find_snapshot", side_effect=lambda url, day: {
                    "https://a.test": (valid, True),
                    "https://b.test": (old, False),
                    "https://c.test": (None, False),
                }[url]),
                patch.object(archive, "request_capture", return_value=fresh) as capture,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                self.assertEqual(archive.main(), 0)
            self.assertEqual(json.loads(data_file.read_text()), {"2024-01-15": {"https://a.test": valid}})
            capture.assert_called_once_with("https://c.test")
            self.assertIn("only out-of-window captures", errors.getvalue())
            self.assertIn("new capture is outside the date window", errors.getvalue())

    def test_capture_is_requested_once_for_same_url_across_dates(self):
        capture = {"timestamp": "20261219000000", "url": "https://web.archive.org/web/20261219000000/https://a.test"}
        dates = {date(2024, 1, 15): {"first.md"}, date(2024, 2, 15): {"second.md"}}
        with (
            patch.object(archive, "find_snapshot", return_value=(None, False)),
            patch.object(archive, "request_capture", return_value=capture) as request,
        ):
            results = list(archive.process_url("https://a.test", dates))
        request.assert_called_once_with("https://a.test")
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result[2] is None and result[3] for result in results))

    def test_new_capture_is_accepted_outside_month_for_exempt_domains(self):
        capture = {"timestamp": "20261219000000", "url": "https://web.archive.org/web/20261219000000/x"}
        for url in ("https://imdb.com/title/tt1/", "https://goodreads.com/book/1", "https://youtu.be/video"):
            with (
                self.subTest(url=url),
                patch.object(archive, "find_snapshot", return_value=(None, False)),
                patch.object(archive, "request_capture", return_value=capture),
            ):
                result = list(archive.process_url(url, {date(2024, 1, 15): {"post.md"}}))
                self.assertEqual(result[0][2], capture)
                self.assertIsNone(result[0][3])

    def test_imdb_legacy_cache_is_refreshed_once_and_then_reused(self):
        url = "https://www.imdb.com/title/tt1/"
        old = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://www.imdb.com/title/tt1/"}
        closest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/https://www.imdb.com/title/tt1/"}
        with tempfile.TemporaryDirectory() as directory:
            data_file = Path(directory) / "wayback.json"
            data_file.write_text(json.dumps({"2024-01-15": {url: old}}))
            with (
                patch.object(sys, "argv", ["archive_links.py"]),
                patch.object(archive, "DATA_FILE", data_file),
                patch.object(archive, "published_links", return_value=[("post.md", date(2024, 1, 15), url, True)]),
                patch.object(archive, "find_snapshot", return_value=(closest, True)) as find,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(archive.main(), 0)
                self.assertEqual(archive.main(), 0)
            find.assert_called_once_with(url, date(2024, 1, 15))
            self.assertEqual(json.loads(data_file.read_text())["2024-01-15"][url],
                             {**closest, "closest_to_post_date": True})

    def test_goodreads_and_youtu_be_refresh_legacy_cache_once(self):
        for url in ("https://www.goodreads.com/book/1", "https://youtu.be/video"):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as directory:
                data_file = Path(directory) / "wayback.json"
                old = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/x"}
                closest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
                data_file.write_text(json.dumps({"2024-01-15": {url: old}}))
                with (
                    patch.object(sys, "argv", ["archive_links.py"]),
                    patch.object(archive, "DATA_FILE", data_file),
                    patch.object(archive, "published_links", return_value=[("post.md", date(2024, 1, 15), url, True)]),
                    patch.object(archive, "find_snapshot", return_value=(closest, True)) as find,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(archive.main(), 0)
                    self.assertEqual(archive.main(), 0)
                find.assert_called_once_with(url, date(2024, 1, 15))
                self.assertEqual(json.loads(data_file.read_text())["2024-01-15"][url],
                                 {**closest, "closest_to_post_date": True})

    @patch.object(archive, "urlopen")
    def test_api_error_is_not_treated_as_missing_archive(self, urlopen):
        response = io.BytesIO(b'{"archived_snapshots": {}, "error": {"code": "timeout"}}')
        urlopen.return_value.__enter__.return_value = response
        with self.assertRaisesRegex(RuntimeError, "availability error"):
            archive.request_json("https://archive.org/wayback/available", {"url": "https://a.test"})

    @patch.object(archive, "request_json")
    def test_checks_all_time_availability_before_requesting_a_capture(self, request):
        old = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/https://a.test"}
        request.side_effect = [None, old, old, old]
        self.assertEqual(archive.find_snapshot("https://a.test", date(2024, 1, 15)), (old, False))
        self.assertEqual(request.call_args_list[1].args[1], {"url": "https://a.test"})

    def test_fragment_is_preserved_in_archive_reference(self):
        snapshot = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://a.test"}
        with patch.object(archive, "find_snapshot", return_value=(snapshot, True)):
            result = list(archive.process_url("https://a.test#section", {date(2024, 1, 15): {"post.md"}}))
        self.assertEqual(result[0][2]["url"], snapshot["url"] + "#section")

    def test_lookup_failure_does_not_request_capture(self):
        errors = io.StringIO()
        with (
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path("/nonexistent/wayback.json")),
            patch.object(archive, "published_links", return_value=[
                ("content/posts/a.md", date(2024, 1, 15), "https://a.test", True),
            ]),
            patch.object(archive, "find_snapshot", side_effect=RuntimeError("unavailable")),
            patch.object(archive, "request_capture") as capture,
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(archive.main(), 1)
            capture.assert_not_called()
        self.assertIn("content/posts/a.md: https://a.test: unavailable", errors.getvalue())

    def test_hugo_renders_archive_only_for_matching_date_and_section(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            for name in ("layouts/_default/_markup", "layouts/_default", "layouts/partials/icons",
                         "content/posts", "content/snippets", "data"):
                (site / name).mkdir(parents=True, exist_ok=True)
            (site / "hugo.toml").write_text('baseURL = "https://blog.test/"\n', encoding="utf-8")
            (site / "layouts/_default/single.html").write_text("{{ .Content }}", encoding="utf-8")
            (site / "layouts/_default/_markup/render-link.html").write_text(
                (root / "layouts/_default/_markup/render-link.html").read_text(), encoding="utf-8"
            )
            (site / "layouts/partials/icons/external-link.html").write_text("", encoding="utf-8")
            (site / "layouts/partials/icons/internet-archive.html").write_text(
                (root / "layouts/partials/icons/internet-archive.html").read_text(), encoding="utf-8"
            )
            content = '---\ntitle: Test\ndate: 2024-01-15\n---\n[link](https://a.test/Path?one=1&two=2#section)\n'
            (site / "content/posts/one.md").write_text(content, encoding="utf-8")
            (site / "content/posts/two.md").write_text(content.replace("2024-01-15", "2024-01-16"), encoding="utf-8")
            (site / "content/snippets/one.md").write_text(content, encoding="utf-8")
            snapshot = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://a.test/Path?one=1&two=2#section"}
            (site / "data/wayback.json").write_text(json.dumps({
                "2024-01-15": {"https://a.test/Path?one=1&two=2#section": snapshot},
            }))
            build = subprocess.run(["hugo", "--source", directory], capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr + build.stdout)
            self.assertIn('href="https://web.archive.org/web/20240116000000/https://a.test/Path?one=1&amp;two=2#section"',
                          (site / "public/posts/one/index.html").read_text())
            self.assertIn('aria-label="Internet Archive copy of link"', (site / "public/posts/one/index.html").read_text())
            self.assertIn('<svg viewBox="0 0 24 24" fill="currentColor"', (site / "public/posts/one/index.html").read_text())
            self.assertNotIn("archive-reference-link", (site / "public/posts/two/index.html").read_text())
            self.assertNotIn("archive-reference-link", (site / "public/snippets/one/index.html").read_text())


if __name__ == "__main__":
    unittest.main()
