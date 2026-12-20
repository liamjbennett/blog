#!/usr/bin/env python3
"""Run maintenance with compact status rows and full output saved to logs.

Colours are enabled on terminals unless NO_COLOR is set or TERM is dumb.
Dead-link status rows include Dead and Unchanged counts when a summary is available.
Archive status rows include Error and Warning counts from the script's output.
"""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).parent

UPDATE_SCRIPTS = [
    ("update-now.py", "📝", "Updating now page"),
    ("update-pocketcasts.py", "🎧", "Updating Pocket Casts"),
    ("update-podroll.py", "📻", "Updating podroll"),
    ("update-readwise-bookmarks.py", "📚", "Updating Readwise bookmarks"),
    ("update-theme.py", "🎨", "Updating theme"),
    ("check_dead_links.py", "🔗", "Checking and fixing dead links"),
    ("archive_links.py", "🏛️", "Updating archive references"),
]


def coloured(text, colour):
    if sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb":
        return f"\033[{colour}m{text}\033[0m"
    return text


def main():
    logs = Path(tempfile.mkdtemp(prefix="blog-maintenance-"))
    failed = []
    for script, icon, label in UPDATE_SCRIPTS:
        path = SCRIPTS_DIR / script
        print(coloured(f"{icon} {label}", "36"), end=" ... ", flush=True)
        command = [sys.executable, str(path)]
        if script == "check_dead_links.py":
            command.append("--fix")
        log_path = logs / f"{Path(script).stem}.log"
        with log_path.open("w", encoding="utf-8") as log:
            try:
                result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
            except OSError as error:
                log.write(f"Could not start {script}: {error}\n")
                print(coloured(f"❌ Could not start — {error} (see {log_path.name})", "31"))
                failed.append(script)
                continue
        counts = None
        warnings = 0
        errors = 0
        with log_path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                warnings += line.lstrip().startswith(("Warning:", "WARNING:", "⚠"))
                errors += line.lstrip().startswith(("Error:", "ERROR:"))
                if script == "check_dead_links.py":
                    summary = re.fullmatch(
                        r"Checked \d+ local and \d+ external URLs: (?:\d+ fixed, )?"
                        r"(\d+) dead, (\d+) unchanged; .+", line.strip()
                    )
                    if summary:
                        counts = f"{summary[1]} Dead, {summary[2]} Unchanged"
        if script == "archive_links.py":
            counts = f"{errors} Errors, {warnings} Warnings"
        if result.returncode:
            detail = f"{counts}; " if counts else ""
            print(coloured(f"❌ Failed ({detail}exit {result.returncode}; see {log_path.name})", "31"))
            failed.append(script)
        else:
            if warnings:
                detail = counts or f"{warnings} warning(s)"
                print(coloured(f"⚠️ Done ({detail}; see {log_path.name})", "33"))
            else:
                detail = f" ({counts})" if counts else ""
                print(coloured(f"✅ Done{detail}", "32"))

    print(f"\n📂 Full output: {logs}")
    if failed:
        print(coloured(f"❌ {len(failed)} action(s) failed: {', '.join(failed)}", "31"))
        sys.exit(1)
    print(coloured("✅ Maintenance complete", "32"))


if __name__ == "__main__":
    main()
