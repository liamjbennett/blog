import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import podcast_listening


class PodcastListeningTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db = podcast_listening.open_database(Path(self.temp_dir.name) / "stats.sqlite3")
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)

    def test_selects_nearest_seven_day_snapshot_for_same_account(self):
        record = podcast_listening.record_snapshot
        record(self.db, "account", self.now - timedelta(days=8), 100)
        expected = self.now - timedelta(days=7, hours=1)
        record(self.db, "account", expected, 200)
        record(self.db, "other", self.now - timedelta(days=7), 10000)
        record(self.db, "account", self.now - timedelta(days=6, hours=20), 300)
        self.assertEqual(record(self.db, "account", self.now, 500), (expected, 200))

    def test_initial_and_delayed_weekly_snapshots(self):
        record = podcast_listening.record_snapshot
        start = self.now - timedelta(days=9)
        self.assertIsNone(record(self.db, "account", start, 100))
        self.assertEqual(record(self.db, "account", self.now, 500), (start, 100))

    def test_decreasing_counter_is_rejected_without_recording(self):
        record = podcast_listening.record_snapshot
        record(self.db, "account", self.now - timedelta(days=7), 500)
        with self.assertRaisesRegex(RuntimeError, "counter decreased"):
            record(self.db, "account", self.now, 100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)

    @patch.object(podcast_listening.requests, "post")
    def test_fetch_total_and_reject_missing_value(self, post):
        response = Mock(ok=True, headers={"Content-Type": "application/json"})
        post.return_value = response
        response.json.return_value = {"timeListened": "1234"}
        self.assertEqual(podcast_listening.fetch_total_seconds("token", "device"), 1234)
        response.json.return_value = {}
        with self.assertRaisesRegex(RuntimeError, "invalid timeListened"):
            podcast_listening.fetch_total_seconds("token", "device")

    def test_main_saves_baseline_and_reports_observed_interval(self):
        output = io.StringIO()
        db_path = str(Path(self.temp_dir.name) / "main.sqlite3")
        with (
            patch.object(sys, "argv", ["podcast_listening.py", "--db", db_path]),
            patch.object(podcast_listening.pocketcasts, "get_credentials", return_value=("user", "password")),
            patch.object(podcast_listening.pocketcasts, "authenticate", return_value="token"),
            patch.object(podcast_listening, "fetch_total_seconds", side_effect=[100, 220]),
            patch.object(podcast_listening, "datetime", wraps=datetime) as clock,
            contextlib.redirect_stdout(output),
        ):
            clock.now.side_effect = [self.now - timedelta(days=7), self.now]
            self.assertEqual(podcast_listening.main(), 0)
            self.assertEqual(podcast_listening.main(), 0)
        self.assertIn("First snapshot saved", output.getvalue())
        self.assertIn("Earlier listening cannot be calculated", output.getvalue())
        self.assertIn("2.0 minutes of podcasts during the snapshot interval", output.getvalue())
        self.assertIn("Snapshot interval:", output.getvalue())

    def test_minutes_only_prints_rounded_total_or_nothing(self):
        output = io.StringIO()
        db_path = str(Path(self.temp_dir.name) / "minutes.sqlite3")
        with (
            patch.object(sys, "argv", ["podcast_listening.py", "--db", db_path, "--minutes-only"]),
            patch.object(podcast_listening.pocketcasts, "get_credentials", return_value=("user", "password")),
            patch.object(podcast_listening.pocketcasts, "authenticate", return_value="token"),
            patch.object(podcast_listening, "fetch_total_seconds", side_effect=[100, 7330]),
            patch.object(podcast_listening, "datetime", wraps=datetime) as clock,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            clock.now.side_effect = [self.now - timedelta(days=7), self.now]
            self.assertEqual(podcast_listening.main(), 0)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(podcast_listening.main(), 0)
        self.assertEqual(output.getvalue(), "120\n")


if __name__ == "__main__":
    unittest.main()
