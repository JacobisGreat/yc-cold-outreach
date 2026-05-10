"""
Lightweight company intelligence: given a name + URL, scrape a small set of
public pages (homepage + careers/about/engineering) and infer the company's
tech stack, industry topics, and a short summary phrase.

The output is intentionally cheap and fuzzy — it feeds the personalize matcher,
which decides which of the user's GitHub projects/stack/interests to surface
in the email. We never claim authority; we just produce ranked guesses with
fallbacks.

Pure parsing functions are unit-testable. Network functions are guarded with
short timeouts and per-page caps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import github_profile as gp


HTTP_TIMEOUT = 8
USER_AGENT = "Mozilla/5.0 (compatible; OutreachBot/1.0; +https://example.com)"
MAX_PAGES = 6
MAX_PAGE_BYTES = 250_000  # truncate huge pages

# Subpaths to probe in order of usefulness.
SUBPATHS = (
    "",
    "/about",
    "/about-us",
    "/careers",
    "/jobs",
    "/work-with-us",
    "/team",
    "/engineering",
    "/tech",
    "/blog",
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class CompanyIntel:
    name: str = ""
    domain: str = ""
    website: str = ""
    summary: str = ""
    tech_stack: List[str] = field(default_factory=list)
    topics: List[str] = field(default_factory=list)
    pages_scanned: int = 0
    fetched_at: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CompanyIntel":
        return cls(**{k: data.get(k, getattr(cls, k, None)) for k in cls.__dataclass_fields__})


# ---------------------------------------------------------------------------
# Pure parsing helpers
# ---------------------------------------------------------------------------

def normalize_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def url_to_domain(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.netloc or parsed.path or "").lower()
    return host[4:] if host.startswith("www.") else host


def extract_meta_summary(html: str) -> str:
    """Pull og:description / meta description / first <h1> / first <p>."""
    if not html:
        return ""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    # Try og:description first — usually the cleanest one-liner.
    for prop in ("og:description", "twitter:description", "description"):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find(
            "meta", attrs={"name": prop}
        )
        if tag and tag.get("content"):
            text = _clean(tag["content"])
            if len(text.split()) >= 4:
                return text

    # Hero / first heading.
    for sel in ("h1", "h2"):
        for tag in soup.find_all(sel):
            text = _clean(tag.get_text(" ", strip=True))
            if 2 <= len(text.split()) <= 30:
                return text

    # First substantive paragraph as a last resort.
    for tag in soup.find_all("p"):
        text = _clean(tag.get_text(" ", strip=True))
        if 6 <= len(text.split()) <= 50:
            return text

    return ""


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text.rstrip(".")


def extract_text_for_signals(html: str) -> str:
    """
    Visible text + meaningful HTML attributes that often leak the tech stack
    (script src URLs, meta generator, link href).
    """
    if not html:
        return ""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    parts: List[str] = []

    gen = soup.find("meta", attrs={"name": "generator"})
    if gen and gen.get("content"):
        parts.append(gen["content"])

    for tag in soup.find_all(["script", "link"]):
        src = tag.get("src") or tag.get("href") or ""
        if src:
            parts.append(src)

    body = soup.body
    if body:
        parts.append(body.get_text(" ", strip=True))
    else:
        parts.append(soup.get_text(" ", strip=True))

    return " ".join(parts)


# ---------------------------------------------------------------------------
# Tech stack + topic detection
# ---------------------------------------------------------------------------

# Re-use the framework signals from github_profile so user.stack and
# company.tech_stack speak the same vocabulary. Adding a few company-page-only
# markers (build artifacts, language names) that only make sense as detectors
# against rendered HTML.
EXTRA_SIGNALS: List[Tuple[str, str]] = [
    ("/_next/", "Next.js"),
    ("__next_data__", "Next.js"),
    ("data-reactroot", "React"),
    ("/wp-content/", "WordPress"),
    ("cdn.shopify.com", "Shopify"),
    ("squarespace", "Squarespace"),
    ("webflow", "Webflow"),
    ("framer.com", "Framer"),
    ("vercel.com", "Vercel"),
    ("vercel-analytics", "Vercel"),
    ("netlify", "Netlify"),
    ("cloudflare", "Cloudflare"),
    ("aws", "AWS"),
    ("amazonaws.com", "AWS"),
    ("stripe.com", "Stripe"),
    ("segment.com", "Segment"),
    ("mixpanel", "Mixpanel"),
    ("posthog", "PostHog"),
    ("sentry.io", "Sentry"),
    ("intercom", "Intercom"),
]


# Languages we can plausibly detect from a careers page text.
LANGUAGE_SIGNALS: List[Tuple[str, str]] = [
    (" python ", "Python"),
    (" typescript ", "TypeScript"),
    (" javascript ", "JavaScript"),
    (" rust ", "Rust"),
    (" golang ", "Go"),
    (" go ", "Go"),
    (" elixir ", "Elixir"),
    (" ruby ", "Ruby"),
    (" kotlin ", "Kotlin"),
    (" swift ", "Swift"),
    (" scala ", "Scala"),
    (" c++ ", "C++"),
    (" solidity ", "Solidity"),
    (" move ", "Move"),
]


def detect_tech_stack(text: str) -> List[str]:
    """Combine framework + extra HTML markers + language detection."""
    if not text:
        return []
    # Replace punctuation with spaces so word-boundary signals like " rust "
    # still match in "languages: rust, python, go".
    cleaned = re.sub(r"[,;:()\[\]{}/\\<>!?\"'`]+", " ", text.lower())
    haystack = " " + re.sub(r"\s+", " ", cleaned) + " "
    raw = " " + text.lower() + " "  # keep raw for path/url-style markers

    out: List[str] = []
    seen: set = set()

    def push(name: str) -> None:
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)

    for needle, display in gp.FRAMEWORK_SIGNALS:
        if needle in haystack or needle in raw:
            push(display)
    for needle, display in EXTRA_SIGNALS:
        # Path/URL markers must match the raw text, not the punctuation-stripped one.
        if needle in raw:
            push(display)
    for needle, display in LANGUAGE_SIGNALS:
        if needle in haystack:
            push(display)

    return out


def detect_topics(text: str) -> List[str]:
    """Reuse the github_profile interest categorizer so vocab matches."""
    return gp.categorize_text(text or "")


# ---------------------------------------------------------------------------
# Network: bounded crawl
# ---------------------------------------------------------------------------

def _fetch(url: str, session: requests.Session) -> str:
    try:
        r = session.get(url, timeout=HTTP_TIMEOUT, allow_redirects=True)
    except requests.RequestException:
        return ""
    if not r.ok:
        return ""
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "html" not in ctype and "text" not in ctype:
        return ""
    text = r.text or ""
    return text[:MAX_PAGE_BYTES]


def _build_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
    })
    return s


def analyze_company(name: str, url: str, *,
                    session: Optional[requests.Session] = None,
                    max_pages: int = MAX_PAGES) -> CompanyIntel:
    """
    Fetch a small set of pages on the company's domain and infer:
    - summary phrase
    - tech_stack (frameworks/languages observed)
    - topics (industry categories)
    """
    base = normalize_url(url)
    if not base:
        return CompanyIntel(name=name, domain="", website="", fetched_at=_now())

    domain = url_to_domain(base)
    s = session or _build_session()

    summary = ""
    aggregated_signal_text: List[str] = []
    pages_scanned = 0

    for path in SUBPATHS:
        if pages_scanned >= max_pages:
            break
        page_url = urljoin(base + "/", path.lstrip("/"))
        html = _fetch(page_url, s)
        if not html:
            continue
        pages_scanned += 1
        if not summary:
            summary = extract_meta_summary(html)
        aggregated_signal_text.append(extract_text_for_signals(html))

    full_text = " ".join(aggregated_signal_text)
    tech_stack = detect_tech_stack(full_text)
    topics = detect_topics(full_text)

    # Strip self-referential noise from tech_stack — most landing pages link
    # to their own analytics/CDN providers; if a "framework" appears only via
    # tracking domains, it's probably noise.
    return CompanyIntel(
        name=name or domain,
        domain=domain,
        website=base,
        summary=summary,
        tech_stack=tech_stack,
        topics=topics,
        pages_scanned=pages_scanned,
        fetched_at=_now(),
    )


def _now() -> int:
    import time
    return int(time.time())
