# Bronze -> Silver (HTML cleanup, dedup, senior & non-tech role filter)
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import dateparser
from bs4 import BeautifulSoup
from pydantic import BaseModel
from rapidfuzz import fuzz, process

from config.settings import get_settings
from models.schemas import RawJob
from utils.logger import get_logger

logger = get_logger(__name__)

SENIOR_TITLE_PATTERN = re.compile(
    r"\b(senior|staff|principal|lead|manager|director|vp|head of|architect|distinguished|iii|iv|v)\b|\bsr\.?(?=\s|$)",
    re.IGNORECASE,
)

EXPIRED_DESC_PATTERN = re.compile(
    r"\b(no longer accepting applications|position has been filled|job has expired|applications are closed|this job is no longer available)\b",
    re.IGNORECASE,
)

# Tracking params to strip while preserving real job IDs (e.g., Indeed's ?jk=...)
TRACKING_QUERY_PARAMS = {
    "trk",
    "refid",
    "trackingid",
    "src",
    "sid",
    "from",
    "vjs",
    "xpse",
    "position",
    "pagenum",
    "ebp",
    "recommendedflavor",
}

# Seed list of canonical company names for Entity Resolution
CANONICAL_COMPANIES = [
    "Stripe",
    "Anthropic",
    "Scale AI",
    "Databricks",
    "Meesho",
    "Palantir",
    "OpenAI",
    "Google",
    "Microsoft",
    "Razorpay",
]

# Keywords to pre-filter relevant tech roles before calling any LLM
TARGET_TITLE_KEYWORDS = (
    "ai ",
    " ai",
    "ml ",
    " ml",
    "machine learning",
    "data analyst",
    "data scientist",
    "data engineer",
    "python",
    "software",
    "engineer",
    "developer",
    "backend",
    "qa",
    "test",
    "intern",
)

# Drop obvious non-tech and senior leadership roles immediately
EXCLUDE_TITLE_KEYWORDS = (
    "accounting",
    "finance",
    "financial",
    "sales",
    "legal",
    "recruiter",
    "marketing",
    "hr ",
    "human resources",
    "staff ",
    "principal",
    "director",
    "vp ",
    "vice president",
    "head of",
    "manager",
)


class CleanJob(BaseModel):
    """Cleaned, fresh, deduplicated job ready for LLM evaluation."""

    url: str
    source: str
    title: str
    company_canonical: str
    company_raw: str
    location: Optional[str] = None
    is_remote: bool = False
    description_clean: str
    posted_at: datetime
    collected_at: datetime


def normalize_url(url: str) -> str:
    """Strips tracking query params, fragments, and trailing slashes without breaking job IDs."""
    parts = urlsplit(url.strip())
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    return urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path.rstrip("/"),
        urlencode(sorted(clean_query)),
        "",
    ))


def make_fingerprint(company: str, title: str) -> Tuple[str, str]:
    """Creates a normalized (company, title) key to catch cross-board & multi-city reposts."""
    norm_company = re.sub(r"[^a-z0-9]+", " ", company.lower()).strip()
    norm_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return (norm_company, norm_title)


def strip_html(raw_html: str) -> str:
    """Removes HTML tags and extra whitespace to save LLM tokens."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    return " ".join(soup.get_text(separator=" ").split())


def parse_posted_date(raw_date: Optional[str]) -> Optional[datetime]:
    """Converts ISO strings or relative dates ('2 hours ago') into UTC datetime."""
    if not raw_date:
        return None
    parsed = dateparser.parse(
        raw_date,
        settings={
            "RETURN_AS_TIMEZONE_AWARE": True,
            "TIMEZONE": "UTC",
            "TO_TIMEZONE": "UTC",
            "PREFER_DATES_FROM": "past",
        },
    )
    return parsed


def resolve_company(raw_name: str, threshold: int = 85) -> str:
    """Fuzzy-matches messy company names against our canonical seed list."""
    cleaned = raw_name.strip()
    match = process.extractOne(
        cleaned, CANONICAL_COMPANIES, scorer=fuzz.token_sort_ratio
    )
    if match and match[1] >= threshold:
        return match[0]
    return cleaned


def is_relevant_title(title: str) -> bool:
    """Fast keyword gate to drop non-tech and senior leadership roles."""
    title_lower = f" {title.lower()} "
    if any(bad in title_lower for bad in EXCLUDE_TITLE_KEYWORDS):
        return False
    return any(keyword in title_lower for keyword in TARGET_TITLE_KEYWORDS)


def clean_jobs(
    raw_jobs: List[RawJob],
    existing_urls: Set[str],
    max_age_hours: Optional[int] = None,
) -> List[CleanJob]:
    """Filters duplicates, irrelevant roles, and stale jobs; cleans text & names."""
    max_hours = max_age_hours or get_settings().MAX_JOB_AGE_HOURS
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_hours)

    normalized_existing = {normalize_url(u) for u in existing_urls}
    seen_urls: Set[str] = set()
    seen_fingerprints: Set[Tuple[str, str]] = set()
    cleaned_list: List[CleanJob] = []

    for job in raw_jobs:
        norm_url = normalize_url(str(job.url))

        # 1. Skip already-saved URLs or duplicates within this run
        if norm_url in normalized_existing or norm_url in seen_urls:
            continue

        # 2. Drop Senior/Staff/Manager listings
        if SENIOR_TITLE_PATTERN.search(job.title):
            continue

        # 3. Skip irrelevant non-tech or senior leadership titles
        if not is_relevant_title(job.title):
            continue

        # 4. Parse date, reject bad future parses, and enforce freshness window
        posted_at = parse_posted_date(job.posted_at_raw)
        if not posted_at or posted_at < cutoff or posted_at > now + timedelta(days=1):
            continue

        # 5. Strip HTML, drop blank/429 descriptions and explicitly expired postings
        clean_desc = strip_html(job.description)
        if len(clean_desc) < 50 or EXPIRED_DESC_PATTERN.search(clean_desc):
            continue

        # 6. Resolve company & deduplicate cross-board / multi-city reposts
        canonical_company = resolve_company(job.company_raw)
        fingerprint = make_fingerprint(canonical_company, job.title)
        if fingerprint in seen_fingerprints:
            continue

        seen_urls.add(norm_url)
        seen_fingerprints.add(fingerprint)

        cleaned_list.append(
            CleanJob(
                url=norm_url,
                source=job.source,
                title=job.title.strip(),
                company_canonical=canonical_company,
                company_raw=job.company_raw,
                location=job.location,
                is_remote=job.is_remote,
                description_clean=clean_desc,
                posted_at=posted_at,
                collected_at=job.collected_at,
            )
        )

    logger.info(
        f"Cleaner funnel: {len(raw_jobs)} raw -> {len(cleaned_list)} fresh & relevant jobs (last {max_hours}h)"
    )
    return cleaned_list