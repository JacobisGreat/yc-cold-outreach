"""
main_idea_short synthesis.

Given the raw signals collected per repo (README text, GitHub description,
manifest description, frameworks, topics, repo name, language, folder layout),
produce a coherent one-line description of what the project does.

The algorithm:
  1. Mine the README for the strongest prose sentence about the project.
  2. Score it against alternatives (GitHub description, manifest description).
  3. If nothing scores well enough, synthesize a description from structural
     signals: frameworks → "kind of thing", topics/keywords → domain,
     repo name → action object.

Pure functions only — no network.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

MIN_LEN = 30
MAX_LEN = 220
GOOD_SCORE = 6.0
OK_SCORE = 3.5

# Banner / fluff openings that should disqualify a sentence outright.
BANNER_PREFIXES = (
    "please",
    "support the",
    "support this",
    "leave a star",
    "if you want more",
    "follow me",
    "subscribe",
    "buy me a coffee",
    "donations",
    "disclaimer:",
    "note:",
    "warning:",
    "todo:",
    "tbd",
    "wip",
    "this repository contains",  # boilerplate filler
)

# Heuristic verb list — presence implies the sentence is *describing* what the
# project does, not a heading or bullet.
ACTION_VERBS = {
    "is", "lets", "helps", "makes", "builds", "scrapes", "detects",
    "automates", "manages", "creates", "monitors", "blocks", "spoofs",
    "mints", "trades", "syncs", "fetches", "analyzes", "audits",
    "generates", "renders", "tracks", "indexes", "parses", "stores",
    "serves", "exposes", "wraps", "connects", "matches", "validates",
    "encrypts", "signs", "signs", "broadcasts", "rotates", "scans",
    "uses", "provides", "powers", "runs", "supports", "enables",
    "transforms", "converts", "filters", "ranks", "checks", "alerts",
    "watches", "lists", "downloads", "uploads", "listens", "captures",
    "executes",
}

# Common project "kinds" we can name explicitly when synthesizing.
FRAMEWORK_KIND = {
    "Next.js": "Next.js web app",
    "React": "React app",
    "React Native": "React Native mobile app",
    "Vue": "Vue app",
    "Nuxt": "Nuxt app",
    "Svelte": "Svelte app",
    "Astro": "Astro site",
    "FastAPI": "FastAPI service",
    "Flask": "Flask app",
    "Django": "Django app",
    "Express": "Express service",
    "NestJS": "NestJS service",
    "Hono": "Hono service",
    "Anchor": "Solana Anchor program",
    "Solana web3.js": "Solana web app",
    "Solana SDK": "Solana program",
    "Hardhat": "Hardhat smart-contract project",
    "Foundry": "Foundry smart-contract project",
    "Tauri": "Tauri desktop app",
    "Electron": "Electron desktop app",
    "Flutter": "Flutter mobile app",
    "LangChain": "LangChain AI workflow",
    "OpenAI SDK": "OpenAI-powered tool",
    "Anthropic SDK": "Claude-powered tool",
    "PyTorch": "PyTorch ML project",
    "TensorFlow": "TensorFlow ML project",
    "Chrome Extension": "Chrome extension",
    "Browser Extension": "browser extension",
    "Userscript": "userscript",
    "discord.py": "Discord bot",
    "discord.js": "Discord bot",
    "python-telegram-bot": "Telegram bot",
    "Telegraf": "Telegram bot",
    "Selenium": "browser-automation tool",
    "Playwright": "browser-automation tool",
    "Scrapy": "scraper",
    "BeautifulSoup": "scraper",
}

# Domain / topic markers we can splice in. Order = display priority.
DOMAIN_MARKERS = [
    ("osint", "OSINT"),
    ("phishing", "phishing-awareness"),
    ("spoof", "email-spoofing"),
    ("self-audit", "self-audit"),
    ("self audit", "self-audit"),
    ("escrow", "escrow"),
    ("invoice", "invoicing"),
    ("invoicing", "invoicing"),
    ("trading", "trading"),
    ("arbitrage", "arbitrage"),
    ("drainer", "drainer-research"),
    ("solana", "Solana"),
    ("ethereum", "Ethereum"),
    ("crypto", "crypto"),
    ("focus", "focus"),
    ("productivity", "productivity"),
    ("voice", "voice-call"),
    ("instagram", "Instagram"),
    ("discord", "Discord"),
    ("telegram", "Telegram"),
    ("crash", "crash-detection"),
    ("spotify", "Spotify"),
    ("spicetify", "Spicetify"),
    ("soundcloud", "SoundCloud"),
    ("group chat", "group-chat"),
    ("scraper", "scraping"),
    ("scrape", "scraping"),
]


# ---------------------------------------------------------------------------
# README mining
# ---------------------------------------------------------------------------

def _cleanup_candidate(s: str) -> str:
    """Trim trailing status parentheticals and a dangling colon so a real
    description sentence isn't mistaken for a heading.

    "Personal OSINT self-audit tool scaffold (Step 1 + Step 2 complete):"
        -> "Personal OSINT self-audit tool scaffold"
    """
    if not s:
        return s
    out = s.strip()
    # Strip trailing "(... complete)", "(WIP)", "(Step N)", "(v1.2)", etc.
    status_pat = re.compile(
        r"\s*\((?:"
        r"step\s*\d+(?:\s*\+\s*step\s*\d+)*(?:\s*(?:complete|done))?"
        r"|phase\s*\d+(?:\s*(?:complete|done))?"
        r"|wip|work in progress|in progress"
        r"|alpha|beta|rc|pre[-\s]?release"
        r"|v?\d+(?:\.\d+)+(?:[a-z\-\.]\w*)?"
        r"|todo[:\s].*"
        r"|tbd|draft|experimental|deprecated|archived|paused"
        r")\)\s*[:.]?\s*$",
        re.IGNORECASE,
    )
    while True:
        m = status_pat.search(out)
        if not m:
            break
        out = out[: m.start()].rstrip()
    # Strip a single trailing colon if what precedes it is real prose
    # (i.e. the sentence is acting as a list-introducer, not a heading).
    if out.endswith(":") and len(out) > 25 and " " in out:
        out = out[:-1].rstrip()
    return out


def _strip_md(line: str) -> str:
    s = re.sub(r"`([^`]+)`", r"\1", line)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s*!\[.*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_banner(line: str) -> bool:
    low = line.lower().lstrip("- *").strip()
    return any(low.startswith(p) for p in BANNER_PREFIXES)


def _looks_like_heading(line: str) -> bool:
    if line.startswith("#"):
        return True
    # Lines ending in a colon with no other punctuation read like headings.
    return line.endswith(":") and "." not in line[:-1]


# README sections that almost never describe what the project IS.
DENY_HEADINGS = {
    "troubleshooting", "common issues", "issues", "errors", "faq",
    "license", "contributing", "changelog", "credits", "acknowledgements",
    "appendix", "notes", "todo", "roadmap", "known issues",
    "installation", "install", "setup", "running", "running locally",
    "usage", "configuration", "config", "options", "environment",
    "deployment", "deploy", "scripts", "commands", "tests",
    "folder structure", "directory structure", "structure",
    "tech stack", "stack", "requirements",
}

# README sections that are LIKELY to describe what the project IS.
GOOD_HEADINGS = {
    "about", "overview", "introduction", "intro", "description",
    "summary", "what", "what is", "what it does", "what it is",
    "features", "key features", "highlights", "background",
}


def extract_readme_paragraphs(text: str, *, cap_chars: int = 12000
                              ) -> List[Tuple[str, str, int]]:
    """Return ordered (paragraph, current_heading, paragraph_index) tuples.

    `current_heading` is the lowercased text of the most recent ## heading
    above the paragraph, or "" for paragraphs above any heading (i.e. the
    intro right under the title). `paragraph_index` is the 0-based ordinal
    among returned paragraphs.

    Skips the title, badges, code fences, blockquotes, raw HTML, image-only
    lines, and bullet lists where every bullet is a nav link.
    """
    if not text:
        return []
    text = text[:cap_chars]
    out: List[Tuple[str, str, int]] = []
    in_code = False
    buf: List[str] = []
    current_heading = ""
    title_seen = False
    pi = 0

    def flush():
        nonlocal pi
        if not buf:
            return
        joined = " ".join(buf).strip()
        if joined:
            out.append((joined, current_heading, pi))
            pi += 1
        buf.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if line.startswith("```"):
            in_code = not in_code
            flush()
            continue
        if in_code:
            continue
        if line.startswith(("![", ">", "|", "---", "===", "<!--")):
            flush()
            continue
        if line.lstrip().startswith("<") and ">" in line:
            flush()
            continue
        if line.startswith("#"):
            flush()
            heading_text = line.lstrip("# ").strip().lower().rstrip(":")
            if not title_seen:
                # First heading is the project title — skip it.
                title_seen = True
                current_heading = ""
            else:
                current_heading = heading_text
            continue
        if line.startswith(("- ", "* ", "+ ")) and line.endswith(")"):
            flush()
            continue
        buf.append(_strip_md(line))
    flush()
    return out


def _split_sentences(paragraph: str) -> List[str]:
    # Lightweight splitter — good enough for one-line README intros.
    pieces = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", paragraph.strip())
    return [p.strip() for p in pieces if p.strip()]


def _section_modifier(heading: str) -> float:
    h = (heading or "").strip().lower()
    if not h:
        return 1.5  # intro paragraph above any heading — strong default
    if h in DENY_HEADINGS:
        return -4.0
    # Sub-string match for compound headings ("Common Issues / Troubleshooting")
    for bad in DENY_HEADINGS:
        if bad in h:
            return -3.0
    if h in GOOD_HEADINGS:
        return 2.5
    for good in GOOD_HEADINGS:
        if good in h:
            return 1.5
    return 0.0


def score_sentence(sentence: str, name: str = "", *,
                   heading: str = "", position: int = 0) -> float:
    if not sentence:
        return 0.0
    s = sentence.strip()
    low = s.lower()
    if _is_banner(s):
        return -5.0
    if _looks_like_heading(s):
        return -3.0
    # All-caps warnings — never the project description.
    letters = [c for c in s if c.isalpha()]
    if letters and sum(1 for c in letters if c.isupper()) / len(letters) > 0.6:
        return -4.0
    # Code-y fragments (slashes-with-paths, equals signs, snake/camel tokens
    # adjacent to non-prose punctuation) read as technical notes, not prose.
    if re.search(r"[A-Za-z_]+=[A-Za-z0-9_]+", s) or re.search(r"/\w+/\w+", s):
        return -2.0
    # Bare key:value or path-only lines look like config notes.
    if s.count("/") >= 3 and s.count(" ") < 6:
        return -2.0
    n = len(s)
    if n < MIN_LEN:
        return 0.5
    if n > MAX_LEN:
        return 1.0
    score = 2.0
    # Section context — biggest single signal.
    score += _section_modifier(heading)
    # Position bonus — earlier paragraphs are usually the project intro.
    if position == 0:
        score += 1.5
    elif position == 1:
        score += 0.7
    elif position >= 6:
        score -= 0.8
    # Has any action verb
    words = set(re.findall(r"[a-zA-Z']+", low))
    if words & ACTION_VERBS:
        score += 1.5
    # Mentions the project (by name) — implies it's about the project itself
    if name:
        kebab_free = name.lower().replace("-", " ").replace("_", " ")
        if kebab_free.split()[0] in low:
            score += 1.0
    # Domain keywords boost
    for kw, _ in DOMAIN_MARKERS:
        if kw in low:
            score += 0.5
            break
    # Penalize emoji / decoration heavy lines
    non_alnum = sum(1 for c in s if not c.isalnum() and c not in " ,.'’:;-/()&")
    if non_alnum > 4:
        score -= 1.5
    # Prefer sentences with multiple commas/clauses (richer description)
    if s.count(",") >= 1:
        score += 0.5
    # Penalize trailing "TODO" markers
    if "todo" in low or "wip" in low:
        score -= 1.5
    return score


def best_readme_idea(readme_text: str, name: str = "") -> Tuple[str, float]:
    """Walk all README paragraph-sentences; return the best (sentence, score)."""
    best = ("", 0.0)
    for paragraph, heading, idx in extract_readme_paragraphs(readme_text):
        for sent in _split_sentences(paragraph):
            cleaned = _cleanup_candidate(sent)
            sc = score_sentence(cleaned, name=name, heading=heading, position=idx)
            if sc > best[1]:
                best = (cleaned, sc)
    return best


# ---------------------------------------------------------------------------
# Synthesis (when no source description scores well)
# ---------------------------------------------------------------------------

def _humanize_name(name: str) -> str:
    if not name:
        return ""
    s = re.sub(r"[-_]+", " ", name).strip()
    # Avoid double-articles like "a NoDox tool".
    return s


def _pick_kind(frameworks: Iterable[str]) -> Optional[str]:
    for fw in frameworks:
        if fw in FRAMEWORK_KIND:
            return FRAMEWORK_KIND[fw]
    return None


def _pick_domain(*texts: str) -> Optional[str]:
    haystack = " " + " ".join(t.lower() for t in texts if t) + " "
    for needle, label in DOMAIN_MARKERS:
        if needle in haystack:
            return label
    return None


def _has_layout_hint(layout_paths: Iterable[str]) -> str:
    paths = {p.lower() for p in layout_paths or []}
    has_be = any(p in paths for p in ("backend", "server", "api"))
    has_fe = any(p in paths for p in ("frontend", "client", "web", "app"))
    if has_be and has_fe:
        return "full-stack"
    if has_fe and not has_be:
        return "frontend"
    if has_be and not has_fe:
        return "backend"
    return ""


def synthesize_idea(*, name: str, frameworks: List[str], topics: List[str],
                    language: str, layout: List[str]) -> str:
    """Compose a short description from structural signals only."""
    kind = _pick_kind(frameworks)
    domain = _pick_domain(name, " ".join(topics or []), " ".join(frameworks or []))
    layout_hint = _has_layout_hint(layout)

    parts: List[str] = []

    if layout_hint == "full-stack" and not kind:
        parts.append("a full-stack app")
    elif kind:
        article = "an" if kind[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
        parts.append(f"{article} {kind}")
    elif language:
        parts.append(f"a {language} project")
    else:
        parts.append("a software project")

    if domain:
        parts[-1] = parts[-1] + f" for {domain}"

    # If we still have a generic phrase, splice in the humanized name as
    # context so the user can recognize it.
    human = _humanize_name(name)
    if human and human.lower() not in parts[-1].lower():
        parts.append(f"({human})")

    return " ".join(parts).strip()


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------

def derive_main_idea(*, name: str, gh_description: str, readme_text: str,
                     manifest_description: str, frameworks: List[str],
                     topics: List[str], language: str,
                     layout: Optional[List[str]] = None) -> Tuple[str, str]:
    """
    Return (main_idea_short, source_label).

    Tries, in order: best README sentence, GH description, manifest desc.
    Falls back to structural synthesis when nothing clears the score bar.
    """
    layout = layout or []

    # 1) README mining
    readme_idea, readme_score = best_readme_idea(readme_text, name=name)

    # 2) GH description scored on the same scale
    gh_score = score_sentence(gh_description or "", name=name) if gh_description else 0.0

    # 3) Manifest description
    mf_score = score_sentence(manifest_description or "", name=name) if manifest_description else 0.0

    candidates = [
        (readme_idea, readme_score, "readme"),
        (gh_description or "", gh_score, "gh_description"),
        (manifest_description or "", mf_score, "manifest"),
    ]
    candidates.sort(key=lambda c: -c[1])
    top_text, top_score, top_src = candidates[0]

    if top_score >= GOOD_SCORE and top_text:
        return _trim(top_text), top_src

    # If the top is "ok" but synthesis gives us extra structural context, we
    # prefer the longer human source unless it's clearly fluff.
    if top_score >= OK_SCORE and top_text:
        return _trim(top_text), top_src

    synth = synthesize_idea(
        name=name,
        frameworks=frameworks,
        topics=topics,
        language=language,
        layout=layout,
    )
    return synth, "synthesized"


def _trim(s: str, max_len: int = 200) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip().rstrip(":"))
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"
