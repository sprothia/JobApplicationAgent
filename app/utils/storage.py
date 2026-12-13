"""Read and write the JSON files in data/ and profile/."""

import json
import os
from datetime import datetime, timezone

from config.constants import LAST_RUN_FILE, SKIPPED_FILE, SUBMITTED_FILE


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def record_jobs(jobs: dict[str, dict], status: str):
    """Save jobs as "submitted" (submitted.json) or "skipped" (skipped.json), so they never show up again.
    jobs maps each job id to its details (company, title, location, ...)."""
    path = SUBMITTED_FILE if status == "submitted" else SKIPPED_FILE
    saved = load_json(path, {})
    now = datetime.now(timezone.utc).isoformat()
    for job_id, details in jobs.items():
        saved[job_id] = {**details, f"{status}_at": now}
    save_json(path, saved)


def done_ids() -> set[str]:
    """Ids of jobs he has applied to or skipped."""
    return set(load_json(SUBMITTED_FILE, {})) | set(load_json(SKIPPED_FILE, {}))


def record_run(tool_name: str):
    """Save when a slow tool (refresh_yc_startups) last finished."""
    runs = load_json(LAST_RUN_FILE, {})
    runs[tool_name] = datetime.now(timezone.utc).isoformat()
    save_json(LAST_RUN_FILE, runs)
