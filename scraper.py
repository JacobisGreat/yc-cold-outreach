"""
YC Startup Scraper - fetches all YC companies and their founders.
Uses yc-oss API for bulk company data, then scrapes ycombinator.com
for founder names on each company page.
"""

import json
import os
import time
import re
import concurrent.futures
from html import unescape as html_unescape
from pathlib import Path
from typing import Optional, List, Dict
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path(__file__).parent / "data"
COMPANIES_CACHE = DATA_DIR / "companies.json"
ALL_API = "https://yc-oss.github.io/api/companies/all.json"
YC_BASE = "https://www.ycombinator.com/companies"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def fetch_all_companies():
    """Download the full company list from yc-oss API."""
    print("[*] Fetching all companies from yc-oss API...")
    resp = SESSION.get(ALL_API, timeout=30)
    resp.raise_for_status()
    companies = resp.json()
    print(f"[+] Got {len(companies)} companies")
    return companies


def extract_domain(website: str) -> Optional[str]:
    """Pull the root domain from a company website URL."""
    if not website:
        return None
    try:
        parsed = urlparse(website if "://" in website else f"https://{website}")
        host = parsed.hostname or ""
        host = host.lower().removeprefix("www.")
        if host and "." in host:
            return host
    except Exception:
        pass
    return None


JUNK_NAMES = {
    "startup directory", "hacker news", "launch yc", "work at",
    "founder directory", "y combinator", "bookface", "startup school",
}


def scrape_founders(slug: str, retries: int = 2) -> List[Dict]:
    """Scrape founder names and titles from a YC company page."""
    url = f"{YC_BASE}/{slug}"
    for attempt in range(retries + 1):
        try:
            resp = SESSION.get(url, timeout=15)
            if resp.status_code == 429:
                time.sleep(2 ** attempt)
                continue
            if resp.status_code != 200:
                return []

            founders = []
            seen = set()
            page_text = resp.text

            # Strategy 1: Extract paired name+title from HTML-encoded JSON
            # Unescape HTML entities so &quot; &#x27; etc don't break extraction
            clean_text = page_text.replace("&quot;", '"').replace("&amp;", "&").replace("&#x27;", "'")

            pairs = re.findall(
                r'"full_name":"([^"]+)","title":"([^"]+)"',
                clean_text
            )
            if pairs:
                for name, title in pairs:
                    name = name.strip()
                    if name and name not in seen and name.lower() not in JUNK_NAMES:
                        seen.add(name)
                        clean_title = title.strip().rstrip("/;")
                        if len(clean_title) > 40:
                            parts = [p.strip() for p in re.split(r'[/;]', clean_title)]
                            role_parts = [p for p in parts if p and len(p) < 30]
                            clean_title = "/".join(role_parts[:2]) if role_parts else "Founder"
                        founders.append({
                            "name": name,
                            "title": clean_title,
                            "linkedin": "",
                        })
                if founders:
                    return founders

            # Strategy 1b: fallback - just grab full_name without title
            names_only = re.findall(
                r'"full_name":"([^"]+)"', clean_text
            )
            if names_only:
                for name in names_only:
                    name = name.strip()
                    if name and name not in seen and name.lower() not in JUNK_NAMES:
                        seen.add(name)
                        founders.append({
                            "name": name,
                            "title": "Founder",
                            "linkedin": "",
                        })
                if founders:
                    return founders

            # Strategy 2: __NEXT_DATA__ script tag
            soup = BeautifulSoup(page_text, "lxml")
            scripts = soup.find_all("script", {"id": "__NEXT_DATA__"})
            if scripts:
                try:
                    data = json.loads(scripts[0].string)
                    props = data.get("props", {}).get("pageProps", {}).get("company", {})
                    for founder in props.get("founders", []):
                        name = founder.get("full_name", "").strip()
                        if name and name not in seen:
                            seen.add(name)
                            founders.append({
                                "name": name,
                                "title": founder.get("title", "Founder"),
                                "linkedin": founder.get("linkedin_url", ""),
                            })
                    if founders:
                        return founders
                except (json.JSONDecodeError, KeyError):
                    pass

            # Strategy 3: Parse ycdc-card-new divs in the Founders section
            in_founders = False
            for div in soup.find_all("div"):
                text = div.get_text(strip=True)
                if text in ("Active Founders", "Founders") and len(text) < 20:
                    in_founders = True
                    parent = div.parent
                    cards = parent.find_all("div", class_=re.compile(r"ycdc-card"))
                    for card in cards:
                        strings = list(card.stripped_strings)
                        # Cards have [Name, Title, Name, Title] (desktop + mobile)
                        for j in range(len(strings) - 1):
                            candidate = strings[j]
                            next_str = strings[j + 1].lower()
                            is_title = any(kw in next_str for kw in
                                          ["founder", "ceo", "cto", "coo", "president",
                                           "chief", "partner", "director"])
                            if (is_title and
                                    2 <= len(candidate.split()) <= 4 and
                                    candidate not in seen and
                                    candidate.lower() not in JUNK_NAMES):
                                seen.add(candidate)
                                founders.append({
                                    "name": candidate,
                                    "title": strings[j + 1],
                                    "linkedin": "",
                                })
                    break

            return founders

        except requests.RequestException:
            if attempt < retries:
                time.sleep(1)
            continue

    return []


def generate_email(first_name: str, domain: str) -> str:
    """Generate firstname@domain email."""
    clean = first_name.lower().strip().replace(" ", "")
    clean = re.sub(r'[^a-z]', '', clean)
    return f"{clean}@{domain}"


def process_company(company: dict, existing: Optional[Dict] = None) -> dict:
    """Process a single company: extract domain, scrape founders, generate emails."""
    slug = company.get("slug", "")
    name = company.get("name", "")

    if existing and slug in existing:
        cached = existing[slug]
        if cached.get("founders"):
            return cached

    domain = extract_domain(company.get("website", ""))

    result = {
        "id": company.get("id"),
        "name": name,
        "slug": slug,
        "website": company.get("website", ""),
        "domain": domain,
        "logo": company.get("small_logo_thumb_url", ""),
        "one_liner": company.get("one_liner", ""),
        "long_description": company.get("long_description", ""),
        "batch": company.get("batch", ""),
        "status": company.get("status", ""),
        "tags": company.get("tags", []),
        "industries": company.get("industries", []),
        "team_size": company.get("team_size", 0),
        "is_hiring": company.get("isHiring", False),
        "location": company.get("all_locations", ""),
        "yc_url": company.get("url", f"{YC_BASE}/{slug}"),
        "founders": [],
    }

    raw_founders = scrape_founders(slug)
    for f in raw_founders:
        first_name = f["name"].split()[0] if f["name"] else ""
        email = generate_email(first_name, domain) if domain and first_name else ""
        result["founders"].append({
            "name": f["name"],
            "title": f.get("title", "Founder"),
            "first_name": first_name,
            "email": email,
            "linkedin": f.get("linkedin", ""),
        })

    return result


def load_cache() -> Dict:
    """Load previously scraped data."""
    if COMPANIES_CACHE.exists():
        with open(COMPANIES_CACHE) as f:
            data = json.load(f)
            return {c["slug"]: c for c in data}
    return {}


def save_cache(companies: List[Dict]):
    """Save scraped data to disk."""
    DATA_DIR.mkdir(exist_ok=True)
    with open(COMPANIES_CACHE, "w") as f:
        json.dump(companies, f, indent=1)
    print(f"[+] Saved {len(companies)} companies to {COMPANIES_CACHE}")


def scrape_all(max_workers: int = 8, batch_size: int = 50, limit: Optional[int] = None):
    """
    Main scrape pipeline.
    - Fetches all companies from API
    - Scrapes founder data from individual pages
    - Saves incrementally
    """
    all_companies = fetch_all_companies()

    # Filter to active companies with websites
    companies = [
        c for c in all_companies
        if c.get("status") == "Active" and c.get("website")
    ]
    print(f"[*] {len(companies)} active companies with websites")

    if limit:
        companies = companies[:limit]

    existing = load_cache()
    results = list(existing.values()) if existing else []
    processed_slugs = {r["slug"] for r in results if r.get("founders")}

    to_process = [c for c in companies if c["slug"] not in processed_slugs]
    print(f"[*] {len(to_process)} companies need founder scraping")
    print(f"[*] {len(processed_slugs)} already cached")

    total = len(to_process)
    done = 0

    for i in range(0, total, batch_size):
        batch = to_process[i:i + batch_size]

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(process_company, c, None): c["slug"]
                for c in batch
            }
            for future in concurrent.futures.as_completed(futures):
                slug = futures[future]
                try:
                    result = future.result()
                    results.append(result)
                    done += 1
                    n_founders = len(result.get("founders", []))
                    if done % 10 == 0 or n_founders > 0:
                        print(f"  [{done}/{total}] {result['name']}: {n_founders} founders")
                except Exception as e:
                    print(f"  [!] Error processing {slug}: {e}")
                    done += 1

        save_cache(results)
        if i + batch_size < total:
            time.sleep(1)

    save_cache(results)
    print(f"\n[+] Done! {len(results)} total companies processed")
    return results


if __name__ == "__main__":
    scrape_all()
