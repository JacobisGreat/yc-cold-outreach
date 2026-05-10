"""
Repo-by-repo profile extractor (per CLAUDE.md workflow).

Walks every real repo for a GitHub user, deep-reads README/manifests/configs,
and emits a structured analysis JSON to data/github_repo_analysis_<user>.json
with per-repo records + aggregate top_projects/top_stack/top_topics.

Run: python3 scripts/run_repo_analysis.py <username>
"""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from github_profile import (  # noqa: E402
    FRAMEWORK_SIGNALS,
    LIBRARY_SIGNALS,
    MANIFEST_PATHS,
    README_PATHS,
    SOURCE_PROBE_PATHS,
    _build_session,
    _fetch_repo_file,
    categorize_text,
    clean_description,
    detect_libraries_in_source,
    extract_manifest_description,
    extract_readme_description,
    fetch_user_repos,
    is_real_repo,
    parse_manifest,
)
from idea_synth import derive_main_idea  # noqa: E402

# Subdirectories where many monorepos hide their manifests.
SUBDIR_PROBES = (
    "backend", "server", "api", "service",
    "frontend", "client", "web", "app",
)


# Categories for the `field` taxonomy required by CLAUDE.md.
# Each (substring, field) — first match wins. Substrings are checked
# (case-insensitive) against repo description + topics + frameworks +
# language + name combined.
FIELD_SIGNALS: List[tuple] = [
    ("smart contract", "blockchain"),
    ("solana", "blockchain"),
    ("anchor", "blockchain"),
    ("ethereum", "blockchain"),
    ("web3", "blockchain"),
    ("blockchain", "blockchain"),
    ("crypto", "blockchain"),
    ("trading", "fintech"),
    ("invoic", "fintech"),
    ("payment", "fintech"),
    ("escrow", "fintech"),
    ("phishing", "security"),
    ("spoof", "security"),
    ("osint", "security"),
    ("pentest", "security"),
    ("malware", "security"),
    ("openai", "AI/ML"),
    ("llm", "AI/ML"),
    ("anthropic", "AI/ML"),
    ("langchain", "AI/ML"),
    ("gpt", "AI/ML"),
    ("machine learning", "AI/ML"),
    ("pytorch", "AI/ML"),
    ("chrome extension", "browser extension"),
    ("userscript", "browser extension"),
    ("manifest_version", "browser extension"),
    ("discord bot", "automation"),
    ("telegram bot", "automation"),
    ("scraper", "automation"),
    ("scraping", "automation"),
    ("instagram", "automation"),
    ("bot", "automation"),
    ("theme", "devtools"),
    ("spicetify", "devtools"),
    ("cli", "devtools"),
    ("sdk", "devtools"),
    ("flask", "web app"),
    ("django", "web app"),
    ("next.js", "web app"),
    ("react", "web app"),
    ("express", "web app"),
    ("fastapi", "web app"),
]


def classify_field(*texts: str) -> str:
    haystack = " ".join(t for t in texts if t).lower()
    for needle, field in FIELD_SIGNALS:
        if needle in haystack:
            return field
    return "other"


def inspect_repo_deep(owner: str, repo: Dict[str, Any], session) -> Dict[str, Any]:
    """Deep inspection — returns the per-repo analysis record."""
    name = repo["name"]
    branch = repo.get("default_branch") or "HEAD"
    topics = list(repo.get("topics") or [])
    is_private = bool(repo.get("private"))

    frameworks: List[str] = []
    libs_from_source: List[str] = []
    evidence: List[str] = []
    manifest_desc = ""
    layout: List[str] = []

    # ---- Manifests at root ----
    for path in MANIFEST_PATHS:
        text = _fetch_repo_file(owner, name, branch, path, session=session,
                                authenticated=is_private)
        if not text:
            continue
        hit = parse_manifest(path, text)
        if hit:
            evidence.append(f"manifest:{path}({len(hit)} sigs)")
            frameworks.extend(hit)
        else:
            evidence.append(f"manifest:{path}")
        if not manifest_desc:
            manifest_desc = extract_manifest_description(path, text)

    # ---- Manifests in common monorepo sub-dirs ----
    for sub in SUBDIR_PROBES:
        # Cheap probe — only check the two highest-signal manifests per subdir
        for path in ("package.json", "requirements.txt", "pyproject.toml",
                     "Cargo.toml", "go.mod"):
            full = f"{sub}/{path}"
            text = _fetch_repo_file(owner, name, branch, full, session=session,
                                    authenticated=is_private)
            if not text:
                continue
            hit = parse_manifest(path, text)
            if hit:
                evidence.append(f"manifest:{full}({len(hit)} sigs)")
                frameworks.extend(hit)
            else:
                evidence.append(f"manifest:{full}")
            if not manifest_desc:
                manifest_desc = extract_manifest_description(path, text)
            if sub not in layout:
                layout.append(sub)

    # ---- Source probes ----
    source_hits = 0
    for path in SOURCE_PROBE_PATHS:
        if source_hits >= 4:
            break
        text = _fetch_repo_file(owner, name, branch, path, session=session,
                                authenticated=is_private)
        if not text:
            continue
        libs = detect_libraries_in_source(text)
        if libs:
            evidence.append(f"source:{path}({','.join(libs[:3])})")
            libs_from_source.extend(libs)
            source_hits += 1
        else:
            evidence.append(f"source:{path}")

    # ---- Topics → frameworks ----
    if topics:
        topic_text = " ".join(topics).lower()
        for needle, display in FRAMEWORK_SIGNALS:
            if needle in topic_text:
                frameworks.append(display)

    # ---- README (full text — synthesis will mine it) ----
    readme_text = ""
    readme_path_used = ""
    for path in README_PATHS:
        text = _fetch_repo_file(owner, name, branch, path, session=session,
                                authenticated=is_private)
        if not text:
            continue
        readme_text = text
        readme_path_used = path
        evidence.append(f"readme:{path}({len(text)}b)")
        break

    # ---- Compose stack ----
    stack: List[str] = []
    seen: set = set()
    primary_lang = repo.get("language") or ""
    if primary_lang:
        stack.append(primary_lang)
        seen.add(primary_lang.lower())
    for fw in list(dict.fromkeys(frameworks + libs_from_source)):
        if fw.lower() not in seen:
            seen.add(fw.lower())
            stack.append(fw)

    # ---- Compose main_idea_short via synthesis algorithm ----
    main_idea_short, idea_source = derive_main_idea(
        name=name,
        gh_description=clean_description(repo.get("description") or ""),
        readme_text=readme_text,
        manifest_description=manifest_desc,
        frameworks=stack,
        topics=topics,
        language=primary_lang,
        layout=layout,
    )
    evidence.append(f"idea_source:{idea_source}")

    # ---- Field classification ----
    field = classify_field(
        main_idea_short,
        " ".join(topics),
        " ".join(stack),
        primary_lang,
        name.replace("-", " "),
    )

    return {
        "repo_name": name,
        "repo_url": repo.get("html_url") or "",
        "is_private": is_private,
        "main_idea_short": main_idea_short,
        "field": field,
        "stack": stack,
        "evidence": evidence,
        "language": primary_lang,
        "stars": int(repo.get("stargazers_count") or 0),
        "topics": topics,
        "pushed_at": repo.get("pushed_at") or "",
        "readme_source": readme_path_used,
        "layout": layout,
        "idea_source": idea_source,
    }


def aggregate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    # top_projects: by stars then recency
    sorted_records = sorted(
        records,
        key=lambda r: (r["stars"], r["pushed_at"]),
        reverse=True,
    )
    top_projects = [
        {
            "repo_name": r["repo_name"],
            "main_idea_short": r["main_idea_short"],
            "field": r["field"],
            "url": r["repo_url"],
        }
        for r in sorted_records[:8]
    ]

    # top_stack: count language + framework occurrences across all repos
    counts: Dict[str, int] = {}
    for r in records:
        for s in r["stack"]:
            counts[s] = counts.get(s, 0) + 1
    top_stack = [n for n, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:10]]

    # top_topics: derive interest categories from each repo
    topic_counts: Dict[str, int] = {}
    for r in records:
        haystack = " ".join([
            r["main_idea_short"] or "",
            " ".join(r["topics"]),
            " ".join(r["stack"]),
            r["language"],
            r["repo_name"].replace("-", " "),
        ])
        for cat in categorize_text(haystack):
            topic_counts[cat] = topic_counts.get(cat, 0) + 1
    top_topics = [n for n, _ in sorted(topic_counts.items(), key=lambda kv: -kv[1])[:6]]

    return {
        "top_projects": top_projects,
        "top_stack": top_stack,
        "top_topics": top_topics,
    }


def main(username: str) -> None:
    session = _build_session(token=os.environ.get("GITHUB_TOKEN"))
    repos_raw = fetch_user_repos(username, session=session)
    real_repos = [r for r in repos_raw if is_real_repo(r)]
    print(f"[{username}] {len(real_repos)} real repos to inspect")

    records: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(
                inspect_repo_deep,
                r.get("owner", {}).get("login") or username,
                r,
                session,
            ): r["name"]
            for r in real_repos
        }
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                rec = fut.result()
                records.append(rec)
                print(f"  ✓ {name}: field={rec['field']} stack={rec['stack'][:4]}")
            except Exception as e:
                print(f"  ✗ {name}: {e}")

    # Stable order: by stars then name.
    records.sort(key=lambda r: (-r["stars"], r["repo_name"]))

    out = {
        "username": username,
        "profile_url": f"https://github.com/{username}",
        "repos": records,
        **aggregate(records),
    }

    out_path = ROOT / "data" / f"github_repo_analysis_{username}.json"
    out_path.write_text(json.dumps(out, indent=2))
    print(f"\nWrote {out_path}")
    print(f"top_stack: {out['top_stack']}")
    print(f"top_topics: {out['top_topics']}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python scripts/run_repo_analysis.py <github_username>")
        sys.exit(1)
    main(sys.argv[1])
