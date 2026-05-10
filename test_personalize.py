"""
Pure-function tests for personalize matcher (no network).
Run: python3 test_personalize.py
"""

from __future__ import annotations

import sys
import traceback
from typing import Callable, List, Tuple

import personalize as pz
import github_profile as gp


_results: List[Tuple[str, bool, str]] = []


def test(name: str) -> Callable:
    def decorate(fn: Callable) -> Callable:
        try:
            fn()
            _results.append((name, True, ""))
        except AssertionError as e:
            _results.append((name, False, f"AssertionError: {e}"))
        except Exception:
            _results.append((name, False, traceback.format_exc()))
        return fn
    return decorate


# ---------------------------------------------------------------------------
# intersect_ordered
# ---------------------------------------------------------------------------

@test("intersect: keeps user order, dedupes case-insensitively")
def _():
    out = pz.intersect_ordered(
        ["TypeScript", "Python", "Solana", "Rust"],
        ["solana", "typescript", "go"],
    )
    # User order: TypeScript appears before Solana in user list
    assert out == ["TypeScript", "Solana"], out


@test("intersect: empty when no overlap")
def _():
    assert pz.intersect_ordered(["Python"], ["Go", "Rust"]) == []


# ---------------------------------------------------------------------------
# Project matching
# ---------------------------------------------------------------------------

@test("match: project with overlapping framework wins over higher-star repo")
def _():
    profile = {
        "projects": [
            {"name": "popular", "frameworks": ["Django"], "language": "Python", "score": 100},
            {"name": "matches", "frameworks": ["Next.js", "Tailwind"], "language": "TypeScript", "score": 5},
        ],
        "stack": ["Python", "TypeScript"],
        "interests": [],
    }
    intel = {"tech_stack": ["Next.js"], "topics": []}
    matched = pz.pick_matched_projects(profile, intel, top_n=1,
                                       category_for_text=gp.categorize_text)
    assert matched[0]["name"] == "matches", matched


@test("match: falls back to score when nothing matches")
def _():
    profile = {
        "projects": [
            {"name": "a", "frameworks": ["Vue"], "language": "JavaScript", "score": 1},
            {"name": "b", "frameworks": ["Vue"], "language": "JavaScript", "score": 50},
        ],
        "stack": ["JavaScript"],
        "interests": [],
    }
    intel = {"tech_stack": ["Rust"], "topics": []}
    matched = pz.pick_matched_projects(profile, intel, top_n=1,
                                       category_for_text=gp.categorize_text)
    # Tie on match score (both zero) → highest intrinsic score wins
    assert matched[0]["name"] == "b", matched


# ---------------------------------------------------------------------------
# Stack phrase
# ---------------------------------------------------------------------------

@test("stack: shared items first, fills with user's top")
def _():
    profile = {"stack": ["TypeScript", "Python", "Solana"]}
    intel = {"tech_stack": ["Solana", "Rust"]}
    out = pz.build_stack_phrase(profile, intel, max_items=3)
    # Solana (shared) leads, then user's remaining stack
    assert out.startswith("Solana"), out
    assert "TypeScript" in out and "Python" in out


@test("stack: no overlap -> user's top stack")
def _():
    profile = {"stack": ["Python", "TypeScript"]}
    intel = {"tech_stack": ["Ruby"]}
    out = pz.build_stack_phrase(profile, intel, max_items=2)
    assert out == "Python and TypeScript", out


# ---------------------------------------------------------------------------
# Topic phrase
# ---------------------------------------------------------------------------

@test("topics: shared categories drive the phrase")
def _():
    profile = {"interests": ["Web3", "AI"]}
    intel = {"topics": ["Web3", "Fintech"], "summary": "DEX for Solana"}
    out = pz.build_topic_phrase(profile, intel)
    assert out == "Web3", out


@test("topics: company-only when no overlap")
def _():
    profile = {"interests": ["AI"]}
    intel = {"topics": ["Healthcare"], "summary": "AI scribe for clinicians"}
    out = pz.build_topic_phrase(profile, intel)
    assert out == "Healthcare", out


@test("topics: summary fallback when no categories at all")
def _():
    profile = {"interests": []}
    intel = {"topics": [], "summary": "We make pencils sharper"}
    out = pz.build_topic_phrase(profile, intel)
    assert "pencils" in out and out[0].islower(), out


@test("topics: generic fallback when nothing")
def _():
    out = pz.build_topic_phrase({"interests": []}, {"topics": [], "summary": ""})
    assert out == "what you're building"


# ---------------------------------------------------------------------------
# Full match()
# ---------------------------------------------------------------------------

@test("match: end-to-end produces all three phrases")
def _():
    profile = {
        "projects": [
            {"name": "solrun", "description": "Solana arbitrage bot",
             "frameworks": ["Anchor"], "language": "Rust", "score": 30,
             "topics": ["solana", "defi"]},
            {"name": "ai-scribe", "description": "AI meeting summarizer",
             "frameworks": ["OpenAI SDK"], "language": "Python", "score": 20,
             "topics": []},
        ],
        "stack": ["Rust", "Python", "Solana"],
        "interests": ["Web3", "AI"],
    }
    intel = {
        "name": "Acme",
        "tech_stack": ["Rust", "Anchor"],
        "topics": ["Web3"],
        "summary": "Solana DEX",
    }
    result = pz.match(profile, intel, category_for_text=gp.categorize_text)
    # Web3 project should rank first
    assert "Solana arbitrage" in result["projects"], result
    # Stack starts with Rust (shared)
    assert result["stack"].startswith("Rust"), result
    # Topic is Web3 (shared)
    assert result["topics"] == "Web3", result


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def main() -> int:
    failed = 0
    for name, ok, detail in _results:
        marker = "PASS" if ok else "FAIL"
        print(f"[{marker}] {name}")
        if not ok:
            print(detail)
            failed += 1
    print(f"\n{len(_results) - failed}/{len(_results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
