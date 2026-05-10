"""
YC Outreach Dashboard - Flask app for browsing YC companies and sending
personalized cold emails to founders via Gmail.
"""

import json
import os
import re
import base64
import threading
import time
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote


def _load_dotenv(path: str = ".env") -> None:
    """Tiny .env loader — KEY=VALUE per line, # comments allowed, optional
    surrounding quotes. Avoids the python-dotenv dependency."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv()

import requests
from flask import (
    Flask, render_template, jsonify, request,
    redirect, url_for, session, make_response
)
import google.oauth2.credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

import github_profile
import company_intel
import personalize
import name_finder
import projects_polish

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", os.urandom(32).hex())

# Keep request payloads bounded so unvalidated JSON can't be used as a DoS lever.
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB

# Pagination caps (used by /api/companies)
MAX_PER_PAGE = 200

DATA_DIR = Path(__file__).parent / "data"
COMPANIES_FILE = DATA_DIR / "companies.json"
CUSTOM_COMPANIES_FILE = DATA_DIR / "custom_companies.json"
USER_PROFILE_FILE = DATA_DIR / "user_profile.json"
COMPANY_INTEL_FILE = DATA_DIR / "company_intel.json"
COMPANY_INTEL_TTL_SECONDS = 7 * 24 * 60 * 60  # cache for a week
CLIENT_SECRETS_FILE = Path(__file__).parent / "client_secret.json"

GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "").strip()
GITHUB_OAUTH_SCOPES = "read:user repo"  # `repo` includes private repo read

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]

# Only allow insecure-transport OAuth in dev — production must use HTTPS.
if os.environ.get("FLASK_ENV", "development") == "development":
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")

DEFAULT_TEMPLATE = """Hi {name}!

I'm {your_name} and I build {your_focus_areas}.

I've built things like {projects}.

I'm really interested in {topics}, which is why {company} stood out to me.

Would it be possible to join {company} as an engineering intern?

Regards,
{your_name}

LinkedIn: linkedin({your_linkedin_url})
GitHub: github({your_github_url})"""

# Used when {projects} appears but no GitHub profile is saved yet.
FALLBACK_PROJECTS = "trading bots, escrow systems, and AI workflows"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_companies():
    if COMPANIES_FILE.exists():
        with open(COMPANIES_FILE) as f:
            return json.load(f)
    return []


def load_custom_companies():
    if CUSTOM_COMPANIES_FILE.exists():
        with open(CUSTOM_COMPANIES_FILE) as f:
            return json.load(f)
    return []


def save_custom_companies(companies):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(CUSTOM_COMPANIES_FILE, "w") as f:
        json.dump(companies, f, indent=2)


def load_user_profile() -> dict:
    if USER_PROFILE_FILE.exists():
        try:
            with open(USER_PROFILE_FILE) as f:
                return json.load(f) or {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_user_profile(profile: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(USER_PROFILE_FILE, "w") as f:
        json.dump(profile, f, indent=2)


# ---------------------------------------------------------------------------
# Company intel cache (so per-send personalization doesn't re-scrape)
# ---------------------------------------------------------------------------

_INTEL_LOCK = threading.Lock()


def _load_intel_cache() -> dict:
    if COMPANY_INTEL_FILE.exists():
        try:
            with open(COMPANY_INTEL_FILE) as f:
                return json.load(f) or {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_intel_cache(cache: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(COMPANY_INTEL_FILE, "w") as f:
        json.dump(cache, f, indent=2)


def _company_website(company: dict) -> str:
    """Best-effort URL for a company record (YC or custom)."""
    for key in ("website", "url", "site", "company_url"):
        v = company.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def get_or_fetch_company_intel(company: dict) -> dict:
    """
    Return a cached CompanyIntel dict for this company, fetching it if missing
    or stale. Falls back to an empty intel dict on any failure so callers can
    still run.
    """
    website = _company_website(company)
    if not website:
        return {}
    domain = company_intel.url_to_domain(website)
    if not domain:
        return {}

    now = int(time.time())
    with _INTEL_LOCK:
        cache = _load_intel_cache()
        cached = cache.get(domain)
        if cached and (now - int(cached.get("fetched_at") or 0)) < COMPANY_INTEL_TTL_SECONDS:
            return cached

    try:
        intel = company_intel.analyze_company(company.get("name", ""), website)
        intel_dict = intel.to_dict()
    except Exception:
        return cache.get(domain, {}) if cache else {}

    with _INTEL_LOCK:
        cache = _load_intel_cache()
        cache[domain] = intel_dict
        _save_intel_cache(cache)

    return intel_dict


def slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "company"


def find_company(slug: str) -> dict:
    """Look up a company by slug across both YC and custom lists."""
    for c in load_custom_companies():
        if c.get("slug") == slug:
            return c
    for c in load_companies():
        if c.get("slug") == slug:
            return c
    return {}


# ---------------------------------------------------------------------------
# Recipient discovery: scrape first names from free public sources, then
# generate plausible email patterns. See name_finder.py for source list.
# ---------------------------------------------------------------------------


def _build_recipients(domain: str, people: list) -> list:
    """Expand each {first_name, last_name, sources} into a single firstname@
    row. The greeting field (`name`) is just the first name since that's what
    the email template substitutes into {name}."""
    recipients = []
    for person in people:
        first = (person.get("first_name") or "").strip()
        last = (person.get("last_name") or "").strip()
        sources = person.get("sources") or []
        for email in name_finder.email_variants(first, last, domain):
            recipients.append({
                "first_name": first,
                "last_name": last,
                "name": first,
                "email": email,
                "title": "",
                "pattern": "first",
                "sources": sources,
            })
    return recipients


def build_topics(company: dict) -> str:
    tags = company.get("tags", [])
    industries = company.get("industries", [])
    one_liner = company.get("one_liner", "")

    combined = tags[:3] + [i for i in industries if i not in tags][:2]
    if not combined and one_liner:
        combined = [one_liner.rstrip(".").lower()]
    if not combined:
        return "what you're building"
    if len(combined) == 1:
        return combined[0].lower()
    elif len(combined) == 2:
        return f"{combined[0].lower()} and {combined[1].lower()}"
    else:
        return ", ".join(c.lower() for c in combined[:-1]) + f", and {combined[-1].lower()}"


# Generic mailbox / role words that show up as "founder names" when the
# contact list was scraped from group inboxes (security@, support@, …).
# Greeting them by these reads as a glitch, so we fall back to "there".
_GENERIC_NAMES = {
    "security", "support", "info", "hello", "hi", "team", "contact",
    "admin", "sales", "press", "careers", "jobs", "hiring", "founders",
    "noreply", "no-reply", "help", "office", "mail", "postmaster",
}


def _safe_first_name(founder_name: str) -> str:
    if not founder_name:
        return "there"
    first = founder_name.strip().split()[0] if founder_name.strip() else ""
    if not first or first.lower() in _GENERIC_NAMES:
        return "there"
    return first


def _normalize_template(template: str) -> str:
    """Bring any incoming template up to the canonical wording.

    Browsers cache old `index.html` and old `emailTemplate` localStorage
    entries, so a request can land on the server with stale wording even
    after we ship a new template. We rewrite it server-side so the user's
    inbox can't show outdated copy regardless of cache state.
    """
    t = template
    # Old wording -> new wording.
    t = re.sub(r"I've worked on things like", "I've built things like", t)
    t = re.sub(r"I have worked on things like", "I have built things like", t)
    # Strip any leftover ", using mostly {stack}" / ", mostly with {stack}"
    # phrases (and any orphan {stack} tag).
    t = re.sub(r",?\s*(?:using\s+)?mostly\s+(?:with\s+)?\{stack\}", "", t)
    t = re.sub(r",?\s*\{stack\}", "", t)
    # Move "(my dream company)" from the first {company} mention to the
    # "join {company}" mention so the email doesn't say it twice or in the
    # wrong place.
    if "{company} (my dream company) stood out" in t:
        t = t.replace("{company} (my dream company) stood out", "{company} stood out")
        if "join {company} (my dream company)" not in t:
            t = t.replace("join {company}", "join {company} (my dream company)", 1)
    # Collapse double spaces left behind by the rewrites above.
    t = re.sub(r" {2,}", " ", t)
    return t


def fill_template(template: str, founder_name: str, company: dict, keep_name: bool = False) -> str:
    """
    Substitute {name}, {company}, {projects}, {topics} for one outreach.

    `{projects}` / `{topics}` are personalized: we scrape the company's site
    (cached) to learn what they do, then surface the user's projects and
    interests that overlap most. Falls back to the user's top items, then to
    hardcoded fallbacks, so the email is never missing pieces.

    When `keep_name=True`, `{name}` is left as a literal placeholder so the
    output can be saved as a per-company template that re-substitutes the
    recipient's first name at send time.
    """
    template = _normalize_template(template)
    first_name = _safe_first_name(founder_name)
    company_name = company.get("name", "your company")

    profile = load_user_profile()
    intel: dict = {}
    needs_personalize = any(tag in template for tag in ("{projects}", "{topics}"))
    if needs_personalize and profile.get("projects"):
        try:
            intel = get_or_fetch_company_intel(company)
        except Exception:
            intel = {}

    matched_projects: list = []
    if intel and profile.get("projects"):
        matched = personalize.match(
            profile, intel, category_for_text=github_profile.categorize_text,
        )
        projects = matched["projects"] or FALLBACK_PROJECTS
        topics = matched["topics"] or build_topics(company)
        matched_projects = matched.get("matched_projects") or []
    else:
        projects = (profile.get("projects_summary") or "").strip() or FALLBACK_PROJECTS
        topics = build_topics(company)

    # Free-LLM polish on JUST the {projects} snippet — strips repo names and
    # near-duplicate phrases. No-op if GROQ_API_KEY is unset.
    projects = projects_polish.polish_projects_phrase(projects, matched_projects)

    result = template if keep_name else template.replace("{name}", first_name)
    result = result.replace("{topics}", topics)
    result = result.replace("{company}", company_name)
    result = result.replace("{projects}", projects)
    return _final_goover(result)


def _final_goover(body: str) -> str:
    """Last sanity pass on the rendered email body before send/preview.

    Catches the artifacts users actually noticed: mid-word ellipses ("Tr…"),
    orphan punctuation from a truncated phrase, double spaces, stray spaces
    before commas/periods, and trailing whitespace on each line. Whitespace
    inside link tokens like `github(https://...)` is preserved.
    """
    lines = body.split("\n")
    out_lines = []
    for line in lines:
        # Drop a trailing ellipsis attached to a half-word inside an inline list,
        # e.g. "...HuggingFace Tr…, mostly with..." -> "...HuggingFace, mostly with..."
        line = re.sub(r"\s+\S*?…(?=[,.;])", "", line)
        # Strip a trailing ellipsis at end of phrase before a comma/period.
        line = re.sub(r"…(?=[,.;])", "", line)
        # Collapse double spaces (but not on link-only lines).
        line = re.sub(r" {2,}", " ", line)
        # Remove space before punctuation.
        line = re.sub(r" +([,.;:!?])", r"\1", line)
        # Fix ", and ," / ", ," artifacts from removed phrases.
        line = re.sub(r",\s*,", ",", line)
        line = re.sub(r",\s*and\s*,", ", and ", line)
        # Trim trailing whitespace.
        line = line.rstrip()
        out_lines.append(line)
    return "\n".join(out_lines)


def credentials_from_session():
    """Rebuild google credentials from the Flask session."""
    if "credentials" not in session:
        return None
    info = session["credentials"]
    return google.oauth2.credentials.Credentials(
        token=info["token"],
        refresh_token=info.get("refresh_token"),
        token_uri=info["token_uri"],
        client_id=info["client_id"],
        client_secret=info["client_secret"],
        scopes=info["scopes"],
    )


def save_credentials_to_session(creds):
    session["credentials"] = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": list(creds.scopes or []),
    }


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/auth/login")
def auth_login():
    if not CLIENT_SECRETS_FILE.exists():
        return jsonify({"error": "client_secret.json not found. See README."}), 400

    flow = Flow.from_client_secrets_file(
        str(CLIENT_SECRETS_FILE),
        scopes=SCOPES,
        redirect_uri=url_for("auth_callback", _external=True),
    )
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    session["oauth_state"] = state
    session["oauth_code_verifier"] = getattr(flow, "code_verifier", None)
    return redirect(authorization_url)


@app.route("/auth/callback")
def auth_callback():
    if not CLIENT_SECRETS_FILE.exists():
        return "Missing client_secret.json", 400

    flow = Flow.from_client_secrets_file(
        str(CLIENT_SECRETS_FILE),
        scopes=SCOPES,
        state=session.get("oauth_state"),
        redirect_uri=url_for("auth_callback", _external=True),
    )
    code_verifier = session.pop("oauth_code_verifier", None)
    if code_verifier:
        flow.code_verifier = code_verifier
    flow.fetch_token(authorization_response=request.url)

    creds = flow.credentials
    save_credentials_to_session(creds)

    # Fetch user email for display
    service = build("oauth2", "v2", credentials=creds)
    user_info = service.userinfo().get().execute()
    session["user_email"] = user_info.get("email", "")
    session["user_name"] = user_info.get("name", "")

    return redirect(url_for("index"))


@app.route("/auth/logout")
def auth_logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/api/auth-status")
def auth_status():
    if "credentials" in session and session.get("user_email"):
        return jsonify({
            "logged_in": True,
            "email": session["user_email"],
            "name": session.get("user_name", ""),
        })
    return jsonify({"logged_in": False})


# ---------------------------------------------------------------------------
# Gmail send
# ---------------------------------------------------------------------------

@app.route("/api/gmail-send", methods=["POST"])
def gmail_send():
    creds = credentials_from_session()
    if not creds:
        return jsonify({"error": "Not logged in. Sign in with Google first."}), 401

    data = request.json
    template = data.get("template", DEFAULT_TEMPLATE)
    founder_name = data.get("founder_name", "")
    founder_email = data.get("founder_email", "")
    company_slug = data.get("company_slug", "")
    subject = data.get("subject", "Building with {company}")
    body_override = (data.get("body_override") or "").strip()

    company = find_company(company_slug)

    if body_override:
        body = body_override.replace("{name}", _safe_first_name(founder_name))
    else:
        body = fill_template(template, founder_name, company)
    company_name = company.get("name", "")
    subject_filled = subject.replace("{company}", company_name)

    try:
        service = build("gmail", "v1", credentials=creds)
        html_body = re.sub(r'(\w+)\((https?://[^\)]+)\)', r'<a href="\2">\1</a>', body)
        html_body = "<div style='font-family:sans-serif;font-size:14px;line-height:1.6'>" + html_body.replace("\n", "<br>") + "</div>"
        msg = MIMEText(html_body, "html")
        msg["To"] = founder_email
        msg["Subject"] = subject_filled

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        service.users().messages().send(
            userId="me", body={"raw": raw}
        ).execute()

        # Refresh token if it was updated
        save_credentials_to_session(creds)

        return jsonify({"success": True, "message": f"Sent to {founder_email} via Gmail"})
    except Exception as e:
        err = str(e)
        if "invalid_grant" in err or "expired" in err:
            session.clear()
            return jsonify({"error": "Session expired. Please sign in again."}), 401
        return jsonify({"error": err}), 500


# ---------------------------------------------------------------------------
# Existing API routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    resp = make_response(render_template("index.html"))
    # Disable caching so old HTML/JS doesn't keep stale templates alive after
    # we ship updates.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/api/companies")
def api_companies():
    companies = load_companies()

    q = request.args.get("q", "").lower().strip()
    status = request.args.get("status", "").strip()
    hiring = request.args.get("hiring", "").strip()
    batch = request.args.get("batch", "").strip()
    has_founders = request.args.get("has_founders", "").strip()
    industry = request.args.get("industry", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = max(1, min(MAX_PER_PAGE, int(request.args.get("per_page", 50))))
    except (TypeError, ValueError):
        page, per_page = 1, 50

    if q:
        companies = [
            c for c in companies
            if q in c.get("name", "").lower()
            or q in c.get("one_liner", "").lower()
            or q in " ".join(c.get("tags", [])).lower()
            or q in " ".join(c.get("industries", [])).lower()
        ]
    if status:
        companies = [c for c in companies if c.get("status", "").lower() == status.lower()]
    if hiring == "true":
        companies = [c for c in companies if c.get("is_hiring")]
    if batch:
        batches_list = [b.strip().lower() for b in batch.split(",") if b.strip()]
        companies = [c for c in companies if c.get("batch", "").lower() in batches_list]
    if has_founders == "true":
        companies = [c for c in companies if c.get("founders")]
    if industry:
        companies = [
            c for c in companies
            if industry.lower() in " ".join(c.get("industries", [])).lower()
            or industry.lower() in " ".join(c.get("tags", [])).lower()
        ]

    total = len(companies)
    start = (page - 1) * per_page
    end = start + per_page

    return jsonify({
        "companies": companies[start:end],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    })


@app.route("/api/stats")
def api_stats():
    companies = load_companies()
    return jsonify({
        "total_companies": len(companies),
        "total_founders": sum(len(c.get("founders", [])) for c in companies),
        "companies_with_founders": sum(1 for c in companies if c.get("founders")),
        "hiring_companies": sum(1 for c in companies if c.get("is_hiring")),
        "batches": sorted(set(c.get("batch", "") for c in companies if c.get("batch"))),
        "industries": sorted(set(ind for c in companies for ind in c.get("industries", []))),
    })


@app.route("/api/custom-companies", methods=["GET"])
def list_custom_companies():
    return jsonify({"companies": load_custom_companies()})


@app.route("/api/custom-companies", methods=["POST"])
def create_custom_company():
    data = request.json or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name is required"}), 400

    companies = load_custom_companies()
    base_slug = slugify(name)
    slug = base_slug
    n = 2
    existing = {c.get("slug") for c in companies}
    while slug in existing:
        slug = f"{base_slug}-{n}"
        n += 1

    website = (data.get("website") or "").strip()
    domain = ""
    if website:
        m = re.match(r"^(?:https?://)?(?:www\.)?([^/]+)", website)
        domain = m.group(1) if m else website

    tags_raw = data.get("tags") or []
    if isinstance(tags_raw, str):
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
    else:
        tags = [str(t).strip() for t in tags_raw if str(t).strip()]

    founders = []
    for f in data.get("founders") or []:
        fname = (f.get("name") or "").strip()
        if not fname:
            continue
        founders.append({
            "name": fname,
            "email": (f.get("email") or "").strip(),
            "title": (f.get("title") or "").strip(),
        })

    company = {
        "slug": slug,
        "name": name,
        "website": website,
        "domain": domain,
        "one_liner": (data.get("one_liner") or "").strip(),
        "long_description": (data.get("long_description") or "").strip(),
        "tags": tags,
        "industries": [],
        "logo": "",
        "yc_url": "",
        "batch": "",
        "is_hiring": bool(data.get("is_hiring")),
        "founders": founders,
        "is_custom": True,
    }
    companies.append(company)
    save_custom_companies(companies)
    return jsonify(company)


# ---------------------------------------------------------------------------
# Category-based discovery
# ---------------------------------------------------------------------------

DISCOVERY_LISTS = {
    "crypto": [
        ("Coinbase", "coinbase.com"),
        ("Kraken", "kraken.com"),
        ("Circle", "circle.com"),
        ("Gemini", "gemini.com"),
        ("Phantom", "phantom.app"),
        ("Helius", "helius.dev"),
        ("Magic Eden", "magiceden.io"),
        ("Consensys", "consensys.io"),
        ("Chainalysis", "chainalysis.com"),
        ("Dune Analytics", "dune.com"),
        ("Alchemy", "alchemy.com"),
        ("Polygon Labs", "polygon.technology"),
        ("Solana Foundation", "solana.com"),
        ("Aave", "aave.com"),
        ("Uniswap Labs", "uniswap.org"),
        ("OP Labs", "optimism.io"),
        ("Offchain Labs", "arbitrum.io"),
        ("Anchorage Digital", "anchorage.com"),
        ("Fireblocks", "fireblocks.com"),
        ("Paxos", "paxos.com"),
        ("Pump.fun", "pump.fun"),
        ("Axiom", "axiom.trade"),
        ("Jito Labs", "jito.network"),
        ("Drift", "drift.trade"),
        ("Hyperliquid", "hyperliquid.xyz"),
        ("Backpack", "backpack.exchange"),
        ("Goldsky", "goldsky.com"),
        ("Blocknative", "blocknative.com"),
        ("Privy", "privy.io"),
        ("Dynamic", "dynamic.xyz"),
        ("Reservoir", "reservoir.tools"),
        ("OpenSea", "opensea.io"),
        ("Etherscan", "etherscan.io"),
        ("Tenderly", "tenderly.co"),
        ("Paradigm", "paradigm.xyz"),
        ("Flashbots", "flashbots.net"),
        ("EigenLayer", "eigenlayer.xyz"),
        ("Lido", "lido.fi"),
        ("Chainlink Labs", "chain.link"),
        ("LayerZero", "layerzero.network"),
        ("Wormhole", "wormhole.com"),
    ],
    "ai": [
        ("Anthropic", "anthropic.com"),
        ("OpenAI", "openai.com"),
        ("Cohere", "cohere.com"),
        ("Hugging Face", "huggingface.co"),
        ("Mistral", "mistral.ai"),
        ("Together AI", "together.ai"),
        ("Replicate", "replicate.com"),
        ("Modal", "modal.com"),
        ("Runway", "runway.com"),
        ("Pika", "pika.art"),
        ("Suno", "suno.ai"),
        ("Perplexity", "perplexity.ai"),
        ("Glean", "glean.com"),
        ("Harvey", "harvey.ai"),
        ("Adept", "adept.ai"),
        ("Stability AI", "stability.ai"),
        ("Character.AI", "character.ai"),
        ("Cresta", "cresta.com"),
        ("Sierra", "sierra.ai"),
        ("Cursor", "cursor.com"),
        ("Codeium", "codeium.com"),
        ("Magic", "magic.dev"),
        ("Imbue", "imbue.com"),
    ],
    "cybersecurity": [
        ("CrowdStrike", "crowdstrike.com"),
        ("SentinelOne", "sentinelone.com"),
        ("Snyk", "snyk.io"),
        ("Lacework", "lacework.com"),
        ("Vanta", "vanta.com"),
        ("Drata", "drata.com"),
        ("Tailscale", "tailscale.com"),
        ("Wiz", "wiz.io"),
        ("Cloudflare", "cloudflare.com"),
        ("HashiCorp", "hashicorp.com"),
        ("1Password", "1password.com"),
        ("Bitwarden", "bitwarden.com"),
        ("Okta", "okta.com"),
        ("Auth0", "auth0.com"),
        ("Censys", "censys.io"),
        ("Material Security", "material.security"),
        ("Persona", "withpersona.com"),
        ("Trail of Bits", "trailofbits.com"),
        ("Abnormal Security", "abnormalsecurity.com"),
        ("Hadrian", "hadrian.io"),
        ("Palo Alto Networks", "paloaltonetworks.com"),
        ("Zscaler", "zscaler.com"),
        ("Fortinet", "fortinet.com"),
        ("Rapid7", "rapid7.com"),
        ("Tenable", "tenable.com"),
        ("Qualys", "qualys.com"),
        ("Darktrace", "darktrace.com"),
        ("Arctic Wolf", "arcticwolf.com"),
        ("Netskope", "netskope.com"),
        ("Sumo Logic", "sumologic.com"),
        ("CyberArk", "cyberark.com"),
        ("BeyondTrust", "beyondtrust.com"),
        ("JumpCloud", "jumpcloud.com"),
        ("Ping Identity", "pingidentity.com"),
        ("SailPoint", "sailpoint.com"),
        ("Sysdig", "sysdig.com"),
        ("Aqua Security", "aquasec.com"),
        ("Orca Security", "orca.security"),
        ("Veracode", "veracode.com"),
        ("Checkmarx", "checkmarx.com"),
        ("Sonatype", "sonatype.com"),
        ("Chainguard", "chainguard.dev"),
        ("Endor Labs", "endorlabs.com"),
        ("Socket", "socket.dev"),
        ("Semgrep", "semgrep.dev"),
        ("GitGuardian", "gitguardian.com"),
        ("Doppler", "doppler.com"),
        ("Salt Security", "salt.security"),
        ("HackerOne", "hackerone.com"),
        ("Bugcrowd", "bugcrowd.com"),
        ("Synack", "synack.com"),
        ("NextDNS", "nextdns.io"),
        ("Yubico", "yubico.com"),
        ("Beyond Identity", "beyondidentity.com"),
        ("Push Security", "pushsecurity.com"),
        ("Stytch", "stytch.com"),
        ("WorkOS", "workos.com"),
        ("StrongDM", "strongdm.com"),
        ("Teleport", "goteleport.com"),
        ("Twingate", "twingate.com"),
        ("ThreatLocker", "threatlocker.com"),
        ("Huntress", "huntress.com"),
        ("Red Canary", "redcanary.com"),
        ("Expel", "expel.com"),
        ("Recorded Future", "recordedfuture.com"),
        ("Mandiant", "mandiant.com"),
        ("Akamai", "akamai.com"),
        ("Imperva", "imperva.com"),
        ("DataDome", "datadome.co"),
        ("HUMAN Security", "humansecurity.com"),
        ("Arkose Labs", "arkoselabs.com"),
        ("Fingerprint", "fingerprint.com"),
        ("Sift", "sift.com"),
        ("Forter", "forter.com"),
        ("Socure", "socure.com"),
        ("Alloy", "alloy.com"),
        ("Onfido", "onfido.com"),
        ("Jumio", "jumio.com"),
        ("Sumsub", "sumsub.com"),
        ("Footprint", "onefootprint.com"),
        ("Cyera", "cyera.io"),
        ("Island", "island.io"),
        ("Cyberhaven", "cyberhaven.com"),
        ("Nudge Security", "nudgesecurity.com"),
        ("Drata", "drata.com"),
        ("Kolide", "kolide.com"),
        ("Tines", "tines.com"),
        ("Torq", "torq.io"),
        ("Cribl", "cribl.io"),
        ("Panther", "panther.com"),
        ("RunReveal", "runreveal.com"),
        ("Anvilogic", "anvilogic.com"),
        ("Dropzone AI", "dropzone.ai"),
        ("Prophet Security", "prophetsecurity.ai"),
    ],
    "fintech": [
        ("Plaid", "plaid.com"),
        ("Brex", "brex.com"),
        ("Mercury", "mercury.com"),
        ("Ramp", "ramp.com"),
        ("Stripe", "stripe.com"),
        ("Block", "block.xyz"),
        ("Chime", "chime.com"),
        ("Modern Treasury", "moderntreasury.com"),
        ("Pilot", "pilot.com"),
        ("Carta", "carta.com"),
        ("Anrok", "anrok.com"),
        ("Finch", "tryfinch.com"),
        ("Increase", "increase.com"),
        ("Wise", "wise.com"),
        ("Revolut", "revolut.com"),
    ],
    "health": [
        ("Hims & Hers", "hims.com"),
        ("Ro", "ro.co"),
        ("Forward", "goforward.com"),
        ("23andMe", "23andme.com"),
        ("Calm", "calm.com"),
        ("Headspace", "headspace.com"),
        ("Maven Clinic", "mavenclinic.com"),
        ("Tia", "asktia.com"),
        ("Tempus", "tempus.com"),
        ("Devoted Health", "devoted.com"),
        ("Color", "color.com"),
        ("Cityblock Health", "cityblock.com"),
        ("PathAI", "pathai.com"),
        ("Spring Health", "springhealth.com"),
        ("Cedar", "cedar.com"),
    ],
    "devtools": [
        ("Vercel", "vercel.com"),
        ("Linear", "linear.app"),
        ("Notion", "notion.so"),
        ("Figma", "figma.com"),
        ("Sentry", "sentry.io"),
        ("Datadog", "datadoghq.com"),
        ("Grafana Labs", "grafana.com"),
        ("PlanetScale", "planetscale.com"),
        ("Supabase", "supabase.com"),
        ("Neon", "neon.tech"),
        ("Railway", "railway.com"),
        ("Render", "render.com"),
        ("Fly.io", "fly.io"),
        ("Replit", "replit.com"),
        ("StackBlitz", "stackblitz.com"),
        ("Cursor", "cursor.com"),
        ("Codeium", "codeium.com"),
        ("Resend", "resend.com"),
        ("Clerk", "clerk.com"),
        ("Inngest", "inngest.com"),
    ],
    "browsing": [
        ("Browser Use", "browser-use.com"),
        ("Parallel", "parallel.ai"),
        ("Browserbase", "browserbase.com"),
        ("Stagehand", "stagehand.dev"),
        ("Anchor Browser", "anchorbrowser.io"),
        ("Steel", "steel.dev"),
        ("Hyperbrowser", "hyperbrowser.ai"),
        ("Skyvern", "skyvern.com"),
        ("Multion", "multion.ai"),
        ("Adept", "adept.ai"),
        ("AgentQL", "agentql.com"),
        ("Reworkd", "reworkd.ai"),
        ("Firecrawl", "firecrawl.dev"),
        ("Apify", "apify.com"),
        ("Bright Data", "brightdata.com"),
        ("Spider", "spider.cloud"),
        ("ScrapingBee", "scrapingbee.com"),
        ("Browserless", "browserless.io"),
        ("Diffbot", "diffbot.com"),
        ("Crawlee", "crawlee.dev"),
        ("Mendable", "mendable.ai"),
        ("Exa", "exa.ai"),
        ("Tavily", "tavily.com"),
        ("You.com", "you.com"),
        ("Perplexity", "perplexity.ai"),
        ("Vercel AI", "v0.dev"),
        ("Induced", "induced.ai"),
        ("Lindy", "lindy.ai"),
        ("Cognition", "cognition.ai"),
        ("Imbue", "imbue.com"),
    ],
    "climate": [
        ("Watershed", "watershed.com"),
        ("Persefoni", "persefoni.com"),
        ("Pachama", "pachama.com"),
        ("Charm Industrial", "charmindustrial.com"),
        ("Climeworks", "climeworks.com"),
        ("Twelve", "twelve.co"),
        ("Carbon Direct", "carbon-direct.com"),
        ("Patch", "patch.io"),
        ("Crusoe Energy", "crusoeenergy.com"),
        ("Form Energy", "formenergy.com"),
        ("Sublime Systems", "sublime-systems.com"),
    ],
}

CATEGORY_ALIASES = {
    "crypto": "crypto", "web3": "crypto", "blockchain": "crypto",
    "defi": "crypto", "nft": "crypto", "cryptocurrency": "crypto",
    "ai": "ai", "ml": "ai", "machine learning": "ai", "llm": "ai",
    "artificial intelligence": "ai", "generative ai": "ai",
    "cyber": "cybersecurity", "security": "cybersecurity",
    "cybersec": "cybersecurity", "infosec": "cybersecurity",
    "cybersecurity": "cybersecurity", "appsec": "cybersecurity",
    "fintech": "fintech", "finance": "fintech", "payments": "fintech",
    "banking": "fintech",
    "health": "health", "healthtech": "health", "medical": "health",
    "biotech": "health", "wellness": "health",
    "devtools": "devtools", "dev tools": "devtools", "developer tools": "devtools",
    "infra": "devtools", "infrastructure": "devtools", "saas": "devtools",
    "climate": "climate", "cleantech": "climate", "clean tech": "climate",
    "energy": "climate", "carbon": "climate", "sustainability": "climate",
    "browsing": "browsing", "browser": "browsing", "ai browser": "browsing",
    "ai web browsing": "browsing", "ai browsing": "browsing",
    "web browsing": "browsing", "web agents": "browsing",
    "browser automation": "browsing", "web automation": "browsing",
    "agents": "browsing", "ai agents": "browsing", "scraping": "browsing",
    "crawling": "browsing", "web search": "browsing",
}


def resolve_category(query: str) -> str:
    q = (query or "").strip().lower()
    if not q:
        return ""
    if q in DISCOVERY_LISTS:
        return q
    if q in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[q]
    # fuzzy: any alias contained in query, or vice versa
    for alias, canonical in CATEGORY_ALIASES.items():
        if alias in q or q in alias:
            return canonical
    return ""


@app.route("/api/discover-companies", methods=["POST"])
def discover_companies():
    data = request.json or {}
    query = (data.get("category") or "").strip()
    if not query:
        return jsonify({"error": "Category required"}), 400

    cat = resolve_category(query)
    if not cat:
        return jsonify({
            "error": f"Unknown category '{query}'. Try: " + ", ".join(sorted(DISCOVERY_LISTS.keys())),
            "categories": sorted(DISCOVERY_LISTS.keys()),
        }), 404

    items = DISCOVERY_LISTS[cat]
    existing = {c.get("domain") for c in load_custom_companies()}

    fresh = []
    already = []
    for name, domain in items:
        entry = {
            "name": name,
            "domain": domain,
            "website": f"https://{domain}",
            "already_added": domain in existing,
        }
        (already if entry["already_added"] else fresh).append(entry)

    # Show fresh companies first; if everything's already in the user's list,
    # fall back to showing the already-added ones with the flag so the UI
    # isn't empty.
    companies = fresh if fresh else already

    return jsonify({
        "category": cat,
        "query": query,
        "companies": companies,
        "total": len(companies),
        "fresh_count": len(fresh),
        "already_added_count": len(already),
    })


@app.route("/api/custom-companies/from-url", methods=["POST"])
def create_custom_from_url():
    """Paste a URL, save the company. Recipient discovery runs separately
    via /api/find-names so the import doesn't block on 6 network calls."""
    data = request.json or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400

    m = re.match(r"^(?:https?://)?(?:www\.)?([^/]+)", url)
    domain = m.group(1) if m else url
    domain = domain.rstrip("/").lower()
    if not domain or "." not in domain:
        return jsonify({"error": "That doesn't look like a valid URL"}), 400

    website = url if url.startswith("http") else f"https://{domain}"
    company_name = (data.get("name") or "").strip() or domain.split(".")[0].replace("-", " ").title()

    companies = load_custom_companies()
    for existing in companies:
        if existing.get("domain") == domain:
            return jsonify({"company": existing, "deduped": True})

    base_slug = slugify(company_name)
    slug = base_slug
    n = 2
    existing_slugs = {c.get("slug") for c in companies}
    while slug in existing_slugs:
        slug = f"{base_slug}-{n}"
        n += 1

    company = {
        "slug": slug,
        "name": company_name,
        "website": website,
        "domain": domain,
        "one_liner": "",
        "long_description": "",
        "tags": [],
        "industries": [],
        "logo": "",
        "yc_url": "",
        "batch": "",
        "is_hiring": False,
        "founders": [],
        "is_custom": True,
    }
    companies.append(company)
    save_custom_companies(companies)
    return jsonify({"company": company})


@app.route("/api/custom-companies/<slug>", methods=["PUT"])
def update_custom_company(slug):
    data = request.json or {}
    companies = load_custom_companies()
    idx = next((i for i, c in enumerate(companies) if c.get("slug") == slug), None)
    if idx is None:
        return jsonify({"error": "Not found"}), 404

    company = companies[idx]
    if "name" in data:
        company["name"] = (data["name"] or "").strip() or company["name"]
    if "website" in data:
        company["website"] = (data["website"] or "").strip()
        m = re.match(r"^(?:https?://)?(?:www\.)?([^/]+)", company["website"])
        company["domain"] = m.group(1) if m else company["website"]
    if "one_liner" in data:
        company["one_liner"] = (data["one_liner"] or "").strip()
    if "long_description" in data:
        company["long_description"] = (data["long_description"] or "").strip()
    if "tags" in data:
        tags_raw = data["tags"]
        if isinstance(tags_raw, str):
            company["tags"] = [t.strip() for t in tags_raw.split(",") if t.strip()]
        else:
            company["tags"] = [str(t).strip() for t in tags_raw if str(t).strip()]
    if "is_hiring" in data:
        company["is_hiring"] = bool(data["is_hiring"])
    if "founders" in data:
        founders = []
        for f in data["founders"] or []:
            fname = (f.get("name") or "").strip()
            if not fname:
                continue
            founders.append({
                "name": fname,
                "email": (f.get("email") or "").strip(),
                "title": (f.get("title") or "").strip(),
            })
        company["founders"] = founders

    companies[idx] = company
    save_custom_companies(companies)
    return jsonify(company)


@app.route("/api/custom-companies/<slug>", methods=["DELETE"])
def delete_custom_company(slug):
    companies = load_custom_companies()
    new_companies = [c for c in companies if c.get("slug") != slug]
    if len(new_companies) == len(companies):
        return jsonify({"error": "Not found"}), 404
    save_custom_companies(new_companies)
    return jsonify({"success": True})


@app.route("/api/find-names", methods=["POST"])
def find_names():
    """Scrape first names from 6 free public sources, generate one
    firstname@domain guess per person, persist to recipients[]."""
    data = request.json or {}
    slug = (data.get("slug") or "").strip()
    domain = (data.get("domain") or "").strip().lower()
    name_hint = (data.get("name") or "").strip()

    company = None
    companies = load_custom_companies()
    if slug:
        company = next((c for c in companies if c.get("slug") == slug), None)
        if not company:
            return jsonify({"error": "company not found"}), 404
        domain = company.get("domain") or domain
        name_hint = company.get("name") or name_hint

    m = re.match(r"^(?:https?://)?(?:www\.)?([^/]+)", domain)
    if m:
        domain = m.group(1)
    domain = domain.rstrip("/").lower()
    if not domain or "." not in domain:
        return jsonify({"error": "valid domain is required"}), 400

    result = name_finder.find_first_names(name_hint, domain)
    recipients = _build_recipients(domain, result["people"])

    if company is not None:
        # Persist into founders[] so the existing send/preview UI keeps working.
        company["founders"] = recipients
        company["recipients_last_run"] = int(time.time())
        company["recipients_source_counts"] = result["source_counts"]
        save_custom_companies(companies)

    return jsonify({
        "domain": domain,
        "people_count": len(result["people"]),
        "recipients_count": len(recipients),
        "recipients": recipients,
        "people": result["people"],
        "source_counts": result["source_counts"],
        "duration_ms": result["duration_ms"],
        "company_slug": (company or {}).get("slug") or "",
    })


@app.route("/api/parse-names", methods=["POST"])
def parse_names():
    """Parse a plain paste of names (one name per line).

    User curates the list (e.g. by hand-copying names off a LinkedIn or
    team page they have access to). We trust the paste, generate one
    firstname@domain guess per name, and persist to founders[] so the rest
    of the UI (preview, send) keeps working.
    """
    data = request.json or {}
    slug = (data.get("slug") or "").strip()
    domain = (data.get("domain") or "").strip().lower()
    text = data.get("text") or ""

    company = None
    companies = load_custom_companies()
    if slug:
        company = next((c for c in companies if c.get("slug") == slug), None)
        if not company:
            return jsonify({"error": "company not found"}), 404
        domain = company.get("domain") or domain

    m = re.match(r"^(?:https?://)?(?:www\.)?([^/]+)", domain)
    if m:
        domain = m.group(1)
    domain = domain.rstrip("/").lower()
    if not domain or "." not in domain:
        return jsonify({"error": "valid domain is required"}), 400

    if not text.strip():
        return jsonify({"error": "paste a name list (one name per line)"}), 400

    result = name_finder.parse_name_list_text(text)
    recipients = _build_recipients(domain, result["people"])

    if company is not None:
        company["founders"] = recipients
        company["recipients_last_run"] = int(time.time())
        company["recipients_source_counts"] = result["source_counts"]
        save_custom_companies(companies)

    return jsonify({
        "domain": domain,
        "people_count": len(result["people"]),
        "recipients_count": len(recipients),
        "recipients": recipients,
        "people": result["people"],
        "source_counts": result["source_counts"],
        "duration_ms": result["duration_ms"],
        "company_slug": (company or {}).get("slug") or "",
    })


@app.route("/api/profile", methods=["GET"])
def get_profile():
    return jsonify(load_user_profile())


@app.route("/api/profile/github", methods=["POST"])
def crawl_github_profile():
    """Crawl a GitHub user and return their projects + stack + interests.
    Does NOT persist — the client confirms / edits, then POSTs to /api/profile.

    If a GitHub OAuth token is in session, we use it to:
      - access the higher (5000/hr) rate limit
      - include the user's private repos
      - hit the API contents endpoint for private repo files
    """
    data = request.json or {}
    username = (data.get("username") or "").strip().lstrip("@")
    include_private = bool(data.get("include_private"))

    gh_session = session.get("github") or {}
    gh_token = gh_session.get("token") or None
    gh_login = gh_session.get("login") or ""

    if not username:
        # If logged in via GitHub, default to the authed user's login.
        if gh_login:
            username = gh_login
        else:
            return jsonify({"error": "username is required"}), 400
    # Allow pasting the full URL too.
    m = re.match(r"^https?://(?:www\.)?github\.com/([^/?#]+)", username)
    if m:
        username = m.group(1)

    # Only allow private-repo inclusion for the authed user themselves —
    # GitHub's /user/repos endpoint returns the bearer's repos, not the
    # arbitrary username's. If the username doesn't match login, fall back
    # to public-only.
    use_private = include_private and bool(gh_token) and (
        username.lower() == (gh_login or "").lower()
    )

    try:
        profile = github_profile.build_profile(
            username,
            token=gh_token,
            include_private=use_private,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"github fetch failed: {e}"}), 502

    out = profile.to_dict()
    out["github_authed"] = bool(gh_token)
    out["github_login"] = gh_login
    out["included_private"] = use_private
    return jsonify(out)


# ---------------------------------------------------------------------------
# GitHub OAuth: log in to read private repos and raise the rate limit.
# ---------------------------------------------------------------------------

@app.route("/auth/github/login")
def github_login():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return ("GitHub OAuth not configured. Set GITHUB_CLIENT_ID and "
                "GITHUB_CLIENT_SECRET env vars and register an OAuth app at "
                "https://github.com/settings/developers with callback URL "
                f"{url_for('github_callback', _external=True)}"), 400
    state = base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
    session["gh_oauth_state"] = state
    params = {
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": url_for("github_callback", _external=True),
        "scope": GITHUB_OAUTH_SCOPES,
        "state": state,
        "allow_signup": "false",
    }
    auth_url = "https://github.com/login/oauth/authorize?" + "&".join(
        f"{k}={quote(str(v), safe='')}" for k, v in params.items()
    )
    return redirect(auth_url)


@app.route("/auth/github/callback")
def github_callback():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return "GitHub OAuth not configured", 400
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or state != session.get("gh_oauth_state"):
        return "Invalid OAuth state", 400

    try:
        token_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": url_for("github_callback", _external=True),
                "state": state,
            },
            headers={"Accept": "application/json"},
            timeout=10,
        )
    except requests.RequestException as e:
        return f"GitHub token exchange failed: {e}", 502

    if not token_resp.ok:
        return f"GitHub token exchange returned {token_resp.status_code}", 502
    payload = token_resp.json() or {}
    token = payload.get("access_token")
    if not token:
        return f"GitHub didn't return an access token: {payload.get('error_description') or payload}", 502

    # Identify the user so we can scope private-repo access correctly.
    try:
        u = requests.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"},
            timeout=10,
        )
        login = (u.json() or {}).get("login") if u.ok else ""
    except requests.RequestException:
        login = ""

    session["github"] = {"token": token, "login": login}
    return redirect("/?github_login=1#profile")


@app.route("/auth/github/logout", methods=["POST"])
def github_logout():
    session.pop("github", None)
    return jsonify({"ok": True})


@app.route("/api/profile/github/status")
def github_auth_status():
    gh = session.get("github") or {}
    configured = bool(GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET)
    return jsonify({
        "configured": configured,
        "authed": bool(gh.get("token")),
        "login": gh.get("login") or "",
    })


@app.route("/api/profile", methods=["POST"])
def save_profile():
    """Persist the (possibly user-edited) profile dict produced by the crawler."""
    data = request.json or {}
    if not isinstance(data, dict):
        return jsonify({"error": "expected object"}), 400

    # Re-derive the natural-language summaries from whatever projects/stack the
    # user kept, so edits made in the modal flow into the email template.
    projects_in = data.get("projects") or []
    projects_objs: list = []
    for p in projects_in:
        if not isinstance(p, dict):
            continue
        projects_objs.append(github_profile.Project(
            name=str(p.get("name") or "").strip(),
            description=str(p.get("description") or "").strip(),
            url=str(p.get("url") or "").strip(),
            language=str(p.get("language") or "").strip(),
            stars=int(p.get("stars") or 0),
            topics=[str(t) for t in (p.get("topics") or []) if t],
            pushed_at=str(p.get("pushed_at") or ""),
            score=float(p.get("score") or 0.0),
        ))

    stack_in = [str(s).strip() for s in (data.get("stack") or []) if str(s).strip()]

    profile = github_profile.GithubProfile(
        username=str(data.get("username") or "").strip(),
        profile_url=str(data.get("profile_url") or "").strip(),
        projects=projects_objs,
        stack=stack_in,
        projects_summary=str(data.get("projects_summary") or "").strip()
            or github_profile.format_projects_summary(projects_objs),
        stack_summary=str(data.get("stack_summary") or "").strip()
            or github_profile.format_stack_summary(stack_in),
        fetched_at=int(data.get("fetched_at") or time.time()),
    )

    save_user_profile(profile.to_dict())
    return jsonify(profile.to_dict())


@app.route("/api/profile", methods=["DELETE"])
def clear_profile():
    if USER_PROFILE_FILE.exists():
        USER_PROFILE_FILE.unlink()
    return jsonify({"ok": True})


@app.route("/api/preview-email", methods=["POST"])
def preview_email():
    data = request.json
    template = data.get("template", DEFAULT_TEMPLATE)
    founder_name = data.get("founder_name", "")
    company_slug = data.get("company_slug", "")
    company = find_company(company_slug)
    filled = fill_template(template, founder_name, company)
    return jsonify({"preview": filled})


@app.route("/api/generate-mailto", methods=["POST"])
def generate_mailto():
    data = request.json
    template = data.get("template", DEFAULT_TEMPLATE)
    founder_name = data.get("founder_name", "")
    founder_email = data.get("founder_email", "")
    company_slug = data.get("company_slug", "")
    subject = data.get("subject", "Building with {company}")
    body_override = (data.get("body_override") or "").strip()
    company = find_company(company_slug)
    if body_override:
        body = body_override.replace("{name}", _safe_first_name(founder_name))
    else:
        body = fill_template(template, founder_name, company)
    company_name = company.get("name", "")
    subject_filled = subject.replace("{company}", company_name)
    mailto = f"mailto:{founder_email}?subject={quote(subject_filled)}&body={quote(body)}"
    return jsonify({"mailto": mailto, "body": body, "subject": subject_filled})


_SCRAPE_LOCK = threading.Lock()
_scrape_running = {"flag": False}


@app.route("/api/scrape", methods=["POST"])
def trigger_scrape():
    from scraper import scrape_all
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return jsonify({"error": "Scrape already running. Wait for it to finish."}), 409
    if _scrape_running["flag"]:
        _SCRAPE_LOCK.release()
        return jsonify({"error": "Scrape already running. Wait for it to finish."}), 409
    _scrape_running["flag"] = True
    _SCRAPE_LOCK.release()

    limit_raw = (request.json or {}).get("limit") if request.is_json else None
    try:
        limit = int(limit_raw) if limit_raw is not None else None
    except (TypeError, ValueError):
        limit = None

    def run():
        try:
            scrape_all(limit=limit)
        finally:
            _scrape_running["flag"] = False

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return jsonify({"message": "Scraping started in background. Refresh to see results."})


if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "1") == "1"
    port = int(os.environ.get("PORT", "5000"))
    app.run(debug=debug, port=port)
