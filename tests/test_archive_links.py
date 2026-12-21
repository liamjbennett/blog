import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_links as archive


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class ArchiveLinksTests(unittest.TestCase):
    def test_existing_wayback_links_are_silently_accepted_without_lookup(self):
        url = "https://web.archive.org/web/20250207185644/https://dearevanhansen.com/"
        output, errors = io.StringIO(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path(directory) / "wayback.json"),
            patch.object(archive, "published_links", return_value=[
                ("post.md", date(2025, 2, 8), url, True),
                ("raw.md", date(2025, 2, 8), url + "#section", False),
            ]),
            patch.object(archive, "request_json") as lookup,
            patch.object(archive, "request_capture") as capture,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(archive.main(), 0)
            lookup.assert_not_called()
            capture.assert_not_called()
            self.assertFalse(archive.DATA_FILE.exists())
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")

    def test_manual_capture_overrides_cached_lookup_and_preserves_fragment(self):
        url = "https://example.test/page?one=1&two=2"
        capture_url = "https://web.archive.org/web/20251203070712/" + url
        checked = date.today() - timedelta(days=59)
        with tempfile.TemporaryDirectory() as directory:
            manual_file = Path(directory) / "wayback-manual.json"
            manual_file.write_text(json.dumps({url: {"url": capture_url, "last_checked": checked.isoformat()}}))
            data_file = Path(directory) / "wayback.json"
            data_file.write_text(json.dumps({"2024-01-15": {url + "#section": {
                "url": "https://web.archive.org/web/20200101000000/" + url,
                "timestamp": "20200101000000", "closest_to_post_date": True,
            }}}))
            output = io.StringIO()
            with (
                patch.object(sys, "argv", ["archive_links.py"]),
                patch.object(archive, "MANUAL_FILE", manual_file),
                patch.object(archive, "DATA_FILE", data_file),
                patch.object(archive, "published_links", return_value=[
                    ("post.md", date(2024, 1, 15), url + "#section", True),
                ]),
                patch.object(archive, "find_snapshot") as find,
                patch.object(archive, "request_capture") as capture,
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(archive.main(), 0)
                self.assertEqual(archive.main(), 0)
            find.assert_not_called()
            capture.assert_not_called()
            self.assertEqual(json.loads(data_file.read_text())["2024-01-15"][url + "#section"], {
                "url": capture_url + "#section", "timestamp": "20251203070712",
                "manually_checked": checked.isoformat(),
            })
            self.assertEqual(output.getvalue().count("Archived:"), 1)

    def test_expired_manual_capture_warns_and_removes_manual_cache_without_lookup(self):
        url = "https://example.test/page"
        capture_url = "https://web.archive.org/web/20251203070712/" + url
        checked = date.today() - timedelta(days=60)
        with tempfile.TemporaryDirectory() as directory:
            manual_file = Path(directory) / "wayback-manual.json"
            manual_file.write_text(json.dumps({url: {"url": capture_url, "last_checked": checked.isoformat()}}))
            data_file = Path(directory) / "wayback.json"
            data_file.write_text(json.dumps({"2024-01-15": {url: {
                "url": capture_url, "timestamp": "20251203070712",
                "manually_checked": checked.isoformat(), "closest_to_post_date": True,
            }}}))
            errors = io.StringIO()
            with (
                patch.object(sys, "argv", ["archive_links.py"]),
                patch.object(archive, "MANUAL_FILE", manual_file),
                patch.object(archive, "DATA_FILE", data_file),
                patch.object(archive, "published_links", return_value=[
                    ("post.md", date(2024, 1, 15), url, True),
                ]),
                patch.object(archive, "find_snapshot") as find,
                patch.object(archive, "request_capture") as capture,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                self.assertEqual(archive.main(), 0)
            find.assert_not_called()
            capture.assert_not_called()
            self.assertEqual(json.loads(data_file.read_text()), {"2024-01-15": {}})
            self.assertIn(f"Warning: post.md: {url}: manual archive capture last checked {checked}", errors.getvalue())
            self.assertIn("verification is due after 60 days", errors.getvalue())

    def test_invalid_manual_capture_entries_fail_before_scanning(self):
        url = "https://example.test/page"
        capture_url = "https://web.archive.org/web/20251203070712/" + url
        for record in (
            {"url": capture_url, "last_checked": "not-a-date"},
            {"url": capture_url, "last_checked": (date.today() + timedelta(days=1)).isoformat()},
            {"url": capture_url.replace("example.test", "other.test"), "last_checked": date.today().isoformat()},
            {"url": "https://example.test/page", "last_checked": date.today().isoformat()},
        ):
            with self.subTest(record=record), tempfile.TemporaryDirectory() as directory:
                manual_file = Path(directory) / "wayback-manual.json"
                manual_file.write_text(json.dumps({url: record}))
                errors = io.StringIO()
                with (
                    patch.object(sys, "argv", ["archive_links.py"]),
                    patch.object(archive, "MANUAL_FILE", manual_file),
                    patch.object(archive, "published_links") as scan,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(errors),
                ):
                    self.assertEqual(archive.main(), 1)
                scan.assert_not_called()
                self.assertIn("Error:", errors.getvalue())
                self.assertIn("wayback-manual.json", errors.getvalue())

    def test_all_domains_use_closest_capture_regardless_of_age(self):
        for timestamp in ("20200116000000", "20281219000000"):
            closest = {"timestamp": timestamp, "url": f"https://web.archive.org/web/{timestamp}/x"}
            for url in ("https://example.com/page", "https://www.imdb.com/title/tt123/",
                        "https://www.goodreads.com/book/1", "https://www.youtube.com/watch?v=video"):
                with self.subTest(timestamp=timestamp, url=url), patch.object(
                    archive, "request_json", return_value=closest
                ) as request:
                    self.assertEqual(archive.find_snapshot(url, date(2024, 1, 15)), closest)
                    request.assert_called_once_with("https://archive.org/wayback/available",
                                                    {"url": url, "timestamp": "20240115000000"})

    def test_all_domains_require_date_specific_result(self):
        latest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
        for url in ("https://example.com/page", "https://www.goodreads.com/book/1",
                    "https://www.youtube.com/watch?v=video"):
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

    def test_main_saves_old_and_new_captures_outside_former_window(self):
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
                    "https://a.test": valid,
                    "https://b.test": old,
                    "https://c.test": None,
                }[url]),
                patch.object(archive, "request_capture", return_value=fresh) as capture,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                self.assertEqual(archive.main(), 0)
            self.assertEqual(json.loads(data_file.read_text()), {"2024-01-15": {
                "https://a.test": {**valid, "closest_to_post_date": True},
                "https://b.test": {**old, "closest_to_post_date": True},
                "https://c.test": {**fresh, "closest_to_post_date": True},
            }})
            capture.assert_called_once_with("https://c.test")
            self.assertEqual(errors.getvalue(), "")

    def test_capture_is_requested_once_for_same_url_across_dates(self):
        capture = {"timestamp": "20261219000000", "url": "https://web.archive.org/web/20261219000000/https://a.test"}
        dates = {date(2024, 1, 15): {"first.md"}, date(2024, 2, 15): {"second.md"}}
        with (
            patch.object(archive, "find_snapshot", return_value=None),
            patch.object(archive, "request_capture", return_value=capture) as request,
        ):
            results = list(archive.process_url("https://a.test", dates))
        request.assert_called_once_with("https://a.test")
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result[2] == capture and result[3] is None for result in results))

    def test_new_capture_is_accepted_regardless_of_domain(self):
        capture = {"timestamp": "20261219000000", "url": "https://web.archive.org/web/20261219000000/x"}
        for url in ("https://example.com/page", "https://imdb.com/title/tt1/", "https://goodreads.com/book/1",
                    "https://www.youtube.com/watch?v=video"):
            with (
                self.subTest(url=url),
                patch.object(archive, "find_snapshot", return_value=None),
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
                patch.object(archive, "find_snapshot", return_value=closest) as find,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(archive.main(), 0)
                self.assertEqual(archive.main(), 0)
            find.assert_called_once_with(url, date(2024, 1, 15))
            self.assertEqual(json.loads(data_file.read_text())["2024-01-15"][url],
                             {**closest, "closest_to_post_date": True})

    def test_all_domains_refresh_legacy_cache_once(self):
        for url in ("https://example.com/page", "https://www.goodreads.com/book/1",
                    "https://www.youtube.com/watch?v=video"):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as directory:
                data_file = Path(directory) / "wayback.json"
                old = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/x"}
                closest = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/x"}
                data_file.write_text(json.dumps({"2024-01-15": {url: old}}))
                with (
                    patch.object(sys, "argv", ["archive_links.py"]),
                    patch.object(archive, "DATA_FILE", data_file),
                    patch.object(archive, "published_links", return_value=[("post.md", date(2024, 1, 15), url, True)]),
                    patch.object(archive, "find_snapshot", return_value=closest) as find,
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
        request.side_effect = [None, old]
        with self.assertRaisesRegex(RuntimeError, "date-specific closest"):
            archive.find_snapshot("https://a.test", date(2024, 1, 15))
        self.assertEqual(request.call_args_list[1].args[1], {"url": "https://a.test"})

    @patch.object(archive, "request_json", return_value=None)
    def test_missing_capture_is_confirmed_before_saving(self, request):
        self.assertIsNone(archive.find_snapshot("https://a.test#section", date(2024, 1, 15)))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[1],
                         {"url": "https://a.test", "timestamp": "20240115000000"})
        self.assertEqual(request.call_args_list[1].args[1], {"url": "https://a.test"})

    def test_fragment_is_preserved_in_archive_reference(self):
        snapshot = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://a.test"}
        with patch.object(archive, "find_snapshot", return_value=snapshot):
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

    def test_confirmed_blocked_url_is_skipped_without_requests(self):
        url = ("https://support.microsoft.com/en-gb/topic/"
               "get-started-editing-with-copilot-in-office-6d043333-6eeb-49d8-a80c-681d29ab7c04")
        output, errors = TerminalOutput(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(archive.os.environ, {"TERM": "xterm", "NO_COLOR": ""}),
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path(directory) / "wayback.json"),
            patch.object(archive, "published_links", return_value=[
                ("post.md", date(2026, 6, 14), url, True),
                ("other.md", date(2026, 6, 15), url + "#section", True),
            ]),
            patch.object(archive, "request_json") as lookup,
            patch.object(archive, "request_capture") as capture,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(archive.main(), 0)
            self.assertEqual(archive.main(), 0)
            lookup.assert_not_called()
            capture.assert_not_called()
            self.assertFalse(archive.DATA_FILE.exists())
        self.assertEqual(output.getvalue(), (
            f"\033[36mSkipped:\033[0m post.md: {url}: Target blocks the Internet Archive crawler\n"
            f"\033[36mSkipped:\033[0m other.md: {url}#section: Target blocks the Internet Archive crawler\n"
        ) * 2)
        self.assertEqual(errors.getvalue(), "")

    def test_unconfirmed_520_remains_an_error(self):
        url = "https://example.com/page"
        errors = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path(directory) / "wayback.json"),
            patch.object(archive, "published_links", return_value=[
                ("post.md", date(2026, 6, 14), url, True),
            ]),
            patch.object(archive, "find_snapshot", return_value=None),
            patch.object(archive, "build_opener") as opener,
            contextlib.redirect_stderr(errors),
        ):
            opener.return_value.open.side_effect = HTTPError(url, 520, "UNKNOWN", {}, None)
            self.assertEqual(archive.main(), 1)
            self.assertFalse(archive.DATA_FILE.exists())
        self.assertIn("Error: post.md: https://example.com/page:", errors.getvalue())
        self.assertIn("HTTP Error 520: UNKNOWN", errors.getvalue())

    def test_invalid_skip_data_is_reported(self):
        errors = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            skip_file = Path(directory) / "skip.json"
            skip_file.write_text('{"https://example.com/": ""}')
            with (
                patch.object(sys, "argv", ["archive_links.py"]),
                patch.object(archive, "DATA_FILE", Path(directory) / "wayback.json"),
                patch.object(archive, "SKIP_FILE", skip_file),
                contextlib.redirect_stderr(errors),
            ):
                self.assertEqual(archive.main(), 1)
        self.assertIn("Wayback skip data must map URLs to non-empty reasons", errors.getvalue())

    def test_main_colours_status_labels_for_terminal_output(self):
        post_date = date(2024, 1, 15)
        valid = {"timestamp": "20240116000000", "url": "https://web.archive.org/web/20240116000000/https://a.test"}
        old = {"timestamp": "20200116000000", "url": "https://web.archive.org/web/20200116000000/https://b.test"}
        links = [
            ("existing.md", post_date, "https://web.archive.org/web/1/https://a.test", True),
            ("raw.md", post_date, "https://raw.test", False),
            *[("post.md", post_date, f"https://{name}.test", True) for name in "abc"],
        ]
        output, errors = TerminalOutput(), TerminalOutput()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(archive.os.environ, {"TERM": "xterm", "NO_COLOR": ""}),
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path(directory) / "wayback.json"),
            patch.object(archive, "published_links", return_value=links),
            patch.object(archive, "find_snapshot", side_effect=[valid, old, RuntimeError("unavailable")]),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(archive.main(), 1)
        self.assertEqual(output.getvalue(), (
            "\033[32mArchived:\033[0m post.md: https://a.test\n"
            "\033[32mArchived:\033[0m post.md: https://b.test\n"
        ))
        self.assertEqual(errors.getvalue(), (
            "\033[33mWarning:\033[0m raw.md: link bypasses the Markdown render hook: https://raw.test\n"
            "\033[31mError:\033[0m post.md: https://c.test: unavailable\n"
        ))

    def test_colour_is_decided_independently_for_each_stream(self):
        output, errors = io.StringIO(), TerminalOutput()
        with (
            patch.dict(archive.os.environ, {"TERM": "xterm", "NO_COLOR": ""}),
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path("/nonexistent/wayback.json")),
            patch.object(archive, "published_links", return_value=[
                ("raw.md", date(2024, 1, 15), "https://raw.test", False),
            ]),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            archive.print_status("Archived", "example", file=sys.stdout)
            self.assertEqual(archive.main(), 0)
        self.assertEqual(output.getvalue(), "Archived: example\n")
        self.assertEqual(errors.getvalue(), "\033[33mWarning:\033[0m raw.md: "
                         "link bypasses the Markdown render hook: https://raw.test\n")

    def test_no_colour_for_redirects_no_color_or_dumb_terminal(self):
        for output, environment in (
            (io.StringIO(), {"TERM": "xterm", "NO_COLOR": ""}),
            (TerminalOutput(), {"TERM": "xterm", "NO_COLOR": "1"}),
            (TerminalOutput(), {"TERM": "dumb", "NO_COLOR": ""}),
        ):
            with self.subTest(environment=environment, tty=output.isatty()), patch.dict(archive.os.environ, environment):
                archive.print_status("Error", "example", file=output)
                self.assertEqual(output.getvalue(), "Error: example\n")

    def test_fatal_error_is_coloured_on_terminal(self):
        errors = TerminalOutput()
        with (
            patch.dict(archive.os.environ, {"TERM": "xterm", "NO_COLOR": ""}),
            patch.object(sys, "argv", ["archive_links.py"]),
            patch.object(archive, "DATA_FILE", Path("/nonexistent/wayback.json")),
            patch.object(archive, "published_links", side_effect=RuntimeError("unavailable")),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(archive.main(), 1)
        self.assertEqual(errors.getvalue(), "\033[31mError:\033[0m unavailable\n")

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
