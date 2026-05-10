"""
Free-source first-name finder. Hits 6 public sources in parallel, dedupes
people by (first, last), and returns a list ranked by source count. No API
keys required.

Sources:
  1. The Org (theorg.com)        - public org charts
  2. DuckDuckGo HTML search       - site:linkedin.com/in/ "<company>"
  3. GitHub user search           - api.github.com/search/users (unauthed)
  4. Wellfound                    - public company team page
  5. Crunchbase                   - public organization /people page
  6. Company team / about page    - /team /about /people on the domain
"""

import re
import json
import time
import html as html_module
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15"
)
TIMEOUT = 12

# Tokens that pass capitalization checks but aren't real first/last names.
# Used as a stop-set for BOTH positions: if either token is here, reject the pair.
COMMON_NON_NAMES = {
    # role / org words
    "the", "and", "team", "head", "chief", "vice", "president", "ceo",
    "cto", "cfo", "coo", "cmo", "cio", "founder", "founders", "engineer",
    "engineers", "manager", "director", "lead", "senior", "junior",
    "principal", "staff", "intern", "employee", "people", "person",
    # UI / nav words
    "join", "see", "all", "more", "view", "profile", "linkedin", "page",
    "home", "homepage", "menu", "search", "log", "login", "signin", "signup",
    "logout", "report", "issue", "trust", "center", "navigation", "site",
    "click", "open", "close", "next", "prev", "back", "go", "skip",
    "subscribe", "newsletter", "blog", "article", "docs", "documentation",
    "help", "support", "faq", "policy", "privacy", "cookies", "terms",
    "conditions", "use", "acceptable", "copyright", "rights", "reserved",
    # company / generic
    "company", "about", "contact", "email", "us", "we", "our", "their",
    "inc", "llc", "ltd", "lp", "corp", "corporation", "co", "gmbh", "plc",
    "capital", "ventures", "partners", "group", "holdings", "studios",
    "games", "systems", "software", "solutions", "technologies", "tech",
    "labs", "lab", "interactive", "wireless", "drive", "works", "media",
    "industries", "international", "global", "enterprises", "agency",
    # corporate modifiers / industry words
    "electronic", "electronics", "arts", "bio", "biotech", "fintech",
    "edtech", "healthtech", "proptech", "insurtech", "energy", "power",
    "dynamics", "networks", "communications", "payments", "financial",
    "securities", "equities", "robotics", "automotive", "pharma",
    "pharmaceuticals", "diagnostics", "therapeutics", "biosciences",
    # tech / product nouns
    "ai", "llm", "data", "ml", "ops", "ux", "ui", "qa", "swe", "api",
    "apis", "sdk", "cli", "app", "apps", "web", "mobile", "cloud", "edge",
    "platform", "framework", "tool", "tools", "service", "services",
    "product", "products", "feature", "features", "solution", "endpoint",
    "library", "module", "agent", "agents", "model", "models", "chat",
    "extract", "monitor", "task", "responses", "request", "results",
    "research", "study", "case", "report", "rate", "valuation", "billion",
    "million", "calculation", "cost", "metric", "metrics", "fallback",
    "type", "second", "first", "third", "user", "users", "customer",
    "customers", "sales", "marketing", "support", "infrastructure",
    "scale", "build", "built", "raises", "raised", "series", "seed",
    "round", "funding", "test", "testing", "date", "dates", "win",
    "loss", "version", "release", "launch", "announce", "announcement",
    "bench", "benchmark", "score", "rank", "evaluation", "eval",
    "programmatic", "claude", "openai", "gpt", "anthropic", "google",
    "microsoft", "apple", "amazon", "meta", "facebook", "twitter",
    "exa", "perplexity", "sonar", "opus", "sonnet", "haiku", "gemini",
    "sequoia", "andreessen", "horowitz", "founders fund", "kleiner",
    # geography / locale
    "san", "new", "los", "north", "south", "east", "west",
    "states", "united", "kingdom", "europe", "asia", "africa", "america",
    # generic verbs / adjs
    "open", "to", "work", "available", "hiring", "looking", "give",
    "find", "findall", "browse", "browsecomp", "deepresearch",
    "excluded", "included", "made", "make", "submit", "submitted",
    "field", "fields", "name", "names", "title", "titles", "role",
    "roles", "function", "functions", "department",
    # institutions / abbreviations
    "mit", "stanford", "harvard", "berkeley", "cmu", "pdos", "ipads",
    "phd", "msc", "bsc", "ba", "ma", "md",
    "hle", "browsecomp",
}

NAME_TOKEN_RE = re.compile(r"^[A-Z][a-zA-Z'\-]*[a-zA-Z]$")
FULL_NAME_RE = re.compile(r"[A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z'\-]+){1,3}")


def _slug(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[^a-z0-9\s\-]+", "", s)
    s = re.sub(r"[\s\-]+", "-", s)
    return s.strip("-")


def _looks_like_first_name(token: str) -> bool:
    if not token:
        return False
    t = token.strip().strip(",.;:()[]{}\"'")
    if len(t) < 2 or len(t) > 24:
        return False
    if t.endswith("'s") or t.endswith("’s"):
        return False
    if not NAME_TOKEN_RE.match(t):
        return False
    if t.lower() in COMMON_NON_NAMES:
        return False
    return True


def _split_full_name(full: str):
    """Return (first, last). Last may be ''. Drops middle initials/names."""
    full = re.sub(r"\s+", " ", (full or "").strip())
    if not full:
        return ("", "")
    parts = full.split(" ")
    parts = [p for p in parts if p]
    if not parts:
        return ("", "")
    if len(parts) == 1:
        return (parts[0], "")
    return (parts[0], parts[-1])


def _http_get(url: str, headers: dict = None) -> str:
    h = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"}
    if headers:
        h.update(headers)
    try:
        r = requests.get(url, headers=h, timeout=TIMEOUT, allow_redirects=True)
        if r.ok:
            return r.text or ""
    except requests.RequestException:
        pass
    return ""


def _harvest_full_names(text: str, extra_blocklist=None) -> list:
    """Pull plausible 'First Last' strings out of arbitrary text/HTML.

    extra_blocklist: optional iterable of lowercased tokens to reject in either
    position (used to reject the company name itself on its own pages).
    """
    block = {b.lower() for b in (extra_blocklist or [])}
    out = []
    for m in FULL_NAME_RE.findall(text):
        first, last = _split_full_name(m)
        if not (_looks_like_first_name(first) and _looks_like_first_name(last)):
            continue
        if first.lower() in block or last.lower() in block:
            continue
        out.append((first, last))
    return out


# --- Source 1: The Org -----------------------------------------------------
def fetch_theorg(company_name: str, domain: str) -> list:
    candidates = []
    if company_name:
        candidates.append(_slug(company_name))
    if domain:
        candidates.append(_slug(domain.split(".")[0]))
    candidates = [c for c in dict.fromkeys(candidates) if c]
    out = []
    for slug in candidates:
        body = _http_get(f"https://theorg.com/org/{slug}")
        if not body:
            continue
        m = re.search(
            r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
            body, re.DOTALL,
        )
        if m:
            blob = m.group(1)
            # Theorg's FlatPosition objects use "fullName" specifically for people;
            # plain "name" is reused for departments and partner companies, so we
            # avoid that field entirely.
            for nm in re.findall(
                r'"fullName"\s*:\s*"([A-Z][a-zA-Z\']+(?:\s+[A-Z][a-zA-Z\'\-]+){1,2})"',
                blob,
            ):
                first, last = _split_full_name(nm)
                if _looks_like_first_name(first) and _looks_like_first_name(last):
                    out.append({"first": first, "last": last, "source": "theorg"})
        if out:
            break
    return out


# --- Source 2: DuckDuckGo HTML LinkedIn dork ------------------------------
def fetch_duckduckgo_linkedin(company_name: str, domain: str) -> list:
    queries = []
    if company_name:
        queries.append(f'site:linkedin.com/in/ "{company_name}"')
    if domain:
        queries.append(f'site:linkedin.com/in/ "{domain}"')
    out = []
    for q in queries:
        body = _http_get("https://html.duckduckgo.com/html/?q=" + quote(q))
        if not body:
            continue
        for raw_title in re.findall(
            r'class="result__a"[^>]*>(.*?)</a>',
            body, re.IGNORECASE | re.DOTALL,
        ):
            title = re.sub(r"<[^>]+>", "", raw_title)
            title = html_module.unescape(title).strip()
            # LinkedIn titles look like "Firstname Lastname - Title at Company | LinkedIn"
            head = re.split(r"\s+[-|]\s+", title)[0]
            first, last = _split_full_name(head)
            if _looks_like_first_name(first) and _looks_like_first_name(last):
                out.append({"first": first, "last": last, "source": "linkedin"})
    return out


# --- Source 3: GitHub user search -----------------------------------------
def fetch_github(company_name: str, domain: str) -> list:
    if not company_name and not domain:
        return []
    host = domain.split(".")[0] if domain else ""
    # Match tokens — used to verify the GitHub profile's `company` field actually
    # references this employer (avoids matching random users whose bio just
    # mentions the word "parallel").
    match_tokens = set()
    if company_name:
        match_tokens.add(company_name.lower())
    if host:
        match_tokens.add(host.lower())
    if domain:
        match_tokens.add(domain.lower())
    qs = []
    if company_name:
        qs.append(quote(f'"{company_name}" in:bio'))
    if host:
        qs.append(quote(f'"{host}" in:bio'))
    headers = {
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
    }
    out = []
    seen_logins: set = set()
    for q in qs:
        try:
            r = requests.get(
                f"https://api.github.com/search/users?q={q}&per_page=30",
                headers=headers, timeout=TIMEOUT,
            )
            if not r.ok:
                continue
            data = r.json() or {}
        except (requests.RequestException, ValueError):
            continue
        for user in (data.get("items") or [])[:30]:
            login = (user.get("login") or "").lower()
            if not login or login in seen_logins:
                continue
            seen_logins.add(login)
            try:
                ur = requests.get(
                    f"https://api.github.com/users/{login}",
                    headers=headers, timeout=TIMEOUT,
                )
                if not ur.ok:
                    continue
                profile = ur.json() or {}
            except (requests.RequestException, ValueError):
                continue
            if profile.get("type") != "User":
                continue
            name = (profile.get("name") or "").strip()
            if not name:
                continue
            # Require the profile's `company` or `email` to reference this employer.
            # Bio-only matches catch too many false positives (anyone mentioning
            # the word "parallel" in their bio).
            haystack = " ".join([
                (profile.get("company") or ""),
                (profile.get("email") or ""),
                (profile.get("blog") or ""),
            ]).lower()
            if not any(tok in haystack for tok in match_tokens):
                continue
            first, last = _split_full_name(name)
            if _looks_like_first_name(first):
                out.append({"first": first, "last": last, "source": "github"})
    return out


# --- Source 4: Wellfound ---------------------------------------------------
def fetch_wellfound(company_name: str, domain: str) -> list:
    candidates = []
    if company_name:
        candidates.append(_slug(company_name))
    if domain:
        candidates.append(_slug(domain.split(".")[0]))
    candidates = [c for c in dict.fromkeys(candidates) if c]
    out = []
    for slug in candidates:
        body = _http_get(f"https://wellfound.com/company/{slug}")
        if not body:
            continue
        for first, last in _harvest_full_names(body):
            out.append({"first": first, "last": last, "source": "wellfound"})
        if out:
            break
    return out


# --- Source 5: Crunchbase free profile ------------------------------------
def fetch_crunchbase(company_name: str, domain: str) -> list:
    candidates = []
    if company_name:
        candidates.append(_slug(company_name))
    if domain:
        candidates.append(_slug(domain.split(".")[0]))
    candidates = [c for c in dict.fromkeys(candidates) if c]
    out = []
    for slug in candidates:
        body = _http_get(
            f"https://www.crunchbase.com/organization/{slug}/people"
        )
        if not body:
            continue
        for nm in re.findall(
            r'"name"\s*:\s*"([A-Z][a-zA-Z\']+(?:\s+[A-Z][a-zA-Z\'\-]+){1,2})"',
            body,
        ):
            first, last = _split_full_name(nm)
            if _looks_like_first_name(first) and _looks_like_first_name(last):
                out.append({"first": first, "last": last, "source": "crunchbase"})
        if out:
            break
    return out


# --- Source 6: Company team / about page ----------------------------------
TEAM_PATHS = [
    "/team", "/about", "/about-us", "/people", "/leadership",
    "/founders", "/company", "/our-team", "",
]


def fetch_company_team_page(company_name: str, domain: str) -> list:
    if not domain:
        return []
    block = set()
    if company_name:
        for tok in re.split(r"[\s\-]+", company_name):
            if tok:
                block.add(tok.lower())
    host = domain.split(".")[0]
    if host:
        block.add(host.lower())
    counts: dict = {}
    for path in TEAM_PATHS:
        body = _http_get(f"https://{domain}{path}")
        if not body:
            continue
        for first, last in _harvest_full_names(body, extra_blocklist=block):
            key = (first, last)
            counts[key] = counts.get(key, 0) + 1
    # A "name" that appears 5+ times across team pages is almost always boilerplate
    # (footer link, marketing phrase, CSS class). Real people appear 1-3 times.
    out = []
    for (first, last), n in counts.items():
        if n >= 5:
            continue
        out.append({"first": first, "last": last, "source": "team-page"})
    return out


SOURCES = [
    ("theorg",     fetch_theorg),
    ("linkedin",   fetch_duckduckgo_linkedin),
    ("github",     fetch_github),
    ("wellfound",  fetch_wellfound),
    ("crunchbase", fetch_crunchbase),
    ("team-page",  fetch_company_team_page),
]


def find_first_names(company_name: str, domain: str) -> dict:
    """Run every source in parallel; return deduped people + per-source counts.

    Output:
      {
        "people": [{"first_name", "last_name", "sources": [str, ...]}, ...],
        "source_counts": {source_name: int},
        "duration_ms": int,
      }
    """
    started = time.time()
    company_name = (company_name or "").strip()
    domain = (domain or "").strip().lower()

    company_block = set()
    for tok in re.split(r"[\s\-]+", company_name):
        if tok:
            company_block.add(tok.lower())
    if domain:
        host = domain.split(".")[0]
        if host:
            company_block.add(host.lower())

    raw: list = []
    source_counts: dict = {name: 0 for name, _ in SOURCES}
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as ex:
        futures = {ex.submit(fn, company_name, domain): name for name, fn in SOURCES}
        try:
            for fut in as_completed(futures, timeout=TIMEOUT * 2 + 5):
                name = futures[fut]
                try:
                    items = fut.result() or []
                except Exception:
                    items = []
                source_counts[name] = len(items)
                raw.extend(items)
        except TimeoutError:
            pass

    by_key: dict = {}
    for item in raw:
        first = (item.get("first") or "").strip()
        last = (item.get("last") or "").strip()
        if not _looks_like_first_name(first):
            continue
        fl, ll = first.lower(), last.lower()
        if any(b and (b in fl or (ll and b in ll)) for b in company_block if len(b) >= 4):
            continue
        if fl in company_block or (ll and ll in company_block):
            continue
        key = (first.lower(), last.lower())
        if key not in by_key:
            by_key[key] = {
                "first_name": first,
                "last_name": last,
                "sources": [item["source"]],
            }
        elif item["source"] not in by_key[key]["sources"]:
            by_key[key]["sources"].append(item["source"])

    # Merge first-name-only records into matching populated records.
    populated_by_first: dict = {}
    for (first_l, last_l), rec in by_key.items():
        if last_l and first_l not in populated_by_first:
            populated_by_first[first_l] = rec
    for (first_l, last_l), rec in list(by_key.items()):
        if not last_l and first_l in populated_by_first:
            target = populated_by_first[first_l]
            for s in rec["sources"]:
                if s not in target["sources"]:
                    target["sources"].append(s)
            del by_key[(first_l, last_l)]

    people = sorted(
        by_key.values(),
        key=lambda r: (-len(r["sources"]), r["first_name"].lower()),
    )
    return {
        "people": people,
        "source_counts": source_counts,
        "duration_ms": int((time.time() - started) * 1000),
    }


# --- Manual paste source: LinkedIn /people tab text ----------------------
# Every real person row in LinkedIn's People tab has a line ending in
#   "{Name} {1st|2nd|3rd|3rd+} degree connection"
# Anonymized rows show "LinkedIn Member" with no such line, so they fall out.
LINKEDIN_DEGREE_RE = re.compile(
    r'^\s*(.+?)\s+(?:1st|2nd|3rd\+?)\s+degree\s+connection\s*$',
    re.M,
)
# Strip trailing credential suffixes like ", MBA", ", PhD", ", Jr.", ", CFA".
LINKEDIN_SUFFIX_RE = re.compile(
    r',\s*[A-Z][A-Za-z\.]{1,8}(?:\s+[A-Z][A-Za-z\.]{1,8})*\s*$'
)


def parse_linkedin_people_text(text: str) -> dict:
    """Parse names from a raw paste of LinkedIn's company /people tab.

    Returns the same shape as `find_first_names` so callers can hand the
    result straight to the existing recipient builder.
    """
    started = time.time()
    text = text or ""
    seen: set = set()
    people: list = []
    for raw in LINKEDIN_DEGREE_RE.findall(text):
        name = LINKEDIN_SUFFIX_RE.sub("", raw.strip()).strip()
        if not name or name.lower() == "linkedin member":
            continue
        first, last = _split_full_name(name)
        if not _looks_like_first_name(first):
            continue
        if not _looks_like_first_name(last):
            last = ""
        key = (first.lower(), last.lower())
        if key in seen:
            continue
        seen.add(key)
        people.append({
            "first_name": first,
            "last_name": last,
            "sources": ["linkedin-paste"],
        })
    return {
        "people": people,
        "source_counts": {"linkedin-paste": len(people)},
        "duration_ms": int((time.time() - started) * 1000),
    }


# --- Manual paste source: plain "First Last" name list -------------------
# Strips trailing credential/suffix markers like ", Jr.", ", PhD", " IV".
# The leading (?:,|\s) is required so we don't eat real letters off a name
# (e.g. "Gjeltema" must not lose "ma" to the MA credential).
NAME_LIST_SUFFIX_RE = re.compile(
    r'(?:,|\s)\s*(?:'
    r'Jr\.?|Sr\.?|II|III|IV'
    r'|Ph\.?\s*D\.?|PhD|MBA|MD|DO|DDS|DVM|RN'
    r'|MSc|BSc|MS|BS|BA|MA|CFA|CPA|JD|Esq\.?'
    r')\s*$',
    re.IGNORECASE,
)
# Token that's just an initial: "J", "J.", "A.P." etc.
INITIAL_TOKEN_RE = re.compile(r'^[A-Za-z](?:\.[A-Za-z]?)*\.?$')


def parse_name_list_text(text: str) -> dict:
    """Parse a plain paste of names (one name per line).

    Trusts the user's curation — no source-quality filtering. Strips
    credential suffixes, drops middle initials, keeps trailing initials
    (so "Matt Y." → first="Matt", last="Y"). Returns the same shape as
    `find_first_names` so callers can hand the result straight to the
    existing recipient builder.
    """
    started = time.time()
    seen: set = set()
    people: list = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        prev = None
        while prev != line:
            prev = line
            line = NAME_LIST_SUFFIX_RE.sub('', line).strip().rstrip(',').strip()
        if not line:
            continue
        tokens = [t.strip('.,;:') for t in re.split(r'\s+', line)]
        tokens = [t for t in tokens if t]
        if not tokens:
            continue
        if not re.search(r'[A-Za-z]', tokens[0]):
            continue
        first = tokens[0]
        if len(tokens) == 1:
            last = ''
        elif len(tokens) == 2:
            last = tokens[1]
        else:
            last = tokens[-1]
            for tok in reversed(tokens[1:]):
                if not INITIAL_TOKEN_RE.match(tok):
                    last = tok
                    break
        if last.isupper() and len(last) > 1:
            last = last.capitalize()
        key = (first.lower(), last.lower())
        if key in seen:
            continue
        seen.add(key)
        people.append({
            "first_name": first,
            "last_name": last,
            "sources": ["name-paste"],
        })
    return {
        "people": people,
        "source_counts": {"name-paste": len(people)},
        "duration_ms": int((time.time() - started) * 1000),
    }


def email_variants(first_name: str, last_name: str, domain: str) -> list:
    """Single guess: first@domain. last_name is accepted for signature compat."""
    del last_name  # unused — kept so call sites don't have to change
    f = re.sub(r"[^a-z0-9]", "", (first_name or "").lower())
    domain = (domain or "").lower().strip()
    if not f or not domain:
        return []
    return [f"{f}@{domain}"]
