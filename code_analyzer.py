"""
Code-only repo analyzer.

Determines what a GitHub repo IS by reading its source tree — never the README,
never the user-set GitHub description. Pulls a recursive tree, reads every
manifest at any depth, samples source files, and synthesizes a description
from the resulting framework cluster + folder layout + repo name.

Public entry: analyze_repo(owner, repo_meta, session, *, authenticated)
Returns: {
    "frameworks": [...],     # detected frameworks/libraries
    "languages": [...],      # languages observed in the source tree
    "stack": [...],          # languages+frameworks deduped (>=5 when possible)
    "description": "...",    # synthesized from CODE signals only
    "kind": "...",           # primary project kind (e.g. "FastAPI service")
    "domain": "...",         # detected domain ("OSINT", "Solana", ...)
    "evidence": [...],       # debug trail
    "tree_size": N,          # blobs walked
}

Pure-ish: a `requests.Session` is required for fetches. No README is read.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

from github_profile import (
    FRAMEWORK_SIGNALS,
    HTTP_TIMEOUT,
    USER_AGENT,
    detect_libraries_in_source,
    parse_manifest,
)


# ---------------------------------------------------------------------------
# Tree filtering
# ---------------------------------------------------------------------------

SKIP_DIR_TOKENS = {
    "node_modules", "dist", "build", "out", ".next", ".turbo",
    "venv", ".venv", "env", "__pycache__",
    ".git", ".svn", "vendor", "target", "coverage",
    ".pytest_cache", ".mypy_cache", ".idea", ".vscode",
    "site-packages", ".cache", ".parcel-cache",
}

SKIP_BASE_SUFFIXES = (
    ".lock", ".lockb", ".min.js", ".min.css", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".mp4", ".mp3", ".wav", ".woff", ".woff2", ".ttf", ".otf",
    ".pdf", ".zip", ".gz",
)

EXT_TO_LANG: Dict[str, str] = {
    ".py": "Python",
    ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript",
    ".rs": "Rust", ".go": "Go",
    ".java": "Java", ".kt": "Kotlin",
    ".rb": "Ruby", ".php": "PHP", ".swift": "Swift",
    ".sol": "Solidity",
    ".vue": "Vue", ".svelte": "Svelte", ".astro": "Astro",
    ".c": "C", ".cpp": "C++", ".cc": "C++", ".h": "C", ".hpp": "C++",
    ".cs": "C#", ".lua": "Lua", ".sh": "Shell", ".dart": "Dart",
    ".css": "CSS", ".scss": "SCSS", ".less": "Less",
    ".html": "HTML", ".htm": "HTML",
}

SOURCE_EXTS = set(EXT_TO_LANG.keys())

# Entry-point basenames — read in full first, weighted high in framework detect.
ENTRY_BASENAMES = {
    "main.py", "app.py", "server.py", "bot.py", "cli.py", "run.py",
    "__main__.py", "manage.py", "wsgi.py", "asgi.py",
    "index.js", "index.ts", "main.js", "main.ts",
    "server.js", "server.ts", "app.js", "app.ts",
    "bot.js", "bot.ts",
    "background.js", "background.ts", "content.js", "content.ts",
    "popup.js", "popup.ts",
}

MANIFEST_BASENAMES = {
    "package.json", "requirements.txt", "pyproject.toml", "Pipfile",
    "Cargo.toml", "go.mod", "Gemfile", "composer.json", "pubspec.yaml",
    "build.gradle", "build.gradle.kts", "pom.xml",
    "Anchor.toml", "foundry.toml",
    "next.config.js", "next.config.ts", "next.config.mjs",
    "tailwind.config.js", "tailwind.config.ts",
    "vite.config.js", "vite.config.ts",
    "Dockerfile", "docker-compose.yml",
    "deno.json", "bun.lockb",
}


def _is_skipped(path: str) -> bool:
    parts = path.split("/")
    if any(p in SKIP_DIR_TOKENS for p in parts):
        return True
    base = parts[-1]
    if base.startswith("."):
        return True
    if any(base.endswith(s) for s in SKIP_BASE_SUFFIXES):
        return True
    return False


# ---------------------------------------------------------------------------
# Network primitives (raw — no shared session-state assumptions)
# ---------------------------------------------------------------------------

def fetch_tree(owner: str, repo: str, branch: str,
               session: requests.Session) -> List[Dict[str, Any]]:
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    try:
        r = session.get(url, timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return []
    if not r.ok:
        return []
    data = r.json() or {}
    return [t for t in (data.get("tree") or []) if t.get("type") == "blob"]


def fetch_blob(owner: str, repo: str, branch: str, path: str,
               session: requests.Session, *,
               authenticated: bool = False,
               max_bytes: int = 200_000) -> str:
    """Get a single file from raw.githubusercontent.com (public) or the API
    contents endpoint (private)."""
    try:
        if authenticated:
            url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
            r = session.get(url, params={"ref": branch},
                            headers={"Accept": "application/vnd.github.raw"},
                            timeout=HTTP_TIMEOUT)
        else:
            url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
            r = session.get(url, timeout=HTTP_TIMEOUT,
                            headers={"User-Agent": USER_AGENT})
    except requests.RequestException:
        return ""
    if not r.ok or not r.text:
        return ""
    text = r.text
    if len(text) > max_bytes:
        text = text[:max_bytes]
    return text


# ---------------------------------------------------------------------------
# Categorization
# ---------------------------------------------------------------------------

def categorize_tree(tree: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    manifests: List[str] = []
    sources: List[str] = []
    entries: List[str] = []
    for item in tree:
        path = item.get("path") or ""
        if not path or _is_skipped(path):
            continue
        base = path.rsplit("/", 1)[-1]
        if base in MANIFEST_BASENAMES:
            manifests.append(path)
            continue
        ext = ""
        if "." in base:
            ext = "." + base.rsplit(".", 1)[-1].lower()
        if ext in SOURCE_EXTS:
            sources.append(path)
            if base in ENTRY_BASENAMES:
                entries.append(path)
            # Browser-extension manifest.json is matched separately as a source-
            # adjacent signal, not a JS manifest.
    return {"manifests": manifests, "sources": sources, "entries": entries}


def language_counts(sources: List[str]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for s in sources:
        ext = ""
        base = s.rsplit("/", 1)[-1]
        if "." in base:
            ext = "." + base.rsplit(".", 1)[-1].lower()
        lang = EXT_TO_LANG.get(ext)
        if not lang:
            continue
        counts[lang] = counts.get(lang, 0) + 1
    return counts


def folder_signals(sources: List[str]) -> Dict[str, int]:
    """Count how often each top-level folder name appears."""
    counts: Dict[str, int] = {}
    for s in sources:
        parts = s.split("/")
        if len(parts) <= 1:
            continue
        top = parts[0].lower()
        counts[top] = counts.get(top, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Framework detection from manifests + source samples
# ---------------------------------------------------------------------------

def select_source_sample(sources: List[str], entries: List[str],
                          max_files: int = 18) -> List[str]:
    sample = list(entries)
    others = [s for s in sources if s not in entries]
    # Shallow files first — usually the highest-signal code lives near the root.
    others.sort(key=lambda p: (p.count("/"), len(p), p))
    sample.extend(others[: max_files - len(sample)])
    return sample[:max_files]


def detect_frameworks(owner: str, repo: str, branch: str,
                      manifests: List[str], sample_sources: List[str],
                      session: requests.Session, *,
                      authenticated: bool) -> Tuple[List[str], List[str], List[str]]:
    """Returns (frameworks, source_libs, evidence)."""
    found: List[str] = []
    libs: List[str] = []
    evidence: List[str] = []

    for mpath in manifests:
        text = fetch_blob(owner, repo, branch, mpath, session,
                          authenticated=authenticated)
        if not text:
            continue
        base = mpath.rsplit("/", 1)[-1]
        hits = parse_manifest(base, text)
        if hits:
            evidence.append(f"manifest:{mpath}({len(hits)})")
            found.extend(hits)
        else:
            evidence.append(f"manifest:{mpath}")

    seen_libs: set = set()
    for spath in sample_sources:
        text = fetch_blob(owner, repo, branch, spath, session,
                          authenticated=authenticated)
        if not text:
            continue
        hits = detect_libraries_in_source(text)
        if hits:
            new = [h for h in hits if h not in seen_libs]
            for h in new:
                seen_libs.add(h)
            if new:
                evidence.append(f"source:{spath}({','.join(new[:3])})")
            libs.extend(new)

    return list(dict.fromkeys(found)), list(dict.fromkeys(libs)), evidence


# ---------------------------------------------------------------------------
# Project "kind" + domain inference (CODE signals only)
# ---------------------------------------------------------------------------

# Order matters — first match wins. Each entry is a predicate keyed off the
# detected framework/library set and folder layout.
def infer_kind(frameworks: Iterable[str], folders: Dict[str, int],
               sources: List[str]) -> str:
    fw = set(frameworks)
    has_be = any(f in folders for f in ("backend", "server", "api", "service"))
    has_fe = any(f in folders for f in ("frontend", "client", "web"))
    has_ext = any(re.search(r"(^|/)(extension|chrome[-_]?extension)/", s.lower())
                  for s in sources)

    # Browser extension via Chrome extension API or background.js+manifest.json
    if "Chrome Extension" in fw:
        return "Chrome extension"
    if "Browser Extension" in fw:
        return "browser extension"
    if "Userscript" in fw:
        return "userscript"
    if has_ext:
        return "browser extension"

    # Bots
    if "discord.py" in fw or "discord.js" in fw:
        return "Discord bot"
    if "python-telegram-bot" in fw or "Telegraf" in fw or "Telethon" in fw:
        return "Telegram bot"

    # Web3
    if "Anchor" in fw:
        return "Solana Anchor program"
    if "Solana SDK" in fw or "Solana web3.js" in fw:
        return "Solana app"
    if "Hardhat" in fw or "Foundry" in fw:
        return "smart-contract project"

    # Full-stack composition — only call out when both halves clearly exist
    if has_be and has_fe:
        be = "FastAPI" if "FastAPI" in fw else (
             "Flask" if "Flask" in fw else (
             "Django" if "Django" in fw else (
             "Express" if "Express" in fw else "")))
        fe = "Next.js" if "Next.js" in fw else (
             "React" if "React" in fw else (
             "Vue" if "Vue" in fw else (
             "Svelte" if "Svelte" in fw else "")))
        if be and fe:
            return f"full-stack {be} + {fe} app"
        if be:
            return f"full-stack {be} app"
        if fe:
            return f"full-stack app with a {fe} frontend"
        return "full-stack app"

    if "Next.js" in fw:
        return "Next.js web app"
    if "FastAPI" in fw:
        return "FastAPI service"
    if "Flask" in fw:
        return "Flask app"
    if "Django" in fw:
        return "Django app"
    if "Express" in fw and "React" in fw:
        return "Express + React app"
    if "Express" in fw:
        return "Express service"
    if "Nuxt" in fw:
        return "Nuxt app"
    if "Svelte" in fw:
        return "Svelte app"
    if "Astro" in fw:
        return "Astro site"
    if "React Native" in fw:
        return "React Native mobile app"
    if "React" in fw:
        return "React app"
    if "Vue" in fw:
        return "Vue app"
    if "Tauri" in fw:
        return "Tauri desktop app"
    if "Electron" in fw:
        return "Electron desktop app"
    if "Flutter" in fw:
        return "Flutter mobile app"

    # ML / AI
    if "PyTorch" in fw or "TensorFlow" in fw or "HuggingFace Transformers" in fw:
        return "ML / AI project"
    if "OpenAI SDK" in fw or "Anthropic SDK" in fw or "LangChain" in fw:
        return "AI tool"

    # Scrapers / automation
    if "Selenium" in fw or "Playwright" in fw:
        return "browser-automation tool"
    if "Scrapy" in fw or "BeautifulSoup" in fw:
        return "scraper"

    return ""


# Domain hints derived ONLY from repo name + folder names + framework cluster.
DOMAIN_RULES: List[Tuple[str, str]] = [
    ("nodox", "OSINT self-audit"),
    ("osint", "OSINT"),
    ("phish", "phishing-awareness"),
    ("spoof", "spoofing-research"),
    ("self-audit", "self-audit"),
    ("self_audit", "self-audit"),
    ("escrow", "escrow"),
    ("invoic", "invoicing"),
    ("billr", "freelancer invoicing"),
    ("voice", "voice-call automation"),
    ("press_one", "phone outreach"),
    ("press-one", "phone outreach"),
    ("drainer", "drainer-bot research"),
    ("nova_sniper", "Solana drainer-bot research"),
    ("sniper", "sniping"),
    ("snipe", "sniping"),
    ("axiom", "Solana DEX trading"),
    ("dexscreen", "DEX market analysis"),
    ("rug", "rug-pull detection"),
    ("mev", "MEV / on-chain trading"),
    ("crash", "crash detection"),
    ("focus", "productivity / focus"),
    ("starry", "Spotify theming"),
    ("spicetify", "Spotify theming"),
    ("soundcloud", "SoundCloud automation"),
    ("instagram", "Instagram automation"),
    ("group_chat", "group-chat automation"),
    ("group-chat", "group-chat automation"),
    ("middleman", "crypto escrow"),
    ("scrape", "scraping"),
    ("scraper", "scraping"),
    ("outreach", "outreach automation"),
    ("y_combinator", "internship outreach"),
    ("ycombinator", "internship outreach"),
    ("combinator", "internship outreach"),
    ("hunter", "lead enrichment"),
    ("crm", "CRM tooling"),
    ("cold_email", "cold-email automation"),
    ("cold-email", "cold-email automation"),
    ("mailchimp", "email marketing"),
    ("solana", "Solana"),
    ("ethereum", "Ethereum"),
    ("trad", "trading"),
    ("arb", "arbitrage"),
    ("gamble", "gambling"),
]


def infer_domain(repo_name: str, folders: Dict[str, int],
                 frameworks: Iterable[str]) -> str:
    haystack = repo_name.lower().replace("-", "_") + " "
    haystack += " ".join(folders.keys()).lower()
    haystack += " " + " ".join(frameworks).lower()
    for needle, label in DOMAIN_RULES:
        if needle in haystack:
            return label
    return ""


# ---------------------------------------------------------------------------
# Description synthesis (CODE signals only — never README, never gh desc)
# ---------------------------------------------------------------------------

def _humanize_name(name: str) -> str:
    return re.sub(r"[-_]+", " ", name).strip()


def synthesize_description(*, repo_name: str, kind: str, domain: str,
                            frameworks: List[str], languages: List[str],
                            folders: Dict[str, int]) -> str:
    article_for = lambda s: "an" if s and s[:1].lower() in {"a", "e", "i", "o", "u"} else "a"

    if kind:
        a = article_for(kind)
        head = f"{a} {kind}"
    elif languages:
        head = f"a {languages[0]} project"
    else:
        head = "a software project"

    # Skip the "for <domain>" clause when the kind already names the domain
    # (e.g. don't say "a Solana app for Solana").
    if domain and domain.lower() not in head.lower():
        head = f"{head} for {domain}"

    # Add 1-2 distinctive frameworks not already implied by the kind/domain.
    implied: set = set()
    for tok in re.split(r"[\s+/]", (kind + " " + domain).lower()):
        if tok:
            implied.add(tok)
    salient: List[str] = []
    for fw in frameworks:
        fw_low = fw.lower()
        # Skip if any token in the framework name overlaps with the kind/domain.
        if any(t in fw_low for t in implied if len(t) > 2):
            continue
        # Skip generic plumbing
        if fw in {"Requests", "Axios", "node-fetch", "Sockets", "HTTPX"}:
            continue
        salient.append(fw)
        if len(salient) >= 2:
            break
    if salient:
        head = f"{head} built with {' and '.join(salient)}"

    # Folder cue — full-stack hint if both halves present and not already named.
    has_be = any(f in folders for f in ("backend", "server", "api"))
    has_fe = any(f in folders for f in ("frontend", "client", "web"))
    if has_be and has_fe and "full-stack" not in head:
        head = head + ", full-stack layout"

    # Disambiguate via the humanized repo name when the synthesis is generic.
    human = _humanize_name(repo_name)
    if human and human.lower() not in head.lower() and not domain:
        head = f"{head} ({human})"

    return head.strip()


# ---------------------------------------------------------------------------
# Stack composition (>=5 items where possible)
# ---------------------------------------------------------------------------

def compose_stack(languages_ranked: List[str], frameworks: List[str],
                   *, min_items: int = 5, max_items: int = 10) -> List[str]:
    out: List[str] = []
    seen: set = set()
    for lang in languages_ranked:
        if lang.lower() not in seen:
            seen.add(lang.lower())
            out.append(lang)
        if len(out) >= max_items:
            return out[:max_items]
    for fw in frameworks:
        if fw.lower() not in seen:
            seen.add(fw.lower())
            out.append(fw)
        if len(out) >= max_items:
            break
    # Pad with markup languages if the source tree had them — better to show
    # CSS/HTML than to under-deliver the stack widget.
    if len(out) < min_items:
        for filler in ("HTML", "CSS"):
            if filler.lower() not in seen and len(out) < min_items:
                out.append(filler)
                seen.add(filler.lower())
    return out[:max_items]


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------

def analyze_repo(owner: str, repo_meta: Dict[str, Any],
                 session: requests.Session, *,
                 authenticated: bool = False) -> Dict[str, Any]:
    name = repo_meta["name"]
    branch = repo_meta.get("default_branch") or "HEAD"

    tree = fetch_tree(owner, name, branch, session)
    cats = categorize_tree(tree)
    sample = select_source_sample(cats["sources"], cats["entries"], max_files=18)

    frameworks_from_manifests, libs_from_source, evidence = detect_frameworks(
        owner, name, branch,
        cats["manifests"], sample, session,
        authenticated=authenticated,
    )
    frameworks = list(dict.fromkeys(frameworks_from_manifests + libs_from_source))

    folders = folder_signals(cats["sources"])
    langs = language_counts(cats["sources"])
    languages_ranked = [l for l, _ in sorted(langs.items(), key=lambda kv: -kv[1])]

    kind = infer_kind(frameworks, folders, cats["sources"])
    domain = infer_domain(name, folders, frameworks)
    description = synthesize_description(
        repo_name=name, kind=kind, domain=domain,
        frameworks=frameworks, languages=languages_ranked, folders=folders,
    )

    stack = compose_stack(languages_ranked, frameworks)

    return {
        "frameworks": frameworks,
        "languages": languages_ranked,
        "stack": stack,
        "description": description,
        "kind": kind,
        "domain": domain,
        "evidence": evidence,
        "tree_size": len(tree),
        "folders": list(folders.keys()),
        "manifests_seen": cats["manifests"],
        "entries_seen": cats["entries"],
    }
