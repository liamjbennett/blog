#!/usr/bin/env python3
"""Print the latest weekly average step count from the "Step Tracking" Google Sheet.

The sheet's "Steps" tab must have "WeekStart" and "AvgSteps" header columns.
The row with the latest WeekStart is used, and its AvgSteps is printed with
thousands separators, e.g. 5,818.

Authentication uses a Google service account whose JSON key is attached to the
"Google" item in 1Password's Private vault (or set GOOGLE_SERVICE_ACCOUNT_JSON).
The spreadsheet ID is read from that item's steps_sheet_id field unless
--sheet-id is given.
The sheet must be shared with the service account's email address, and the
Google Sheets API must be enabled in its Cloud project.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


OP_REFERENCE = "op://Private/Google/sheets_service_account.json"
SHEET_ID_REFERENCE = "op://Private/Google/steps_sheet_id"
TAB_NAME = "Steps"
DATE_COLUMN = "WeekStart"
STEPS_COLUMN = "AvgSteps"
SCOPES = "https://www.googleapis.com/auth/spreadsheets.readonly"
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d %B %Y")
SHEETS_EPOCH = date(1899, 12, 30)
STALE_AFTER = timedelta(days=14)


def op_read(reference: str, description: str) -> str:
    try:
        value = subprocess.check_output(["op", "read", reference], text=True).strip()
    except FileNotFoundError as error:
        raise RuntimeError("1Password CLI (op) not found.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Could not read the {description} from {reference}.") from error
    if not value:
        raise RuntimeError(f"Empty {description} in {reference}.")
    return value


def get_service_account() -> dict:
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON") or op_read(OP_REFERENCE, "service account key")
    try:
        account = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("The service account key is not valid JSON.") from error
    if not isinstance(account, dict) or not all(account.get(key) for key in ("client_email", "private_key")):
        raise RuntimeError("The service account key is missing client_email or private_key.")
    return account


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_rs256(message: bytes, private_key: str) -> bytes:
    """Sign with openssl so no Python crypto dependency is needed.

    The key is passed on stdin so it is never written to disk.
    """
    with tempfile.NamedTemporaryFile() as data:
        data.write(message)
        data.flush()
        try:
            result = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", "/dev/stdin", data.name],
                input=private_key.encode(),
                capture_output=True,
                check=True,
            )
        except FileNotFoundError as error:
            raise RuntimeError("openssl not found.") from error
        except subprocess.CalledProcessError as error:
            raise RuntimeError("openssl could not sign with the service account key.") from error
    return result.stdout


def build_assertion(account: dict, now: int) -> str:
    header = {"alg": "RS256", "typ": "JWT"}
    if account.get("private_key_id"):
        header["kid"] = account["private_key_id"]
    claims = {
        "iss": account["client_email"],
        "scope": SCOPES,
        "aud": account.get("token_uri") or "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)
    )
    return f"{signing_input}.{b64url(sign_rs256(signing_input.encode(), account['private_key']))}"


def request_json(url: str, *, data: bytes | None = None, headers: dict | None = None) -> dict:
    request = Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    try:
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
    except HTTPError as error:
        try:
            detail = json.load(error).get("error")
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            detail = None
        message = detail.get("message") if isinstance(detail, dict) else detail
        raise RuntimeError(f"HTTP {error.code} from {url.split('?')[0]}" + (f": {message}" if message else ".")) from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Could not connect to {url.split('?')[0]}: {error}") from error
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise RuntimeError(f"Invalid JSON from {url.split('?')[0]}.") from error
    if not isinstance(result, dict):
        raise RuntimeError(f"Unexpected response from {url.split('?')[0]}.")
    return result


def get_access_token(account: dict) -> str:
    body = urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": build_assertion(account, int(time.time())),
    }).encode()
    token_uri = account.get("token_uri") or "https://oauth2.googleapis.com/token"
    token = request_json(token_uri, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    if not isinstance(token.get("access_token"), str):
        raise RuntimeError("Google did not return an access token.")
    return token["access_token"]


def get_rows(access_token: str, sheet_id: str, tab: str) -> list[list]:
    params = urlencode({"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"})
    data = request_json(
        f"https://sheets.googleapis.com/v4/spreadsheets/{quote(sheet_id, safe='')}/values/{quote(tab, safe='')}?{params}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    rows = data.get("values", [])
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected Google Sheets response.")
    return rows


def parse_week_start(value) -> date:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return SHEETS_EPOCH + timedelta(days=int(value))
    if isinstance(value, str):
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(value.strip(), fmt).date()
            except ValueError:
                pass
    raise RuntimeError(f"Could not read {DATE_COLUMN} value {value!r}.")


def parse_steps(value) -> int:
    if isinstance(value, str):
        value = value.replace(",", "").strip()
    try:
        return round(float(value))
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"Could not read {STEPS_COLUMN} value {value!r}.") from error


def latest_steps(rows: list[list]) -> tuple[date, int]:
    if not rows:
        raise RuntimeError("The step tracking sheet is empty.")
    header = [str(cell).strip() for cell in rows[0]]
    try:
        date_index, steps_index = header.index(DATE_COLUMN), header.index(STEPS_COLUMN)
    except ValueError as error:
        raise RuntimeError(f"Expected {DATE_COLUMN} and {STEPS_COLUMN} columns; found {header}.") from error

    entries = []
    for row in rows[1:]:
        week = row[date_index] if len(row) > date_index else ""
        steps = row[steps_index] if len(row) > steps_index else ""
        if week in ("", None) or steps in ("", None):
            continue
        entries.append((parse_week_start(week), parse_steps(steps)))
    if not entries:
        raise RuntimeError("The step tracking sheet has no completed rows.")
    return max(entries, key=lambda entry: entry[0])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sheet-id", help=f"Spreadsheet ID (default: read from {SHEET_ID_REFERENCE}).")
    parser.add_argument("--tab", default=TAB_NAME, help=f"Sheet tab name (default: {TAB_NAME}).")
    args = parser.parse_args()
    try:
        access_token = get_access_token(get_service_account())
        sheet_id = args.sheet_id or op_read(SHEET_ID_REFERENCE, "spreadsheet ID")
        week_start, steps = latest_steps(get_rows(access_token, sheet_id, args.tab))
        if date.today() - week_start > STALE_AFTER:
            print(f"Warning: latest {DATE_COLUMN} is {week_start.isoformat()}.", file=sys.stderr)
        print(f"{steps:,}")
        return 0
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
