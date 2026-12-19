#!/usr/bin/env python3
"""Export the last seven days of completed TV & Films tasks as Markdown.

Task names are sent to IMDb's suggestion service, and the first title match is
selected automatically. Markdown is written to standard output. The Todoist
token is read from op://Personal/Todoist/token. Multiple seasons of the same
show are combined in ascending order.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


TODOIST_API = "https://api.todoist.com/api/v1"
OP_REFERENCE = "op://Personal/Todoist/token"
PROJECT_NAME = "TV & Films"
IMDB_TITLE_ID = re.compile(r"tt\d+")
SEASON_SUFFIX = re.compile(r"\s*[-–—]\s*S\d+(?:\s*(?:\+|&|,)\s*S\d+)*\s*$", re.IGNORECASE)


def get_token() -> str:
    try:
        token = subprocess.check_output(["op", "read", OP_REFERENCE], text=True).strip()
    except FileNotFoundError as error:
        raise RuntimeError("1Password CLI (op) not found.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Could not read the Todoist token from {OP_REFERENCE}.") from error
    if not token:
        raise RuntimeError(f"Empty Todoist token in {OP_REFERENCE}.")
    return token


def get_json(url: str, *, params: dict | None = None, headers: dict | None = None) -> dict:
    request_url = f"{url}?{urlencode(params)}" if params else url
    request = Request(request_url, headers=headers or {})
    try:
        with urlopen(request, timeout=30) as response:
            data = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"HTTP {error.code} returned by {url}.") from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Could not connect to {url}: {error}") from error
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise RuntimeError(f"Invalid JSON returned by {url}.") from error
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected response from {url}.")
    return data


def todoist_pages(token: str, path: str, params: dict, result_key: str) -> list[dict]:
    items = []
    seen_cursors = set()
    params = {**params, "limit": 100}
    while True:
        data = get_json(
            f"{TODOIST_API}/{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
        page = data.get(result_key)
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise RuntimeError(f"Unexpected Todoist {path} response: missing {result_key}.")
        items.extend(page)
        cursor = data.get("next_cursor")
        if cursor is None:
            return items
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise RuntimeError(f"Invalid pagination cursor from Todoist {path}.")
        seen_cursors.add(cursor)
        params = {**params, "cursor": cursor}


def get_project_id(token: str) -> str:
    projects = todoist_pages(token, "projects/search", {"query": PROJECT_NAME}, "results")
    matches = [project for project in projects if project.get("name") == PROJECT_NAME]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), str) or not matches[0]["id"]:
        raise RuntimeError(f"Expected one Todoist project named {PROJECT_NAME!r}; found {len(matches)}.")
    return matches[0]["id"]


def get_completed_tasks(token: str, project_id: str, now: datetime) -> list[str]:
    params = {
        "project_id": project_id,
        "since": (now - timedelta(days=7)).isoformat(),
        "until": now.isoformat(),
    }
    items = todoist_pages(token, "tasks/completed/by_completion_date", params, "items")
    names = []
    for item in items:
        name = item.get("content")
        if not isinstance(name, str) or not name.strip():
            raise RuntimeError("Todoist returned a completed task without a name.")
        names.append(" ".join(name.splitlines()).strip())
    return names


def search_imdb(query: str) -> list[dict]:
    query = query.strip().lower()
    if not query:
        raise RuntimeError("IMDb search cannot be empty.")
    encoded = quote(query, safe="")
    data = get_json(f"https://v2.sg.media-imdb.com/suggestion/{quote(query[0], safe='')}/{encoded}.json")
    results = data.get("d")
    if results is None and data.get("q") == query:
        return []
    if not isinstance(results, list):
        raise RuntimeError("Unexpected IMDb suggestions response.")
    return [
        item for item in results
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and IMDB_TITLE_ID.fullmatch(item["id"])
        and isinstance(item.get("l"), str)
    ]


def choose_imdb_url(task_name: str) -> str:
    query = SEASON_SUFFIX.sub("", task_name).strip()
    results = search_imdb(query)
    if not results:
        raise RuntimeError(f"No IMDb title found for {task_name!r}.")
    return f"https://www.imdb.com/title/{results[0]['id']}/"


def format_item(name: str, url: str) -> str:
    escaped_name = re.sub(r"([\\`*_{}\[\]<>])", r"\\\1", name)
    return f"* [{escaped_name}]({url})"


def group_seasons(tasks: list[str]) -> list[str]:
    grouped = []
    show_indexes = {}
    seasons_by_show = {}
    for task in tasks:
        suffix = SEASON_SUFFIX.search(task)
        if not suffix:
            grouped.append(task)
            continue
        title = task[:suffix.start()].strip()
        seasons = {int(number) for number in re.findall(r"S(\d+)", suffix.group(), re.IGNORECASE)}
        if title not in show_indexes:
            show_indexes[title] = len(grouped)
            seasons_by_show[title] = seasons
            grouped.append(task)
        else:
            seasons_by_show[title].update(seasons)
            season_labels = (f"S{season:02d}" for season in sorted(seasons_by_show[title]))
            grouped[show_indexes[title]] = f"{title} - {'+'.join(season_labels)}"
    return grouped


def main() -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    try:
        token = get_token()
        project_id = get_project_id(token)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        tasks = get_completed_tasks(token, project_id, now)
        if not tasks:
            print("No completed TV & Films tasks in the last 7 days.", file=sys.stderr)
            return 0
        lines = [format_item(name, choose_imdb_url(name)) for name in group_seasons(tasks)]
        print("\n".join(lines))
        return 0
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
