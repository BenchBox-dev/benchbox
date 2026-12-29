from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from typing import Any

if __name__ == "incident_response":
    from scheduled_incident_report import OWNER
else:
    from scripts.scheduled_incident_report import OWNER

REPOSITORY = "BenchBox-dev/BenchBox"
GAP = "soundness-review-gap"
Record = dict[str, Any]


def _gh_output(command: list[str]) -> str:
    return subprocess.check_output(command, text=True, timeout=90)


def github(path: str, *, pages: bool = False, assign: str | None = None) -> Any:
    command = ["gh", "api", f"repos/{REPOSITORY}/{path}"]
    if pages:
        command.extend(["--paginate", "--slurp"])
    if assign:
        command.extend(["--method", "POST", "-f", f"assignees[]={assign}"])
    response = json.loads(_gh_output(command))
    if pages:
        if not isinstance(response, list) or not response or not all(isinstance(page, list) for page in response):
            raise ValueError("Incomplete GitHub pagination")
        return [entry for page in response for entry in page]
    if not isinstance(response, dict):
        raise ValueError("Invalid GitHub record")
    return response


def timeline(number: int) -> list[Record]:
    return github(f"issues/{number}/timeline?per_page=100", pages=True)


def last_opening(issue: Record, events: list[Record]) -> Record:
    return next((row for row in reversed(events) if row["event"] == "reopened"), issue)


def overdue(issue: Record, events: list[Record], now: datetime) -> bool:
    opening = last_opening(issue, events)
    if now - datetime.fromisoformat(opening["created_at"]) < timedelta(hours=24):
        return False
    owners = {user["login"] for user in issue["assignees"]}
    owners.add(OWNER)
    for row in reversed(events):
        if row is opening:
            break
        if row["event"] == "commented" and row["user"]["type"] == "User" and row["user"]["login"] in owners:
            return False
    return True


def report_gaps(now: datetime) -> None:
    for issue in github(f"issues?state=open&labels={GAP}&per_page=100", pages=True):
        if "pull_request" not in issue:
            number = int(issue["number"])
            try:
                late = overdue(issue, timeline(number), now)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                print(f"::warning::Open soundness gap #{number} — first response unknown")
            else:
                print(f"::warning::Open soundness gap #{number}" + (" — first response overdue" if late else ""))
