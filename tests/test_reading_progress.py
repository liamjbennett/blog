import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reading_progress as reading


NEUROMANCER = {"id": 1, "title": "Neuromancer\n        (Sprawl, #1)", "status": "currently_reading",
               "manual_total_pages": 280, "author": "William Gibson"}


def session(book_id, start, end, started_at="2026-12-09T20:00:00Z"):
    return {"book_id": book_id, "percent_at_start": start, "percent_at_end": end, "started_at": started_at}


class PreviousWeeknoteTests(unittest.TestCase):
    def test_uses_latest_weeknote_before_today_with_a_book_line(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "2026").mkdir()
            (root / "2026" / "2026-11-28-weeknote-48.md").write_text(
                "* 30 book pages read (Old Book - p0-p30)\n")
            (root / "2026" / "2026-12-05-weeknote-49.md").write_text(
                "* XX book pages read\n")
            (root / "2026" / "2026-12-12-weeknote-50.md").write_text(
                "* 5 book pages read (Today - p1-6)\n")
            previous = reading.previous_book(root, date(2026, 12, 12))
        self.assertEqual(previous, reading.PreviousBook("Old Book", None, 30, False))

    def test_parses_linked_finished_line(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "2026").mkdir()
            (root / "2026" / "2026-12-05-weeknote-49.md").write_text(
                "* 75 book pages read ([36 Streets](https://www.goodreads.com/x) - p264-p339) - Finished\n")
            previous = reading.previous_book(root, date(2026, 12, 12))
        self.assertEqual(previous, reading.PreviousBook("36 Streets", "https://www.goodreads.com/x", 339, True))


class BuildLinesTests(unittest.TestCase):
    @patch.object(reading, "goodreads_url")
    def test_same_book_continues_from_previous_weeknote_page_and_link(self, goodreads_url):
        previous = reading.PreviousBook("Neuromancer", "https://www.goodreads.com/n", 128, False)
        sessions = [session(1, 0.44, 0.46, "2026-12-05T20:00:00Z"), session(1, 0.46, 0.50)]
        lines = reading.build_lines(sessions, {1: NEUROMANCER}, previous)
        self.assertEqual(lines, ["* 12 book pages read ([Neuromancer](https://www.goodreads.com/n) - p128-140)"])
        goodreads_url.assert_not_called()

    @patch.object(reading, "goodreads_url", return_value="https://www.goodreads.com/new")
    def test_new_book_starts_from_session_position_and_marks_finished(self, goodreads_url):
        previous = reading.PreviousBook("Count Zero", None, 200, False)
        book = {**NEUROMANCER, "status": "finished"}
        lines = reading.build_lines([session(1, 0.9, 1.0)], {1: book}, previous)
        self.assertEqual(
            lines, ["* 28 book pages read ([Neuromancer](https://www.goodreads.com/new) - p252-280) - Finished"])
        goodreads_url.assert_called_once_with("Neuromancer", ["william", "gibson"])

    def test_missing_page_count_is_an_error(self):
        book = {**NEUROMANCER, "manual_total_pages": None}
        with self.assertRaisesRegex(RuntimeError, "no page count"):
            reading.build_lines([session(1, 0.4, 0.5)], {1: book}, None)


class GoodreadsTests(unittest.TestCase):
    @patch.object(reading, "goodreads_search")
    def test_prefers_result_by_same_author(self, search):
        search.return_value = [
            {"bookUrl": "/book/show/50027.Homeland?from_search=true", "author": {"name": "R.A. Salvatore"}},
            {"bookUrl": "/book/show/12917338-homeland", "author": {"name": "Cory Doctorow"}},
        ]
        self.assertEqual(reading.goodreads_url("Homeland", ["cory", "doctorow"]),
                         "https://www.goodreads.com/book/show/12917338-homeland")


if __name__ == "__main__":
    unittest.main()
