"""
Pure-function tests for company_intel (no network).
Run: python3 test_company_intel.py
"""

from __future__ import annotations

import sys
import traceback
from typing import Callable, List, Tuple

import company_intel as ci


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
# URL helpers
# ---------------------------------------------------------------------------

@test("normalize_url: bare host gets https")
def _():
    assert ci.normalize_url("example.com") == "https://example.com"


@test("normalize_url: strips path/query, keeps scheme+host")
def _():
    assert ci.normalize_url("https://x.com/about?q=1") == "https://x.com"


@test("normalize_url: empty -> empty")
def _():
    assert ci.normalize_url("") == ""


@test("url_to_domain: strips www and lowercases")
def _():
    assert ci.url_to_domain("https://www.Example.COM/about") == "example.com"


# ---------------------------------------------------------------------------
# Meta summary extraction
# ---------------------------------------------------------------------------

@test("summary: og:description preferred over h1")
def _():
    html = """
    <html><head>
      <meta property="og:description" content="The fastest decentralized exchange on Solana.">
    </head><body><h1>welcome</h1></body></html>
    """
    out = ci.extract_meta_summary(html)
    assert "fastest" in out and "Solana" in out


@test("summary: falls back to h1 then p")
def _():
    html = "<html><body><h1>The Solana DEX</h1></body></html>"
    out = ci.extract_meta_summary(html)
    assert out == "The Solana DEX"


@test("summary: empty html -> empty")
def _():
    assert ci.extract_meta_summary("") == ""


# ---------------------------------------------------------------------------
# Tech-stack detection
# ---------------------------------------------------------------------------

@test("tech: Next.js detected from /_next/ assets")
def _():
    text = '<script src="/_next/static/chunks/app.js"></script> careers: rust, python'
    out = ci.detect_tech_stack(text)
    assert "Next.js" in out, out
    assert "Rust" in out, out
    assert "Python" in out, out


@test("tech: framework names from careers prose")
def _():
    text = "We use TypeScript on the frontend (Next.js) and Go for our backend services."
    out = ci.detect_tech_stack(text)
    assert "TypeScript" in out and "Next.js" in out and "Go" in out, out


@test("tech: empty input -> empty list")
def _():
    assert ci.detect_tech_stack("") == []


# ---------------------------------------------------------------------------
# Topic detection (delegates to github_profile.categorize_text)
# ---------------------------------------------------------------------------

@test("topics: Web3 from DeFi/Solana mentions")
def _():
    text = "We're building a DeFi exchange on Solana with on-chain settlement."
    out = ci.detect_topics(text)
    assert "Web3" in out, out


@test("topics: AI from LLM/agent mentions")
def _():
    text = "Our LLM agents help engineers ship faster, powered by OpenAI and embeddings."
    out = ci.detect_topics(text)
    assert "AI" in out, out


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
