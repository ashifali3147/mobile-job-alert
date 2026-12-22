#!/usr/bin/env python3
"""Push alerts for new Android / Flutter / mobile jobs posted on LinkedIn.

Polls LinkedIn's public job search for India (newest first), keeps only
mobile-development titles, and sends each posting not seen before to an
ntfy topic (https://ntfy.sh) for phone notifications.

Environment:
    NTFY_TOPIC   ntfy topic to publish to (required unless --dry-run)
    NTFY_SERVER  defaults to https://ntfy.sh
    STATE_FILE   seen-job store, defaults to state.json

Usage:
    python3 alert.py              # one polling pass
    python3 alert.py --dry-run    # print matches only
    python3 alert.py --window 120 --dry-run
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# One OR query keeps each run to a handful of requests; LinkedIn rate-limits
# shared cloud IPs quickly when a run sends many.
TERMS = ["android OR flutter OR kotlin OR mobile"]
LOCATIONS = ["India"]
MAX_PAGES = 6
MIN_WINDOW_MIN = 30     # scheduled runs can start late; overlap so nothing slips through
MAX_WINDOW_MIN = 180
MAX_DETAIL_CHECKS = 4
MAX_PUSHES = 10
SEEN_TTL_DAYS = 30
BLOCKED_WARN_HOURS = 3


def words(pattern: str) -> re.Pattern:
    """Whole-word match where "_" also separates words ("Flutter_Developer")."""
    return re.compile(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])", re.I)


WANT = words(r"android|flutter|kotlin|jetpack|dart|mobile|cross[- ]?platform")
AMBIGUOUS = words(r"apps?|sde|software (?:developer|engineer)|developer")
DESC_WANT = words(r"android|flutter|kotlin|jetpack compose")
REJECT = words(
    r"intern(?:ship)?|trainee|fresher|trainer|teacher|tutor|faculty|sales|marketing|"
    r"business development|recruit(?:er|ment)|hr|qa|tester|testing|test engineer|"
    r"automation test|sdet|support|game|unity|unreal|react native|ionic|xamarin|"
    r"designer|ui/ux|data|devops|salesforce|sap"
)
IOS = words(r"ios|swift")
OTHER_STACK = words(
    r"java|spring|\.net|dotnet|c#|c\+\+|python|php|node(?:\.?js)?|golang|go|ruby|"
    r"react|angular|vue|frontend|front[- ]end|backend|back[- ]end|full[- ]?stack|mern|mean|"
    r"web|webflow|drupal|wordpress|shopify|mulesoft|azure|aws|cloud|databricks|kafka|ai|ml"
)


class Blocked(Exception):
    pass


def fetch(url: str) -> str:
    delay = 5.0
    for attempt in range(4):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return ""
            if e.code in (429, 999) or e.code >= 500:
                if attempt == 3:
                    raise Blocked(f"HTTP {e.code} from LinkedIn")
                time.sleep(delay)
                delay *= 2
                continue
            raise
    return ""


def clean(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_cards(page: str) -> list[dict]:
    jobs = []
    for chunk in page.split('data-entity-urn="urn:li:jobPosting:')[1:]:
        m = re.match(r"(\d+)", chunk)
        if not m:
            continue
        jid = m.group(1)
        title = re.search(r'class="base-search-card__title"[^>]*>([\s\S]*?)</h3>', chunk)
        if not title:
            continue
        company = re.search(r'class="base-search-card__subtitle"[^>]*>([\s\S]*?)</h4>', chunk)
        loc = re.search(r'class="job-search-card__location"[^>]*>([\s\S]*?)</span>', chunk)
        link = re.search(r'class="base-card__full-link[^"]*"[^>]*href="([^"]+)"', chunk)
        jobs.append({
            "id": jid,
            "title": clean(title.group(1)),
            "company": clean(company.group(1)) if company else "",
            "location": clean(loc.group(1)) if loc else "",
            "url": (html.unescape(link.group(1)).split("?")[0] if link
                    else f"https://www.linkedin.com/jobs/view/{jid}"),
        })
    return jobs


def search(term: str, location: str, window_min: int) -> list[dict]:
    jobs: list[dict] = []
    for page in range(MAX_PAGES):
        q = urllib.parse.urlencode({
            "keywords": term, "location": location, "f_TPR": f"r{window_min * 60}",
            "sortBy": "DD", "start": page * 10,
        })
        cards = parse_cards(fetch(f"{SEARCH_URL}?{q}"))
        time.sleep(1.5)
        jobs.extend(cards)
        if len(cards) < 10:
            break
    return jobs


def classify(title: str) -> str:
    """Return 'yes', 'maybe' (needs description check) or 'no'."""
    if REJECT.search(title):
        return "no"
    if WANT.search(title):
        return "yes"
    if IOS.search(title):
        return "no"
    if AMBIGUOUS.search(title) and not OTHER_STACK.search(title):
        return "maybe"
    return "no"


def description_is_mobile(job_id: str) -> bool:
    page = fetch(f"{DETAIL_URL}/{job_id}")
    time.sleep(1.5)
    m = re.search(r'class="show-more-less-html__markup[^"]*"[^>]*>([\s\S]*?)</div>', page)
    return len(DESC_WANT.findall(clean(m.group(1)) if m else "")) >= 2


def push(topic: str, server: str, job: dict) -> None:
    payload = json.dumps({
        "topic": topic,
        "title": f"{job['company'] or 'New job'} · {job['location']}",
        "message": f"{job['title']}\n{job['url']}",
        "click": job["url"],
        "tags": ["iphone"],
        "priority": 4,
        "actions": [{"action": "view", "label": "Open job", "url": job["url"]}],
    }).encode()
    req = urllib.request.Request(server, data=payload, method="POST",
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()


def load_state(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"last_run": 0, "seen": {}}


def save_state(path: str, state: dict) -> None:
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    with open(path, "w") as f:
        json.dump(state, f)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--window", type=int, help="freshness window in minutes")
    a = ap.parse_args()

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
    state_path = os.environ.get("STATE_FILE", "state.json")
    if not topic and not a.dry_run:
        print("NTFY_TOPIC is not set", file=sys.stderr)
        return 2

    state = load_state(state_path)
    now = time.time()
    if a.window:
        window = a.window
    else:
        since_last = int((now - state.get("last_run", 0)) / 60) + 10
        window = max(MIN_WINDOW_MIN, min(since_last, MAX_WINDOW_MIN))

    found: dict[str, dict] = {}
    blocked = None
    try:
        for loc in LOCATIONS:
            for term in TERMS:
                for job in search(term, loc, window):
                    found.setdefault(job["id"], job)
    except Blocked as e:
        blocked = str(e)
        print(f"::warning::LinkedIn refused the request ({e}); "
              f"keeping {len(found)} postings fetched before that")

    seen = state["seen"]
    hits, budget = [], MAX_DETAIL_CHECKS
    for jid, job in found.items():
        if jid in seen:
            continue
        verdict = classify(job["title"])
        if verdict == "maybe":
            if budget <= 0:
                continue
            budget -= 1
            try:
                verdict = "yes" if description_is_mobile(jid) else "no"
            except Blocked:
                continue
        seen[jid] = now
        if verdict == "yes":
            hits.append(job)

    print(f"window={window}m fetched={len(found)} new_matches={len(hits)}")
    for job in hits:
        print(f"  {job['title']} | {job['company']} | {job['location']} | {job['url']}")
    if found == {}:
        print("warning: LinkedIn returned no postings at all", file=sys.stderr)

    if a.dry_run:
        return 0
    for job in hits[:MAX_PUSHES]:
        try:
            push(topic, server, job)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"push failed: {e}", file=sys.stderr)
    if blocked:
        # Leave last_run alone so the next run's window covers what was missed.
        last_ok = state.get("last_run", 0)
        if (last_ok and now - last_ok > BLOCKED_WARN_HOURS * 3600
                and state.get("warned_at", 0) < last_ok):
            try:
                push(topic, server, {
                    "company": "Job alert paused", "location": "LinkedIn is blocking",
                    "title": f"No successful check for {BLOCKED_WARN_HOURS}+ hours. "
                             "Check LinkedIn manually meanwhile.",
                    "url": "https://www.linkedin.com/jobs/search/?keywords=android%20OR%20flutter"
                           "&location=India&sortBy=DD&f_TPR=r3600",
                })
                state["warned_at"] = now
            except (urllib.error.URLError, TimeoutError):
                pass
    else:
        state["last_run"] = now
    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
