import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintain


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class MaintenanceTests(unittest.TestCase):
    def test_dead_links_are_fixed_before_archive_references_are_updated(self):
        with (
            tempfile.TemporaryDirectory() as logs,
            patch.object(maintain.tempfile, "mkdtemp", return_value=logs),
            patch.object(maintain.subprocess, "run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            run.return_value.returncode = 0
            maintain.main()
        commands = [call.args[0] for call in run.call_args_list]
        fix = [sys.executable, str(maintain.SCRIPTS_DIR / "check_dead_links.py"), "--fix"]
        archive = [sys.executable, str(maintain.SCRIPTS_DIR / "archive_links.py")]
        self.assertIn(fix, commands)
        self.assertLess(commands.index(fix), commands.index(archive))

    def test_compact_rows_preserve_logs_warnings_and_failures(self):
        actions = [
            ("update-now.py", "📝", "Updating now page"),
            ("check_dead_links.py", "🔗", "Checking and fixing dead links"),
            ("archive_links.py", "🏛️", "Updating archive references"),
        ]
        child_output = {
            "update-now.py": "Lots of successful output\nMore output\n",
            "check_dead_links.py": "Dead: https://example.test/\nDetailed failure\n",
            "archive_links.py": "Warning: capture needs review\nMore archive output\n",
        }
        for terminal, environment, colours in (
            (True, {"TERM": "xterm", "NO_COLOR": ""}, True),
            (False, {"TERM": "xterm", "NO_COLOR": ""}, False),
            (True, {"TERM": "xterm", "NO_COLOR": "1"}, False),
            (True, {"TERM": "dumb", "NO_COLOR": ""}, False),
        ):
            with self.subTest(terminal=terminal, environment=environment), tempfile.TemporaryDirectory() as logs:
                output = TerminalOutput() if terminal else io.StringIO()

                def run(command, stdout, stderr):
                    self.assertEqual(stderr, subprocess.STDOUT)
                    script = Path(command[1]).name
                    stdout.write(child_output[script])
                    return subprocess.CompletedProcess(command, 1 if script == "check_dead_links.py" else 0)

                with (
                    patch.object(maintain, "UPDATE_SCRIPTS", actions),
                    patch.object(maintain.tempfile, "mkdtemp", return_value=logs),
                    patch.object(maintain.subprocess, "run", side_effect=run) as execute,
                    patch.dict(maintain.os.environ, environment),
                    contextlib.redirect_stdout(output),
                    self.assertRaises(SystemExit) as raised,
                ):
                    maintain.main()
                self.assertEqual(raised.exception.code, 1)
                self.assertEqual(execute.call_count, 3)
                text = output.getvalue()
                rows = text.splitlines()[:3]
                self.assertEqual(len(rows), 3)
                for (_, icon, label), row in zip(actions, rows):
                    self.assertIn(f"{icon} {label}", row)
                self.assertIn("✅ Done", rows[0])
                self.assertIn("❌ Failed (exit 1; see check_dead_links.log)", rows[1])
                self.assertIn("⚠️ Done (0 Errors, 1 Warnings; see archive_links.log)", rows[2])
                self.assertEqual("\033[" in text, colours)
                self.assertIn(f"Full output: {logs}", text)
                self.assertIn("1 action(s) failed: check_dead_links.py", text)
                for script, detail in child_output.items():
                    self.assertNotIn(detail, text)
                    self.assertEqual((Path(logs) / f"{Path(script).stem}.log").read_text(), detail)

    def test_script_start_failure_is_reported_and_does_not_stop_other_actions(self):
        with (
            tempfile.TemporaryDirectory() as logs,
            patch.object(maintain.tempfile, "mkdtemp", return_value=logs),
            patch.object(maintain, "UPDATE_SCRIPTS", maintain.UPDATE_SCRIPTS[:2]),
            patch.object(maintain.subprocess, "run", side_effect=[
                OSError("cannot launch"), subprocess.CompletedProcess([], 0),
            ]) as run,
            contextlib.redirect_stdout(io.StringIO()) as output,
            self.assertRaises(SystemExit),
        ):
            maintain.main()
        self.assertEqual(run.call_count, 2)
        self.assertIn("❌ Could not start", output.getvalue())
        self.assertIn("cannot launch", output.getvalue())
        self.assertIn("✅ Done", output.getvalue())

    def test_dead_link_row_uses_summary_counts(self):
        for dead, unchanged in ((2, 3), (0, 0)):
            with self.subTest(dead=dead, unchanged=unchanged), tempfile.TemporaryDirectory() as logs:
                output = io.StringIO()
                returncode = 1 if dead or unchanged else 0

                def run(command, stdout, stderr):
                    stdout.write(
                        "Dead: https://example.test/one\n"
                        "Dead: https://example.test/two\n"
                        "Dead: https://example.test/three\n"
                        f"Checked 4 local and 12 external URLs: 7 fixed, {dead} dead, "
                        f"{unchanged} unchanged; 0 non-HTTP and 1 archive.org links skipped.\n"
                    )
                    return subprocess.CompletedProcess(command, returncode)

                with (
                    patch.object(maintain, "UPDATE_SCRIPTS", [
                        ("check_dead_links.py", "🔗", "Checking and fixing dead links"),
                    ]),
                    patch.object(maintain.tempfile, "mkdtemp", return_value=logs),
                    patch.object(maintain.subprocess, "run", side_effect=run),
                    contextlib.redirect_stdout(output),
                ):
                    if returncode:
                        with self.assertRaises(SystemExit) as raised:
                            maintain.main()
                        self.assertEqual(raised.exception.code, 1)
                    else:
                        maintain.main()
                row = output.getvalue().splitlines()[0]
                self.assertIn(f"{dead} Dead, {unchanged} Unchanged", row)
                self.assertIn("❌ Failed" if returncode else "✅ Done", row)
                if returncode:
                    self.assertIn("see check_dead_links.log", row)

    def test_archive_row_counts_errors_and_warnings(self):
        for errors, warnings in ((2, 3), (0, 2), (0, 0), (1, 0)):
            with self.subTest(errors=errors, warnings=warnings), tempfile.TemporaryDirectory() as logs:
                output = io.StringIO()
                returncode = 1 if errors else 0
                detail = (
                    "Archived: https://example.test/Errors-and-Warnings\n"
                    "Skipped: https://example.test/ Error: not a status\n"
                    + "Error: capture failed\n" * errors
                    + "Warning: manual review needed; Error: mentioned here\n" * warnings
                )

                def run(command, stdout, stderr):
                    stdout.write(detail)
                    return subprocess.CompletedProcess(command, returncode)

                with (
                    patch.object(maintain, "UPDATE_SCRIPTS", [
                        ("archive_links.py", "🏛️", "Updating archive references"),
                    ]),
                    patch.object(maintain.tempfile, "mkdtemp", return_value=logs),
                    patch.object(maintain.subprocess, "run", side_effect=run),
                    contextlib.redirect_stdout(output),
                ):
                    if returncode:
                        with self.assertRaises(SystemExit) as raised:
                            maintain.main()
                        self.assertEqual(raised.exception.code, 1)
                    else:
                        maintain.main()
                row = output.getvalue().splitlines()[0]
                self.assertIn(f"{errors} Errors, {warnings} Warnings", row)
                status = "❌ Failed" if errors else "⚠️ Done" if warnings else "✅ Done"
                self.assertIn(status, row)
                if errors or warnings:
                    self.assertIn("see archive_links.log", row)
                self.assertEqual((Path(logs) / "archive_links.log").read_text(), detail)


if __name__ == "__main__":
    unittest.main()
