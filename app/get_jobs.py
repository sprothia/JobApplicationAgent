"""Find matching jobs from three sources: Greenhouse, Ashby, and YC startups in SF."""

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlparse

import requests
from utils import http_client
from utils.progress import progress
from utils.storage import load_json, save_json
from config.constants import (
    ASHBY_URL,
    GREENHOUSE_URL,
    LEVEL_KEYWORDS,
    NON_US_LOCATION_KEYWORDS,
    ROLE_KEYWORDS,
    EXCLUDE_KEYWORDS,
    SETTINGS_FILE,
    YC_BOARDS_FILE,
    YC_LOCATION,
    YC_MAX_TEAM_SIZE,
    YC_URL,
)


@dataclass
class Job:
    id: str
    company: str
    title: str
    location: str
    url: str
    posted_date: str
    source: str  # "greenhouse" or "ashby"
    board_token: str  # the company's Greenhouse/Ashby board name


def load_settings() -> dict:
    """The companies to track (read every run, since the agent can change them)."""
    return load_json(SETTINGS_FILE, None)


def save_settings(settings: dict):
    save_json(SETTINGS_FILE, settings)


PLATFORM_URLS = {"ashby": ASHBY_URL, "greenhouse": GREENHOUSE_URL}


# Sources 1 and 2: a company's Greenhouse or Ashby job board.
def fetch_board(platform: str, company: str, token: str) -> list[Job]:
    """Every job on a company's board. Raises requests.RequestException if the board doesn't load."""
    response = http_client.get(PLATFORM_URLS[platform].format(token=token))

    if platform == "greenhouse":
        return [
            Job(str(job["id"]), company, job["title"], job["location"]["name"], job["absolute_url"],
                job.get("first_published", ""), platform, token)
            for job in response.json()["jobs"]
        ]
    return [
        Job(job["id"], company, job["title"], job.get("location", ""), job["jobUrl"],
            job.get("publishedAt", ""), platform, token)
        for job in response.json()["jobs"]
    ]


# Source 3: YC startups in SF. Their boards are on Greenhouse or Ashby too, but we don't know
# their board names, so discover_yc_boards() finds them once and saves them to YC_BOARDS_FILE.
def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def candidate_tokens(company: dict) -> list[str]:
    """Board names to try: the YC slug, the slug without dashes, and the website's domain name."""
    tokens = [company["slug"], company["slug"].replace("-", "")]
    domain = urlparse(company.get("website") or "").netloc.removeprefix("www.")
    if domain:
        tokens.append(domain.split(".")[0])
    return list(dict.fromkeys(t for t in tokens if t))


def board_jobs(platform: str, token: str) -> list[dict]:
    try:
        data = http_client.get(PLATFORM_URLS[platform].format(token=token)).json()
    except (requests.RequestException, ValueError):
        return []
    return data.get("jobs", [])


def belongs_to(company: dict, jobs: list[dict]) -> bool:
    """Guard against a board with the same name that belongs to a different company."""
    name = normalize(company["name"])
    text = " ".join(
        str(job.get("company_name", "")) + str(job.get("descriptionPlain", "")) for job in jobs[:5]
    )
    # Greenhouse's list endpoint has no descriptions, only company_name.
    return name in normalize(text)


def find_board(company: dict) -> dict | None:
    for token in candidate_tokens(company):
        for platform in PLATFORM_URLS:
            jobs = board_jobs(platform, token)
            if jobs and belongs_to(company, jobs):
                return {"company": company["name"], "platform": platform, "token": token}
    return None


def discover_yc_boards() -> dict:
    """Find the job boards of hiring YC startups in SF and save them to YC_BOARDS_FILE. Takes a few minutes."""
    settings = load_settings()
    already_tracked = {*settings["greenhouse"].values(), *settings["ashby"].values()}
    progress("Loading the YC directory…")
    companies = [
        c
        for c in http_client.get(YC_URL, timeout=60).json()
        if YC_LOCATION in (c.get("all_locations") or "")
        and (c.get("team_size") or 0) <= YC_MAX_TEAM_SIZE
        and not already_tracked.intersection(candidate_tokens(c))
    ]

    # Kept low so Ashby doesn't rate-limit us.
    with ThreadPoolExecutor(max_workers=6) as pool:
        found = []
        for i, board in enumerate(pool.map(find_board, companies), 1):
            progress(f"Looking for YC startups' job boards… {i}/{len(companies)}", counter=True)
            if board:
                found.append(board)
    # Two YC companies can share a name (e.g. "Conduit") and match the same board; keep it once.
    boards = list({(b["platform"], b["token"]): b for b in found}.values())

    old = {b["company"] for b in load_json(YC_BOARDS_FILE, [])}
    save_json(YC_BOARDS_FILE, boards)
    names = {b["company"] for b in boards}
    return {
        "checked": len(companies),
        "startups_with_boards": len(boards),
        "added": sorted(names - old),
        "dropped": sorted(old - names),
    }


# Filters
def mentions_any(text: str, words: list[str]) -> bool:
    """Whole words, case-insensitive, so "UK" or "SF" doesn't match inside another word."""
    return any(re.search(rf"\b{re.escape(word)}\b", text, re.IGNORECASE) for word in words)


def is_outside_us(job: Job) -> bool:
    return mentions_any(job.location, NON_US_LOCATION_KEYWORDS)


def has_role(job: Job) -> bool:
    return any(k in job.title.lower() for k in ROLE_KEYWORDS)


def is_relevant(job: Job) -> bool:
    return any(k in job.title.lower() for k in LEVEL_KEYWORDS) and has_role(job)


def is_excluded(job: Job) -> bool:
    # "Member of Technical Staff" is a regular role, not a staff-level one.
    title = job.title.lower().replace("member of technical staff", "")
    return any(k in title for k in EXCLUDE_KEYWORDS)


def is_startup_relevant(job: Job) -> bool:
    """Startups rarely put a level in the title, so keep any matching role that isn't senior or an internship."""
    return is_relevant(job) or (has_role(job) and not is_excluded(job))


def get_jobs() -> tuple[list[Job], list[str]]:
    """Every matching job on every tracked board right now, plus the boards that failed to load."""
    settings = load_settings()
    # (platform, company, board token, filter): hand-picked companies, then YC startups (source 3).
    boards = [(p, company, token, is_relevant) for p in ("greenhouse", "ashby") for company, token in settings[p].items()]
    yc_boards = load_json(YC_BOARDS_FILE, None)
    if yc_boards is None:
        progress("No YC startups saved yet; ask to look for new YC startups.")
    boards += [(b["platform"], b["company"], b["token"], is_startup_relevant) for b in yc_boards or []]

    def fetch(board) -> tuple[list[Job], str | None]:
        """One board's matching jobs, or why it didn't load."""
        platform, company, token, keep = board
        try:
            return [job for job in fetch_board(platform, company, token) if keep(job)], None
        except (requests.RequestException, ValueError) as e:
            reason = getattr(getattr(e, "response", None), "status_code", None) or type(e).__name__
            return [], f"{company}'s job board ({reason})"

    jobs, failed = [], []
    # Several boards at once, so a check takes seconds. Kept low so Ashby doesn't rate-limit us.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i, (found, error) in enumerate(pool.map(fetch, boards), 1):
            progress(f"Checking job boards… {i}/{len(boards)}", counter=True)
            if error:
                progress(f"Couldn't load {error}")
                failed.append(error)
            jobs.extend(found)

    ignored = {name.lower() for name in settings["ignored_companies"]}
    jobs = [job for job in jobs if not is_outside_us(job) and job.company.lower() not in ignored]
    return jobs, failed
