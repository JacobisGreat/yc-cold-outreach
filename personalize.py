"""
Match a user's GitHub profile against a company's intel and produce the
strings that fill in `{projects}`, `{stack}`, and `{topics}` for an outreach
email.

The matcher is a small set of pure functions. Inputs:
- `profile`: a GithubProfile dict (from github_profile.GithubProfile.to_dict())
- `intel`: a CompanyIntel dict (from company_intel.CompanyIntel.to_dict())

Output:
    {
      "projects": "a Solana arbitrage bot, ...",
      "stack": "TypeScript, Python, and Solana",
      "topics": "Solana DeFi and on-chain trading",
      "matched_projects": [Project, ...],   # for UI debug / preview
      "shared_stack": ["TypeScript", ...],
      "shared_topics": ["Web3", ...],
    }
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Phrase formatting (kept local so we don't depend on github_profile internals)
# ---------------------------------------------------------------------------

def _join_oxford(items: List[str]) -> str:
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def _shorten(text: str, max_chars: int = 140) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip().rstrip("."))
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_space = cut.rfind(" ")
    if last_space > max_chars * 0.6:
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-") + "…"


def _project_phrase(p: Dict[str, Any]) -> str:
    """Return a what-it-does phrase, no framework / language noise.

    Project descriptions are stored in the form
        "a Telegram bot for phone outreach built with Flask and pandas"
    The user wants the kind + domain ("a Telegram bot for phone outreach")
    surfaced, but never the framework tail ("built with Flask and pandas")
    or language-prefixed phrasings ("a JavaScript project for ..."). When
    the description is too thin to stand on its own (e.g. just "a Solana
    app") we append the humanized repo name so the reader has a hook.
    """
    desc = (p.get("description") or "").strip()
    desc = re.sub(r"\s+built with .+$", "", desc, flags=re.IGNORECASE)
    desc = re.sub(r",?\s+full[- ]stack layout\.?$", "", desc, flags=re.IGNORECASE)
    desc = desc.rstrip(",.;: ")

    # Strip a leading "a {Language} project" framing; keep "for {domain}" if
    # present so the phrase still says what the project actually does.
    lang_prefix = re.match(r"^(?:an?|the)\s+([A-Za-z+#.]+)\s+project\b(.*)$", desc, re.IGNORECASE)
    if lang_prefix:
        rest = lang_prefix.group(2).strip()
        if rest.lower().startswith("for "):
            desc = "a project " + rest  # "a project for X automation"
        else:
            desc = ""  # "a JavaScript project" alone is useless

    if desc:
        first = desc.split()[0].lower()
        if first in {"a", "an", "the"}:
            return desc
        article = "an" if desc[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
        return f"{article} {desc}"

    # Repo name is intentionally NOT used as a fallback — the email should
    # describe what the project does, not which folder it lives in.
    return ""


# ---------------------------------------------------------------------------
# Stack/topic intersection
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9+]", "", (s or "").lower())


def intersect_ordered(user_items: List[str], company_items: List[str]) -> List[str]:
    """Items present in both lists, in user order, deduped case-insensitively."""
    company_norm = {_norm(c) for c in company_items}
    seen: set = set()
    out: List[str] = []
    for u in user_items:
        n = _norm(u)
        if n and n in company_norm and n not in seen:
            seen.add(n)
            out.append(u)
    return out


# ---------------------------------------------------------------------------
# Project matching
# ---------------------------------------------------------------------------

def project_match_score(project: Dict[str, Any], company_stack: List[str],
                         company_topics: List[str], category_for_text=None) -> float:
    """
    Score how well a single project resonates with the company. Stack matches
    weigh heavily (concrete overlap), topic matches medium, and we add a small
    nudge from the project's intrinsic score (stars/recency) so well-loved
    projects aren't drowned out by topic spam in low-quality repos.
    """
    score = 0.0

    p_stack_blob = " ".join([
        project.get("language") or "",
        " ".join(project.get("frameworks") or []),
    ]).lower()

    company_stack_norm = {_norm(s) for s in company_stack if s}
    for token in company_stack_norm:
        if token and token in _norm(p_stack_blob):
            score += 8.0

    # Topic overlap: derive project topics from its content using the same
    # categorizer the company uses (passed in to avoid an import cycle in
    # tests).
    if category_for_text:
        haystack = " ".join([
            project.get("description") or "",
            " ".join(project.get("topics") or []),
            " ".join(project.get("frameworks") or []),
            project.get("language") or "",
            project.get("name") or "",
        ])
        proj_topics = set(category_for_text(haystack))
        for ct in company_topics or []:
            if ct in proj_topics:
                score += 4.0

    score += float(project.get("score") or 0) * 0.05

    return score


def pick_matched_projects(profile: Dict[str, Any], intel: Dict[str, Any], *,
                           top_n: int = 3, category_for_text=None) -> List[Dict[str, Any]]:
    """Return the top-N projects ranked by match score, with score-tie fallback."""
    projects = list(profile.get("projects") or [])
    if not projects:
        return []
    company_stack = list(intel.get("tech_stack") or [])
    company_topics = list(intel.get("topics") or [])
    scored = [
        (project_match_score(p, company_stack, company_topics, category_for_text), p)
        for p in projects
    ]
    # Sort: matched projects first (descending match score), then untouched
    # falls back to project's own score so the best-loved projects still win.
    scored.sort(key=lambda x: (-x[0], -float(x[1].get("score") or 0)))

    # If NOTHING matched (all zero match score), fall back to top by intrinsic
    # score so we never produce an empty {projects}.
    if all(s <= 0 for s, _ in scored):
        scored.sort(key=lambda x: -float(x[1].get("score") or 0))

    return [p for _, p in scored[:top_n]]


# ---------------------------------------------------------------------------
# Topic phrase
# ---------------------------------------------------------------------------

def build_topic_phrase(profile: Dict[str, Any], intel: Dict[str, Any]) -> str:
    """
    Build the `{topics}` substitution. Priority:
    1. Categories present on BOTH user and company (most resonant).
    2. Company's primary categories (so the email at least describes them
       accurately even if user has no overlap).
    3. Company's summary phrase, lowercased and cleaned.
    4. Generic fallback.
    """
    user_topics = list(profile.get("interests") or [])
    company_topics = list(intel.get("topics") or [])

    shared = intersect_ordered(user_topics, company_topics)
    if shared:
        return _join_oxford([t for t in shared[:2]])

    if company_topics:
        return _join_oxford([t for t in company_topics[:2]])

    summary = (intel.get("summary") or "").strip().rstrip(".")
    if summary:
        # Trim to a phrase, lowercased so it reads naturally inline.
        cleaned = _shorten(summary, max_chars=80)
        return cleaned[0].lower() + cleaned[1:] if cleaned else "what you're building"

    return "what you're building"


# ---------------------------------------------------------------------------
# Stack phrase
# ---------------------------------------------------------------------------

def build_stack_phrase(profile: Dict[str, Any], intel: Dict[str, Any], *,
                        max_items: int = 4) -> str:
    """
    Pick the user's stack items to surface. Priority:
    - Stack items shared with the company come first (they should be primary).
    - Remaining slots fill with the user's top stack so the phrase always feels
      grounded in real experience.
    """
    user_stack = list(profile.get("stack") or [])
    company_stack = list(intel.get("tech_stack") or [])

    out: List[str] = []
    seen: set = set()

    for item in intersect_ordered(user_stack, company_stack):
        if _norm(item) not in seen:
            seen.add(_norm(item))
            out.append(item)
        if len(out) >= max_items:
            break

    for item in user_stack:
        if len(out) >= max_items:
            break
        if _norm(item) not in seen:
            seen.add(_norm(item))
            out.append(item)

    return _join_oxford(out)


# ---------------------------------------------------------------------------
# Projects phrase
# ---------------------------------------------------------------------------

def build_projects_phrase(matched: List[Dict[str, Any]], *, max_items: int = 2) -> str:
    """Build the inline list of project phrases, deduping near-identical ones.

    Two projects can score equally high and produce the same phrase
    (e.g. "a Solana app built with Express" and "a Solana app built with
    Express") — surfacing both reads as a copy-paste glitch. We compare on a
    normalized form (lowercased, punctuation-stripped) and skip dupes.
    """
    pieces: List[str] = []
    seen: set = set()
    for p in matched:
        phrase = _project_phrase(p)
        if not phrase:
            continue
        key = re.sub(r"[^a-z0-9]+", " ", phrase.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        pieces.append(phrase)
        if len(pieces) >= max_items:
            break
    return _join_oxford(pieces)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def match(profile: Dict[str, Any], intel: Dict[str, Any], *,
          category_for_text=None) -> Dict[str, Any]:
    # Overfetch so build_projects_phrase has alternates to fall back on if the
    # top picks produce duplicate phrases.
    matched_projects = pick_matched_projects(
        profile, intel, top_n=5, category_for_text=category_for_text,
    )
    user_stack = list(profile.get("stack") or [])
    company_stack = list(intel.get("tech_stack") or [])
    user_topics = list(profile.get("interests") or [])
    company_topics = list(intel.get("topics") or [])

    return {
        "projects": build_projects_phrase(matched_projects, max_items=2),
        "stack": build_stack_phrase(profile, intel),
        "topics": build_topic_phrase(profile, intel),
        "matched_projects": matched_projects,
        "shared_stack": intersect_ordered(user_stack, company_stack),
        "shared_topics": intersect_ordered(user_topics, company_topics),
    }
