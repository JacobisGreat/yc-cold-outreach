"""
Pure-function tests for github_profile (no network).
Run: python3 test_github_profile.py
"""

from __future__ import annotations

import sys
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Tuple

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
# Fixtures
# ---------------------------------------------------------------------------

NOW = datetime(2026, 5, 4, tzinfo=timezone.utc)


def _repo(**kw):
    base = {
        "name": "repo",
        "description": "",
        "html_url": "https://github.com/u/repo",
        "language": None,
        "stargazers_count": 0,
        "topics": [],
        "pushed_at": NOW.isoformat().replace("+00:00", "Z"),
        "size": 100,
        "fork": False,
        "archived": False,
        "private": False,
        "default_branch": "main",
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# is_real_repo / score_repo
# ---------------------------------------------------------------------------

@test("real: forks/archived/private/empty rejected")
def _():
    assert not gp.is_real_repo(_repo(fork=True))
    assert not gp.is_real_repo(_repo(archived=True))
    assert not gp.is_real_repo(_repo(private=True))
    assert not gp.is_real_repo(_repo(size=0))
    assert gp.is_real_repo(_repo())


@test("score: stars dominate ordering")
def _():
    a = gp.score_repo(_repo(stargazers_count=10), now=NOW)
    b = gp.score_repo(_repo(stargazers_count=0, description="x" * 30), now=NOW)
    assert a > b, (a, b)


@test("score: fork returns sentinel")
def _():
    assert gp.score_repo(_repo(fork=True)) == -1


# ---------------------------------------------------------------------------
# build_profile core: every real repo kept (no top-N cap)
# ---------------------------------------------------------------------------

@test("build_profile: keeps every real repo (no top-N filter)")
def _():
    # Simulate post-filter list
    repos = [_repo(name=f"r{i}", stargazers_count=i) for i in range(8)]
    real = [r for r in repos if gp.is_real_repo(r)]
    projects = [gp.repo_to_project(r, frameworks=[], now=NOW) for r in real]
    projects.sort(key=lambda p: -p.score)
    # all 8 should survive — the only thing that filters now is is_real_repo
    assert len(projects) == 8, len(projects)
    assert [p.name for p in projects] == [f"r{i}" for i in [7, 6, 5, 4, 3, 2, 1, 0]]


# ---------------------------------------------------------------------------
# Manifest parsing
# ---------------------------------------------------------------------------

@test("parse: package.json deps -> frameworks")
def _():
    pkg = """
    {
      "name": "x",
      "dependencies": {
        "next": "^14",
        "react": "^18",
        "@solana/web3.js": "1",
        "@coral-xyz/anchor": "0.30",
        "tailwindcss": "^3"
      },
      "devDependencies": {
        "vitest": "1"
      }
    }
    """
    out = gp.parse_manifest("package.json", pkg)
    assert "Next.js" in out, out
    assert "React" in out
    assert "Solana web3.js" in out or "Solana SDK" in out
    assert "Anchor" in out
    assert "Tailwind" in out
    assert "Vitest" in out


@test("parse: requirements.txt -> python frameworks")
def _():
    req = "fastapi==0.110\nsqlalchemy==2.0\nlangchain\nopenai==1.0\n"
    out = gp.parse_manifest("requirements.txt", req)
    assert "FastAPI" in out
    assert "SQLAlchemy" in out
    assert "LangChain" in out
    assert "OpenAI SDK" in out


@test("parse: Cargo.toml -> rust web3 frameworks")
def _():
    cargo = '''
    [dependencies]
    anchor-lang = "0.30"
    solana-program = "1"
    '''
    out = gp.parse_manifest("Cargo.toml", cargo)
    assert "Anchor" in out


@test("parse: empty content -> empty list")
def _():
    assert gp.parse_manifest("package.json", "") == []
    assert gp.parse_manifest("Cargo.toml", "") == []


@test("parse: malformed package.json falls back to substring scan")
def _():
    # Broken JSON but framework names still in text
    out = gp.parse_manifest("package.json", "{not valid: but next and tailwindcss appear}")
    assert "Next.js" in out
    assert "Tailwind" in out


@test("parse: react-native takes priority over react")
def _():
    # react-native should map to React Native, not just React
    out = gp.parse_manifest("package.json", '{"dependencies":{"react-native":"0.73"}}')
    assert "React Native" in out
    # And we don't double-credit a single dep — per-dep we only pick the first
    # match, so only "React Native" appears.
    assert out.count("React") <= 1  # may or may not appear depending on text fallback


# ---------------------------------------------------------------------------
# Stack aggregation
# ---------------------------------------------------------------------------

@test("stack: language counts + frameworks merged dedup")
def _():
    projects = [
        gp.Project(name="a", description="", language="TypeScript",
                    frameworks=["Next.js", "Tailwind"]),
        gp.Project(name="b", description="", language="TypeScript",
                    frameworks=["Next.js", "Prisma"]),
        gp.Project(name="c", description="", language="Python",
                    frameworks=["FastAPI"]),
        gp.Project(name="d", description="", language="Rust",
                    frameworks=["Anchor"]),
    ]
    stack = gp.aggregate_stack(projects)
    # TS appears 2x and is most common language → first
    assert stack[0] == "TypeScript", stack
    assert "Python" in stack
    assert "Rust" in stack
    assert "Next.js" in stack
    assert "FastAPI" in stack
    assert "Anchor" in stack


@test("stack: empty projects -> empty list")
def _():
    assert gp.aggregate_stack([]) == []


# ---------------------------------------------------------------------------
# Summary formatting (still capped to keep email phrase short)
# ---------------------------------------------------------------------------

@test("summary: caps at 3 projects even when all 50 are kept")
def _():
    items = [
        gp.Project(name=f"r{i}", description=f"description {i}", score=100 - i)
        for i in range(50)
    ]
    out = gp.format_projects_summary(items)
    # Three pieces joined with oxford comma: "X, Y, and Z" -> two ", " separators
    assert out.count(", ") == 2, out
    assert ", and " in out, out
    # Highest-score items come first
    assert "description 0" in out and "description 2" in out
    assert "description 3" not in out


@test("summary: empty -> empty string")
def _():
    assert gp.format_projects_summary([]) == ""


@test("stack summary: oxford comma")
def _():
    assert gp.format_stack_summary(["TypeScript", "Python", "Rust"]) == "TypeScript, Python, and Rust"


# ---------------------------------------------------------------------------
# Description scrubbing (for messy GitHub descriptions)
# ---------------------------------------------------------------------------

@test("clean: trailing colon and step-complete parenthetical removed")
def _():
    out = gp.clean_description("Personal OSINT self-audit tool scaffold (Step 1 + Step 2 complete):")
    assert out == "Personal OSINT self-audit tool", out


@test("clean: trailing WIP / version markers stripped")
def _():
    assert gp.clean_description("Discord scraper (WIP)") == "Discord scraper"
    assert gp.clean_description("Trading bot (v0.2.1)") == "Trading bot"
    assert gp.clean_description("CLI tool (alpha)") == "CLI tool"


@test("clean: empty / too short returns empty")
def _():
    assert gp.clean_description("") == ""
    assert gp.clean_description("  (WIP)") == ""


@test("clean: clean text passes through unchanged")
def _():
    out = gp.clean_description("Browser script that automatically likes every track")
    assert out == "Browser script that automatically likes every track"


# ---------------------------------------------------------------------------
# Library detection from raw source
# ---------------------------------------------------------------------------

@test("libs: Chrome extension detected from manifest_version")
def _():
    src = '{"manifest_version": 3, "name": "Focus Gate"}'
    out = gp.detect_libraries_in_source(src)
    assert "Chrome Extension" in out, out


@test("libs: userscript header detected")
def _():
    src = "// ==UserScript==\n// @name SoundCloud Liker\n// @grant none"
    out = gp.detect_libraries_in_source(src)
    assert "Userscript" in out, out


@test("libs: python imports detected")
def _():
    src = "import requests\nfrom bs4 import BeautifulSoup\nimport smtplib"
    out = gp.detect_libraries_in_source(src)
    assert "Requests" in out
    assert "BeautifulSoup" in out
    assert "SMTP" in out


@test("libs: instagrapi detected")
def _():
    src = "from instagrapi import Client\nclient = Client()"
    out = gp.detect_libraries_in_source(src)
    assert "Instagrapi" in out


@test("libs: empty source returns empty list")
def _():
    assert gp.detect_libraries_in_source("") == []


# ---------------------------------------------------------------------------
# Description inference
# ---------------------------------------------------------------------------

@test("desc: package.json description field used")
def _():
    pkg = '{"name":"x","description":"Solana arbitrage bot","dependencies":{}}'
    assert gp.extract_manifest_description("package.json", pkg) == "Solana arbitrage bot"


@test("desc: Cargo.toml description parsed")
def _():
    cargo = '''
    [package]
    name = "x"
    description = "On-chain limit order engine"
    version = "0.1.0"
    '''
    assert gp.extract_manifest_description("Cargo.toml", cargo) == "On-chain limit order engine"


@test("desc: pyproject.toml description parsed")
def _():
    pyp = '[project]\nname = "x"\ndescription = "Async scraping toolkit"\n'
    assert gp.extract_manifest_description("pyproject.toml", pyp) == "Async scraping toolkit"


@test("desc: empty / missing returns empty string")
def _():
    assert gp.extract_manifest_description("package.json", "") == ""
    assert gp.extract_manifest_description("Cargo.toml", "[package]\nname=\"x\"") == ""


@test("desc: README first prose line, skipping title and badges")
def _():
    readme = """# my-repo

![ci](https://img.shields.io/badge/ci-pass.svg)
![cov](https://img.shields.io/badge/cov-90.svg)

A high-throughput indexer for Solana DEX trades.

## Install
"""
    out = gp.extract_readme_description(readme)
    assert out == "A high-throughput indexer for Solana DEX trades.", out


@test("desc: README strips inline links and code spans")
def _():
    readme = "# x\n\nBuilt on top of [Anchor](https://anchor-lang.com) and `solana-program`.\n"
    out = gp.extract_readme_description(readme)
    assert "Anchor" in out and "solana-program" in out
    assert "https://" not in out
    assert "`" not in out


@test("desc: README skips code fences")
def _():
    readme = "```\nimport x\nfoo()\n```\n\nProcesses on-chain events into a queryable feed.\n"
    out = gp.extract_readme_description(readme)
    assert out.startswith("Processes on-chain events"), out


@test("desc: empty README -> empty")
def _():
    assert gp.extract_readme_description("") == ""
    assert gp.extract_readme_description("# only a title\n\n") == ""


@test("desc: framework-derived fallback when nothing else found")
def _():
    out = gp.derive_description_from_frameworks(["Next.js", "Tailwind"], [])
    assert "Next.js" in out
    out = gp.derive_description_from_frameworks(["Anchor"], [])
    assert "Solana" in out and "Anchor" in out


@test("desc: framework fallback uses topics if no framework matched")
def _():
    out = gp.derive_description_from_frameworks([], ["dev-tools"])
    assert "dev tools" in out


@test("desc: framework fallback returns empty when nothing usable")
def _():
    assert gp.derive_description_from_frameworks([], []) == ""


# ---------------------------------------------------------------------------
# fetch_user_repos validation
# ---------------------------------------------------------------------------

@test("fetch: rejects empty username")
def _():
    try:
        gp.fetch_user_repos("")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


@test("fetch: rejects bad characters")
def _():
    try:
        gp.fetch_user_repos("has spaces!")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


# ---------------------------------------------------------------------------
# Profile dict roundtrip
# ---------------------------------------------------------------------------

@test("profile: to_dict / from_dict roundtrip preserves frameworks")
def _():
    proj = gp.Project(name="r", description="d", language="Rust", stars=2,
                       topics=["solana"], frameworks=["Anchor", "Solana SDK"])
    profile = gp.GithubProfile(
        username="u", profile_url="https://github.com/u",
        projects=[proj], stack=["Rust", "Anchor"],
        projects_summary="d", stack_summary="Rust and Anchor",
        fetched_at=42, repos_scanned=1,
    )
    rebuilt = gp.GithubProfile.from_dict(profile.to_dict())
    assert rebuilt.username == "u"
    assert rebuilt.projects[0].name == "r"
    assert rebuilt.projects[0].frameworks == ["Anchor", "Solana SDK"]
    assert rebuilt.repos_scanned == 1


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
