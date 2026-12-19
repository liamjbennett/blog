import contextlib
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tv_watching_history as history


class WatchingHistoryTests(unittest.TestCase):
    @patch.object(history, "get_json")
    def test_project_search_paginates_and_requires_exact_name(self, get_json):
        get_json.side_effect = [
            {"results": [{"name": "TV & Films archive", "id": "wrong"}], "next_cursor": "next"},
            {"results": [{"name": "TV & Films", "id": "right"}], "next_cursor": None},
        ]
        self.assertEqual(history.get_project_id("token"), "right")
        self.assertEqual(get_json.call_args.kwargs["params"]["cursor"], "next")

    @patch.object(history, "get_json")
    def test_completed_tasks_query_uses_seven_day_window_and_items(self, get_json):
        get_json.return_value = {"items": [{"content": "Example - S01"}]}
        now = datetime(2026, 12, 12, 14, tzinfo=timezone.utc)
        self.assertEqual(history.get_completed_tasks("token", "project", now), ["Example - S01"])
        params = get_json.call_args.kwargs["params"]
        self.assertEqual(params["project_id"], "project")
        self.assertEqual(params["since"], (now - timedelta(days=7)).isoformat())
        self.assertEqual(params["until"], now.isoformat())

    @patch.object(history, "get_json")
    def test_pagination_rejects_repeated_cursor(self, get_json):
        get_json.return_value = {"items": [], "next_cursor": "same"}
        with self.assertRaisesRegex(RuntimeError, "pagination cursor"):
            history.todoist_pages("token", "tasks", {}, "items")

    @patch.object(history, "search_imdb")
    def test_imdb_selects_first_title_and_removes_season_suffix(self, search):
        search.return_value = [{"id": "tt123", "l": "Example"}, {"id": "tt456", "l": "Example 2"}]
        self.assertEqual(history.choose_imdb_url("Example - S01 + S02"), "https://www.imdb.com/title/tt123/")
        search.assert_called_once_with("Example")

    @patch.object(history, "search_imdb", return_value=[])
    def test_imdb_reports_missing_match(self, search):
        with self.assertRaisesRegex(RuntimeError, "No IMDb title found"):
            history.choose_imdb_url("Unknown")

    @patch.object(history, "get_json")
    def test_imdb_ignores_non_title_suggestions(self, get_json):
        get_json.return_value = {"d": [
            {"id": "nm123", "l": "Person"},
            {"id": "tt456", "l": "Title"},
        ]}
        self.assertEqual(history.choose_imdb_url("Title"), "https://www.imdb.com/title/tt456/")

    def test_markdown_preserves_task_name(self):
        self.assertEqual(
            history.format_item("Title [US] - S01", "https://www.imdb.com/title/tt123/"),
            r"* [Title \[US\] - S01](https://www.imdb.com/title/tt123/)",
        )

    def test_group_seasons_sorts_and_deduplicates_without_reordering_other_tasks(self):
        self.assertEqual(
            history.group_seasons([
                "Example - S10", "Film", "Other - S01", "Example - S04 & S05",
                "Example - s5", "Example 2 - S01", "Example - S02",
            ]),
            ["Example - S02+S04+S05+S10", "Film", "Other - S01", "Example 2 - S01"],
        )

    def test_group_seasons_preserves_single_entries(self):
        self.assertEqual(
            history.group_seasons(["Example – S01, S02", "Film", "Example"]),
            ["Example – S01, S02", "Film", "Example"],
        )

    def test_main_outputs_only_markdown(self):
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", ["tv_watching_history.py"]),
            patch.object(history, "get_token", return_value="token"),
            patch.object(history, "get_project_id", return_value="project"),
            patch.object(history, "get_completed_tasks", return_value=["Example - S01"]),
            patch.object(history, "search_imdb", return_value=[{"id": "tt123", "l": "Example", "y": 2020}]),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(history.main(), 0)
        self.assertEqual(output.getvalue(), "* [Example - S01](https://www.imdb.com/title/tt123/)\n")
        self.assertEqual(errors.getvalue(), "")

    def test_main_combines_seasons_before_imdb_lookup(self):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["tv_watching_history.py"]),
            patch.object(history, "get_token", return_value="token"),
            patch.object(history, "get_project_id", return_value="project"),
            patch.object(history, "get_completed_tasks", return_value=["The Resident - S05", "The Resident - S04"]),
            patch.object(history, "search_imdb", return_value=[{"id": "tt6483832", "l": "The Resident"}]) as search,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(history.main(), 0)
        self.assertEqual(output.getvalue(), "* [The Resident - S04+S05](https://www.imdb.com/title/tt6483832/)\n")
        search.assert_called_once_with("The Resident")


if __name__ == "__main__":
    unittest.main()
