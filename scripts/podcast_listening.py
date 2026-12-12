#!/usr/bin/env python3
"""Track Pocket Casts listening time using snapshots of its lifetime counter.

Run this script once a week. The first run saves a baseline; later runs compare
the current total with the saved reading closest to seven days earlier. The
reported interval is the actual snapshot interval, not necessarily exactly
seven days.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import sqlite3
import sys
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    print("Error: requests library not found. Use the blog virtual environment or install scripts/requirements.txt.", file=sys.stderr)
    sys.exit(1)

pocketcasts = importlib.import_module("update-podroll")

DEFAULT_DB = Path.home() / ".local" / "share" / "pocketcasts" / "listening-stats.sqlite3"
WINDOW = timedelta(days=7)


def fetch_total_seconds(token: str, device_id: str) -> int:
    response = requests.post(
        f"{pocketcasts.POCKETCASTS_API}/user/stats/summary",
        headers={"Authorization": f"Bearer {token}"},
        json={"deviceId": device_id, "deviceType": 2},
        timeout=30,
    )
    data = pocketcasts.parse_json_response(response, "listening stats lookup")
    if not response.ok:
        message = data.get("errorMessage") or data.get("message") or response.reason
        raise RuntimeError(f"Pocket Casts listening stats lookup failed: {message}")

    raw_total = data.get("timeListened")
    if isinstance(raw_total, bool) or not isinstance(raw_total, (int, str)):
        raise RuntimeError("Pocket Casts returned an invalid timeListened value")
    try:
        total = int(raw_total)
    except ValueError as error:
        raise RuntimeError("Pocket Casts returned an invalid timeListened value") from error
    if total < 0:
        raise RuntimeError("Pocket Casts returned a negative timeListened value")
    return total


def open_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS snapshots "
        "(account TEXT NOT NULL, recorded_at TEXT NOT NULL, total_seconds INTEGER NOT NULL, "
        "PRIMARY KEY (account, recorded_at))"
    )
    return db


def record_snapshot(
    db: sqlite3.Connection, account: str, now: datetime, total: int
) -> tuple[datetime, int] | None:
    if now.utcoffset() is None:
        raise ValueError("Snapshot time must include a timezone")
    now = now.astimezone(timezone.utc)
    latest = db.execute(
        "SELECT recorded_at, total_seconds FROM snapshots WHERE account = ? "
        "ORDER BY recorded_at DESC LIMIT 1",
        (account,),
    ).fetchone()
    if latest and (datetime.fromisoformat(latest[0]) >= now or latest[1] > total):
        raise RuntimeError(
            "The latest snapshot is in the future or the listening counter decreased; "
            "check your system clock and Pocket Casts sync before retrying."
        )

    cutoff = now - WINDOW
    rows = db.execute(
        "SELECT recorded_at, total_seconds FROM snapshots "
        "WHERE account = ?",
        (account,),
    ).fetchall()
    candidates = [(datetime.fromisoformat(date), seconds) for date, seconds in rows]
    baseline = min(candidates, key=lambda item: abs(item[0] - cutoff), default=None)

    with db:
        db.execute(
            "INSERT INTO snapshots (account, recorded_at, total_seconds) VALUES (?, ?, ?)",
            (account, now.isoformat(), total),
        )
    return baseline


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="snapshot database path")
    parser.add_argument(
        "--minutes-only",
        action="store_true",
        help="print only the whole number of minutes; print nothing when no baseline exists",
    )
    args = parser.parse_args()

    try:
        email, password = pocketcasts.get_credentials()
        token = pocketcasts.authenticate(email, password)
        account = hashlib.sha256(email.strip().casefold().encode()).hexdigest()
        # A stable, account-specific ID avoids impersonating an existing app device.
        device_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"podcast-listening:{account}"))
        total = fetch_total_seconds(token, device_id)
        now = datetime.now(timezone.utc)
        with closing(open_database(args.db)) as db:
            baseline = record_snapshot(db, account, now, total)
        if args.minutes_only:
            if baseline is not None:
                print(round((total - baseline[1]) / 60))
            else:
                print("No snapshot from about 7 days ago; baseline saved.", file=sys.stderr)
        elif baseline is None:
            print("First snapshot saved. Earlier listening cannot be calculated from the lifetime total.")
            print("Run this script again next week to measure listening since this snapshot.")
        else:
            start, previous_total = baseline
            minutes = (total - previous_total) / 60
            print(f"{minutes:.1f} minutes of podcasts during the snapshot interval")
            print(f"Snapshot interval: {start.isoformat()} to {now.isoformat()}")
            print("The interval may differ from 7 days; unsynced listening is not included.")
        return 0
    except (RuntimeError, requests.RequestException, sqlite3.Error, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
