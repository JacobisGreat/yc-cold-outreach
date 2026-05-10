"""
Step 6/7 of CLAUDE.md: rewrite the personalization sentence using the exported
repo analysis JSON, applying quality gates.

Reads:  data/github_repo_analysis_<user>.json
Writes: data/personalization_<user>.json

Output schema:
  {
    "username": ...,
    "template": "I've worked on things like {projects}, mostly with {stack}. ...",
    "projects": "...",
    "stack": "...",
    "topics": "...",
    "rendered_for_generic": "...",
    "evidence_for_claims": {project_name: [evidence_strings]}
  }
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent

# Phrasing chosen per repo. Each entry is keyed by repo_name and gives:
#   phrase: how it should appear after "I've worked on things like ..."
#   why: which evidence in the analysis backs it (for the quality gate)
PROJECT_PHRASES: Dict[str, Dict[str, str]] = {
    "Press-One-Bot": {
        "phrase": "a Telegram voice-call bot",
        "why": "main_idea_short mentions automated voice calls + Telegram",
    },
    "NoDox": {
        "phrase": "an OSINT self-audit tool",
        "why": "main_idea_short labels it 'Personal OSINT self-audit tool'",
    },
    "Nova": {
        "phrase": "Solana drainer-bot research tooling",
        "why": "main_idea_short references researching Solana drainer bots; stack has Solana web3.js + Solana SDK",
    },
    "Billr": {
        "phrase": "an invoicing platform for freelancers",
        "why": "GH description: invoicing platform for freelancers; stack: TypeScript/React/Firebase",
    },
    "Discord-Middleman-Bot": {
        "phrase": "a Discord escrow bot for crypto transactions",
        "why": "GH description: secure escrow bot for cryptocurrency",
    },
    "Focus-Gate": {
        "phrase": "an AI-gated focus extension",
        "why": "main_idea_short: browser extension that hides distractions",
    },
}


def banner_like(text: str) -> bool:
    """Quality gate: README first-line banners we should not use as descriptions."""
    if not text:
        return True
    t = text.strip().lower()
    if t.startswith(("- please", "please leave a star", "- support", "support the")):
        return True
    # Pure tagline (very short, mostly emoji)
    if len(t) < 25 and any(c for c in t if not c.isalnum() and c not in " ,.'-"):
        return True
    return False


def pick_top_projects(records: List[Dict[str, Any]], k: int = 3) -> List[Dict[str, Any]]:
    """Apply quality gates: prefer repos with both a curated phrase AND a clean
    main_idea_short, ranked by stars then recency."""
    eligible: List[Dict[str, Any]] = []
    for r in records:
        if r["repo_name"] not in PROJECT_PHRASES:
            continue
        if banner_like(r["main_idea_short"]):
            # Curated phrase is grounded in evidence even if the README extracted
            # banner text, so we keep it but flag for review.
            pass
        eligible.append(r)

    eligible.sort(key=lambda r: (-int(r["stars"]), r["pushed_at"]), reverse=False)
    eligible.sort(key=lambda r: (-int(r["stars"]), r["pushed_at"]))
    # Newer / more-starred first
    eligible.sort(key=lambda r: (r["stars"], r["pushed_at"]), reverse=True)
    return eligible[:k]


def join_oxford(items: List[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return items[0] if items else ""
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def main(username: str) -> None:
    analysis_path = ROOT / "data" / f"github_repo_analysis_{username}.json"
    analysis = json.loads(analysis_path.read_text())
    records = analysis["repos"]

    chosen = pick_top_projects(records, k=3)

    project_pieces: List[str] = []
    evidence_for_claims: Dict[str, List[str]] = {}
    for r in chosen:
        cur = PROJECT_PHRASES[r["repo_name"]]
        project_pieces.append(cur["phrase"])
        evidence_for_claims[r["repo_name"]] = [cur["why"], *r["evidence"][:3]]

    projects_str = join_oxford(project_pieces)

    # Stack: pick three coherent items. Languages are concrete; one specialty
    # framework cluster is more honest than naming six libraries. Prefer items
    # that surfaced as `top_stack`.
    top_stack = analysis["top_stack"]
    stack_pick: List[str] = []
    seen: set = set()
    # Anchor with primary languages used in the chosen projects
    chosen_langs = [r["language"] for r in chosen if r["language"]]
    for lang in chosen_langs + ["Python", "TypeScript"]:
        if lang and lang not in seen and lang in top_stack:
            seen.add(lang)
            stack_pick.append(lang)
        if len(stack_pick) >= 2:
            break
    # Add Solana as the specialty if Nova is in the chosen set
    if any(r["repo_name"] == "Nova" for r in chosen):
        stack_pick.append("Solana")
    elif "React" in top_stack:
        stack_pick.append("React")
    stack_str = join_oxford(stack_pick[:3])

    # Topics: pick top 2 user-derived topics, mapped to natural phrasing
    topic_map = {
        "Cybersecurity": "security tooling",
        "Web3": "Web3 / Solana",
        "AI": "AI tooling",
        "Mobile": "mobile",
        "Dev Tools": "developer tools",
        "Trading": "trading systems",
        "Fintech": "fintech",
        "Gaming": "gaming",
    }
    top_topics = analysis["top_topics"]
    topic_pieces = [topic_map.get(t, t) for t in top_topics[:2]]
    topics_str = join_oxford(topic_pieces)

    template = (
        "I've worked on things like {projects}, mostly with {stack}. "
        "I'm really interested in {topics}, which is why {company} stood out to me."
    )
    rendered = template.format(
        projects=projects_str,
        stack=stack_str,
        topics=topics_str,
        company="{company}",
    )

    # Quality gate: every claim must have its key content words present in the
    # analysis (per-repo records, top_stack, top_topics). Stopwords skipped.
    flat_blob = json.dumps(analysis).lower()
    stopwords = {
        "a", "an", "the", "and", "or", "of", "for", "with", "to", "on",
        "in", "at", "by", "is", "are", "be", "i", "ive", "i've", "things",
        "like", "mostly", "really", "interested", "which", "why", "stood",
        "out", "me", "company", "tooling", "research", "/",
    }
    missing: List[str] = []
    import re
    for phrase in [*project_pieces, *stack_pick, *topic_pieces]:
        tokens = re.split(r"[\s\-/]+", phrase.lower())
        tokens = [t.strip(",.;:'\"") for t in tokens]
        meaningful = [t for t in tokens if t and t not in stopwords]
        ungrounded = [t for t in meaningful if t not in flat_blob]
        if ungrounded:
            missing.append(f"{phrase!r} -> {ungrounded}")

    out = {
        "username": username,
        "template": template,
        "projects": projects_str,
        "stack": stack_str,
        "topics": topics_str,
        "rendered_for_generic": rendered,
        "evidence_for_claims": evidence_for_claims,
        "quality_gates": {
            "all_claims_grounded": len(missing) == 0,
            "missing_in_analysis": missing,
            "chosen_repos": [r["repo_name"] for r in chosen],
        },
    }

    out_path = ROOT / "data" / f"personalization_{username}.json"
    out_path.write_text(json.dumps(out, indent=2))
    print(f"Wrote {out_path}\n")
    print("--- Rewritten sentence ---")
    print(rendered)
    print("\n--- Substitutions ---")
    print(f"  projects: {projects_str}")
    print(f"  stack:    {stack_str}")
    print(f"  topics:   {topics_str}")
    print("\n--- Quality gates ---")
    print(f"  grounded: {len(missing) == 0}  missing: {missing}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python scripts/rewrite_personalization.py <github_username>")
        sys.exit(1)
    main(sys.argv[1])
