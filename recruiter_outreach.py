"""
Recruiter outreach pipeline
===========================
search posts -> filter (24h + USA) -> extract contacts -> send templated email -> log status

Design notes
- The post SOURCE is pluggable. Plug in whatever the company approves
  (official/partner API, a licensed data vendor, or a CSV/JSON export).
  This file deliberately does NOT log into LinkedIn or scrape it: that breaks
  LinkedIn's terms and risks a ban on the company's account.
- DRY_RUN is ON by default. Nothing is sent until you set DRY_RUN=false.
- Every email is de-duplicated, rate-limited, logged, and carries an opt-out line.

Usage
    python recruiter_outreach.py --source json --file posts_sample.json
    python recruiter_outreach.py --source api            # needs API_BASE_URL / API_KEY
    DRY_RUN=false python recruiter_outreach.py --source json --file posts.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import smtplib
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from string import Template
from typing import Iterable, Protocol

# ----------------------------------------------------------------- config
KEYWORDS = [
    "Java Developer C2C",
    "Java Developer Bench",
    "Java Developer Hotlist",
    "Java Developer W2",
    "Java Developer Full-Time",
]
DB_PATH = os.getenv("DB_PATH", "outreach.db")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
MAX_EMAILS_PER_RUN = int(os.getenv("MAX_EMAILS_PER_RUN", "30"))
DELAY_RANGE_SEC = (20, 45)  # polite gap between sends

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")  # use an app password, never hard-code
FROM_NAME = os.getenv("FROM_NAME", "Your Company Name")
OPT_OUT_LINE = "If you'd prefer not to hear from us, reply STOP and we will remove you."

# Replace with the company-approved template.
EMAIL_SUBJECT = Template("Regarding your $keyword requirement")
EMAIL_BODY = Template(
    """Hi $name,

I came across your recent post about "$keyword" and wanted to reach out.
We have experienced candidates available and would be glad to share profiles
that match your requirement.

Please let me know a good time to connect.

Regards,
$sender
$company

$opt_out
"""
)

# ------------------------------------------------------------------ model
@dataclass
class Post:
    author_name: str
    author_company: str
    profile_url: str
    text: str
    posted_at: datetime  # timezone-aware, UTC
    location: str
    keyword: str
    post_url: str = ""


class PostSource(Protocol):
    def search(self, keyword: str) -> Iterable[Post]: ...


# ---------------------------------------------------------------- sources
def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _post_from_dict(d: dict, keyword: str) -> Post:
    return Post(
        author_name=d.get("author_name", ""),
        author_company=d.get("author_company", ""),
        profile_url=d.get("profile_url", ""),
        text=d.get("text", ""),
        posted_at=_parse_dt(d["posted_at"]),
        location=d.get("location", ""),
        keyword=keyword,
        post_url=d.get("post_url", ""),
    )


class JsonFileSource:
    """Reads posts from a JSON export (list of dicts). Good for testing."""

    def __init__(self, path: str):
        with open(path, encoding="utf-8") as f:
            self.items = json.load(f)

    def search(self, keyword: str) -> Iterable[Post]:
        words = keyword.lower().split()
        for d in self.items:
            if all(w in d.get("text", "").lower() for w in words):
                yield _post_from_dict(d, keyword)


class ApprovedApiSource:
    """
    Placeholder for the company's approved API / data vendor.
    Adjust the URL, params and response mapping to match the provider's docs.
    """

    def __init__(self):
        import requests  # pip install requests

        self.requests = requests
        self.base = os.environ["API_BASE_URL"]
        self.key = os.environ["API_KEY"]

    def search(self, keyword: str) -> Iterable[Post]:
        r = self.requests.get(
            f"{self.base}/posts/search",
            params={"q": keyword, "since_hours": 24},
            headers={"Authorization": f"Bearer {self.key}"},
            timeout=30,
        )
        r.raise_for_status()
        for d in r.json().get("results", []):
            yield _post_from_dict(d, keyword)


# ---------------------------------------------------------------- filters
US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
US_RE = re.compile(
    r"\b(USA|U\.S\.A?\.?|United States|US[- ]based|Remote[- ]US)\b"
    r"|,\s*(" + "|".join(US_STATES) + r")\b",
    re.I,
)
NON_US_RE = re.compile(r"\b(India|Canada|UK|United Kingdom|Europe|Australia|Dubai|UAE)\b", re.I)


CLOCK_SKEW = timedelta(minutes=5)  # tolerate small clock differences only


def is_recent(post: Post, hours: int = 24) -> bool:
    age = datetime.now(timezone.utc) - post.posted_at
    if age < -CLOCK_SKEW:  # dated in the future -> bad data, reject
        return False
    return age <= timedelta(hours=hours)


def is_us_based(post: Post) -> bool:
    blob = f"{post.location} {post.text}"
    return bool(US_RE.search(blob)) and not NON_US_RE.search(post.location)


# ------------------------------------------------------------- extraction
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
FREE_PLACEHOLDERS = {"example.com", "email.com", "domain.com"}


def extract_email(post: Post) -> str | None:
    """Only uses emails the recruiter wrote publicly in the post."""
    for m in EMAIL_RE.findall(post.text):
        if m.split("@")[1].lower() not in FREE_PLACEHOLDERS:
            return m.lower()
    return None


# --------------------------------------------------------------- database
def init_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS contacts(
            email TEXT PRIMARY KEY, name TEXT, company TEXT, profile_url TEXT,
            keyword TEXT, posted_at TEXT, post_url TEXT, collected_at TEXT);
        CREATE TABLE IF NOT EXISTS email_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, subject TEXT,
            status TEXT, detail TEXT, sent_at TEXT);
        CREATE TABLE IF NOT EXISTS suppression(email TEXT PRIMARY KEY);
        """
    )
    return db


def already_emailed(db, email: str) -> bool:
    # dry_run and failed rows must NOT block a later real send
    cur = db.execute(
        "SELECT 1 FROM email_log WHERE email=? AND status='sent' "
        "UNION SELECT 1 FROM suppression WHERE email=?",
        (email, email),
    )
    return cur.fetchone() is not None


def log(db, email, subject, status, detail=""):
    db.execute(
        "INSERT INTO email_log(email,subject,status,detail,sent_at) VALUES(?,?,?,?,?)",
        (email, subject, status, detail, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()


# ----------------------------------------------------------------- emails
def build_message(post: Post, to_email: str) -> EmailMessage:
    first = (post.author_name or "there").split()[0]
    subject = EMAIL_SUBJECT.substitute(keyword=post.keyword)
    body = EMAIL_BODY.substitute(
        name=first, keyword=post.keyword, sender=FROM_NAME,
        company=FROM_NAME, opt_out=OPT_OUT_LINE,
    )
    msg = EmailMessage()
    msg["From"] = f"{FROM_NAME} <{SMTP_USER or 'sender@example.com'}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def send(msg: EmailMessage) -> None:
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


# --------------------------------------------------------------- pipeline
def run(source: PostSource) -> None:
    db = init_db()
    seen_posts: set[str] = set()
    handled_this_run: set[str] = set()
    sent_count = 0

    for kw in KEYWORDS:
        for post in source.search(kw):
            key = post.post_url or f"{post.profile_url}|{post.posted_at}"
            if key in seen_posts:
                continue
            seen_posts.add(key)

            if not is_recent(post) or not is_us_based(post):
                continue
            email = extract_email(post)
            if not email:
                continue  # no public email -> skip, don't guess addresses

            db.execute(
                "INSERT OR IGNORE INTO contacts VALUES(?,?,?,?,?,?,?,?)",
                (email, post.author_name, post.author_company, post.profile_url,
                 post.keyword, post.posted_at.isoformat(), post.post_url,
                 datetime.now(timezone.utc).isoformat()),
            )
            db.commit()

            if email in handled_this_run or already_emailed(db, email):
                continue
            handled_this_run.add(email)
            if sent_count >= MAX_EMAILS_PER_RUN:
                print("Daily cap reached; stopping.")
                return

            msg = build_message(post, email)
            try:
                if DRY_RUN:
                    log(db, email, msg["Subject"], "dry_run")
                    print(f"[DRY RUN] would email {email} ({post.author_name}, {post.keyword})")
                else:
                    send(msg)
                    log(db, email, msg["Subject"], "sent")
                    print(f"Sent to {email}")
                    time.sleep(random.uniform(*DELAY_RANGE_SEC))
                sent_count += 1
            except Exception as exc:  # keep going, record the failure
                log(db, email, msg["Subject"], "failed", str(exc))
                print(f"FAILED {email}: {exc}")

    print(f"Done. Processed {sent_count} emails (DRY_RUN={DRY_RUN}).")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["json", "api"], required=True)
    ap.add_argument("--file", help="JSON file when --source json")
    args = ap.parse_args()
    src = JsonFileSource(args.file) if args.source == "json" else ApprovedApiSource()
    run(src)
