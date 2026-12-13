"""The agent's tools. Each takes options and returns data for the agent to read."""

import re
import time
from datetime import datetime, timedelta, timezone

import requests

from answers import prepare
from browser import fill_jobs
from config.constants import PROFILE_FILE, SUBMITTED_FILE, YC_BOARDS_FILE
from forms import fetch_ashby_questions, fetch_questions
from get_jobs import (
    PLATFORM_URLS,
    Job,
    board_jobs,
    discover_yc_boards,
    get_jobs,
    load_settings,
    mentions_any,
    normalize,
    save_settings,
)
from utils.storage import done_ids, load_json, record_jobs, record_run


# How apply_to_jobs talks to him while a form is open, since that happens inside the tool.
def ask_in_chat(question: str) -> str:
    print("\nAgent: " + question.strip())
    return input("You: ")


def tell_in_chat(message: str):
    print("\nAgent: " + message.strip())


# Every job find_jobs has seen this chat, by id, so apply_to_jobs, skip_jobs and mark_submitted can
# use the ids it returned. Nothing is saved between chats: every find starts from the live job boards.
found_jobs: dict[str, Job] = {}
last_fetch = {"time": 0.0, "failed": [], "ids": set()}
REUSE_MINUTES = 10  # a follow-up search this soon after a fetch reuses it instead of waiting again


def details(job: Job) -> dict:
    """What gets saved about a job he applied to or skipped."""
    return {
        "company": job.company,
        "title": job.title.strip(),
        "location": job.location,
        "url": job.url,
        "posted_date": job.posted_date,
    }


def posted_since(posted_date: str, days: int) -> bool:
    if not posted_date:
        return False
    posted = datetime.fromisoformat(posted_date.replace("Z", "+00:00"))
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return posted >= datetime.now(timezone.utc) - timedelta(days=days)


def find_jobs(
    role: str | None = None,
    company: str | None = None,
    locations: list[str] | None = None,
    exclude_locations: list[str] | None = None,
    posted_within_days: int | None = None,
    limit: int = 10,
) -> dict:
    """Find open jobs at every tracked company, live from their job boards right now. Takes about
    10 seconds; another search within 10 minutes reuses those results instantly. Leaves out jobs he
    has applied to or skipped. Newest first.

    Only entry-level jobs are included: at hand-picked companies the title must say new grad, early career,
    university or entry level; at YC startups any SWE/FDE/AI role that isn't senior, staff, lead, manager or
    intern. So a company with open roles can still return none (e.g. "Software Engineer, Backend" at a
    hand-picked company is left out). If that happens, say the company has no new grad roles right now.

    role: text the title must contain, e.g. "forward deployed" (case-insensitive).
    company: company name, e.g. "OpenAI" (case-insensitive).
    locations: keep jobs whose location mentions any of these. Locations are written many ways, so pass
        every spelling, e.g. ["San Francisco", "SF"] or ["New York", "NYC", "NY"], or ["Remote"].
    exclude_locations: drop jobs whose location mentions any of these (same spelling advice).
    posted_within_days: only jobs posted in the last this many days, e.g. 7 for this week.

    Returns the jobs (with ids for apply_to_jobs), how many matched in total, and boards that failed to load.
    """
    if time.time() - last_fetch["time"] > REUSE_MINUTES * 60:
        jobs, failed = get_jobs()
        found_jobs.update({job.id: job for job in jobs})
        last_fetch.update(time=time.time(), failed=failed, ids={job.id for job in jobs})

    done = done_ids()
    matches = []
    for job in (found_jobs[i] for i in last_fetch["ids"]):
        if job.id in done:
            continue
        if role and role.lower() not in job.title.lower():
            continue
        if company and company.lower() != job.company.lower():
            continue
        if locations and not mentions_any(job.location, locations):
            continue
        if exclude_locations and mentions_any(job.location, exclude_locations):
            continue
        if posted_within_days and not posted_since(job.posted_date, posted_within_days):
            continue
        matches.append({"id": job.id, **details(job), "posted_date": job.posted_date[:10]})

    matches.sort(key=lambda job: job["posted_date"], reverse=True)  # ISO dates sort as text; undated last
    return {"jobs": matches[:limit], "total_matching": len(matches), "boards_failed": last_fetch["failed"]}


def apply_to_jobs(job_ids: list[str]) -> list[dict]:
    """Apply to jobs by id (ids come from find_jobs). For each job this downloads its application form,
    opens it in a browser, fills in everything from his profile, asks him any question the profile can't
    answer, and waits while he reviews and clicks Submit himself. Asking happens inside this tool, so
    don't ask him the questions beforehand.

    Returns each job's result: "submitted", "skipped", "not done" (he stopped before it), or why it couldn't open.
    """
    profile = load_json(PROFILE_FILE, None)
    done = done_ids()
    prepared, problems = {}, []
    for job_id in job_ids:
        job = found_jobs.get(job_id)
        if not job:
            problems.append({"id": job_id, "result": "unknown id; run find_jobs first"})
            continue
        if job_id in done:
            problems.append({"id": job_id, "result": "already applied to or skipped"})
            continue
        try:
            questions = fetch_ashby_questions(job) if job.source == "ashby" else fetch_questions(job)
        except requests.RequestException as e:
            problems.append({"id": job_id, "result": f"couldn't download the application form ({type(e).__name__})"})
            continue
        if not questions:
            problems.append({"id": job_id, "result": "the posting was taken down"})
            continue
        prepared[job_id] = prepare(job, profile, questions)
    return (fill_jobs(profile, prepared, ask_in_chat, tell_in_chat) if prepared else []) + problems


def mark_jobs(job_ids: list[str], status: str, message: str) -> str:
    known = {job_id: details(found_jobs[job_id]) for job_id in job_ids if job_id in found_jobs}
    record_jobs(known, status)
    unknown = sorted(set(job_ids) - set(known))
    return message.format(len(known)) + (f" Unknown ids (run find_jobs first): {unknown}" if unknown else "")


def skip_jobs(job_ids: list[str]) -> str:
    """Skip jobs by id (ids come from find_jobs). Skips are permanent: they never show up again."""
    return mark_jobs(job_ids, "skipped", "Skipped {} job(s).")


def mark_submitted(job_ids: list[str]) -> str:
    """Record jobs as applied to, for jobs he applied to some other way (e.g. on the company's site), so
    they stop showing up. Ids come from find_jobs."""
    return mark_jobs(job_ids, "submitted", "Marked {} job(s) as submitted.")


def refresh_yc_startups() -> dict:
    """Look through the YC directory for SF startups that are hiring and find their Greenhouse/Ashby job
    boards, so their jobs get checked from now on. Takes several minutes; worth doing about once a week.
    Their jobs show up in the next find_jobs.
    """
    result = discover_yc_boards()
    record_run("refresh_yc_startups")
    return result


def list_submitted(company: str | None = None, days: int | None = None, limit: int = 20) -> list[dict]:
    """Jobs he has applied to (in submitted.json), most recent first.

    company: only this company (case-insensitive).
    days: only applications from the last this many days, e.g. 7 for this week.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    matches = []
    for app in load_json(SUBMITTED_FILE, {}).values():
        if company and company.lower() != app["company"].lower():
            continue
        if since and datetime.fromisoformat(app["submitted_at"]) < since:
            continue
        matches.append(
            {
                "company": app["company"],
                "title": app["title"].strip(),
                "location": app["location"],
                "submitted_at": app["submitted_at"],
            }
        )
    matches.sort(key=lambda app: app["submitted_at"], reverse=True)
    return matches[:limit]


def list_companies() -> dict:
    """The companies being tracked: hand-picked ones by platform, how many YC startups, and ignored ones."""
    settings = load_settings()
    return {
        "greenhouse": sorted(settings["greenhouse"]),
        "ashby": sorted(settings["ashby"]),
        "yc_startups": len(load_json(YC_BOARDS_FILE, [])),
        "ignored": settings["ignored_companies"],
    }


def add_company(name: str, board_token: str | None = None) -> str:
    """Start tracking a company. Finds its Greenhouse or Ashby job board by trying board names made from
    the company name, or uses board_token if given (the name in its board URL, e.g. "openai" in
    jobs.ashbyhq.com/openai). Only Greenhouse and Ashby are supported. Its jobs show up in the next
    find_jobs.
    """
    settings = load_settings()
    dashed = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    tokens = [board_token] if board_token else list(dict.fromkeys([normalize(name), dashed]))
    for token in tokens:
        for platform in PLATFORM_URLS:
            jobs = board_jobs(platform, token)
            if jobs:
                settings[platform][name] = token
                settings["ignored_companies"] = [c for c in settings["ignored_companies"] if c.lower() != name.lower()]
                save_settings(settings)
                return f"Added {name}: {platform} board '{token}' with {len(jobs)} open jobs (all roles, before filters)."
    return f"No Greenhouse or Ashby board with open jobs found for {name} (tried {', '.join(tokens)}). It may use another platform, or ask him for the board URL."


def remove_company(name: str) -> str:
    """Stop tracking a company, hand-picked or YC startup, so its jobs stop showing up in find_jobs.
    add_company undoes this."""
    settings = load_settings()
    removed = [
        platform for platform in PLATFORM_URLS
        if settings[platform].pop(next((c for c in settings[platform] if c.lower() == name.lower()), None), None)
    ]
    if name.lower() not in (c.lower() for c in settings["ignored_companies"]):
        settings["ignored_companies"].append(name)
    save_settings(settings)
    return f"Stopped tracking {name}" + (f" (removed from {', '.join(removed)})." if removed else " (it will be ignored if it shows up, e.g. as a YC startup).")


# Every tool the agent can use (agent.py hands these to Claude).
TOOLS = [
    find_jobs,
    apply_to_jobs,
    skip_jobs,
    mark_submitted,
    list_submitted,
    list_companies,
    add_company,
    remove_company,
    refresh_yc_startups,
]
