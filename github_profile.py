"""
GitHub profile crawler.

Given a username, fetches every public, non-fork, non-archived repo and scrapes
each one's manifest files (package.json, requirements.txt, Cargo.toml, go.mod,
etc.) to detect frameworks and libraries. Aggregates an overall language +
framework "stack" suitable for slotting into outreach templates.

No GitHub token is required — manifest files are fetched from
`raw.githubusercontent.com`, which does not consume API quota. If `GITHUB_TOKEN`
is set, the higher API rate limit is used for the repo-list call.

Pure functions live here so they can be tested without network calls.
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import requests


HTTP_TIMEOUT = 10
USER_AGENT = "Mozilla/5.0 (compatible; OutreachBot/1.0)"
MAX_REPOS_PER_PAGE = 100
MAX_REPOS_PAGES = 5  # 500 repos cap — protects against abuse / runaway crawls
MAX_DETECT_WORKERS = 10
SUMMARY_MAX_ITEMS = 3


# ---------------------------------------------------------------------------
# Manifest paths we probe per repo (raw.githubusercontent.com — no API quota)
# ---------------------------------------------------------------------------

MANIFEST_PATHS = (
    "package.json",
    "requirements.txt",
    "pyproject.toml",
    "Pipfile",
    "Cargo.toml",
    "go.mod",
    "Gemfile",
    "composer.json",
    "pubspec.yaml",
    "build.gradle",
    "build.gradle.kts",
    "pom.xml",
    "deno.json",
    "bun.lockb",
    "Anchor.toml",
    "foundry.toml",
    "hardhat.config.js",
    "hardhat.config.ts",
    "next.config.js",
    "next.config.ts",
    "next.config.mjs",
    "tailwind.config.js",
    "tailwind.config.ts",
    "vite.config.ts",
    "vite.config.js",
    "Dockerfile",
)


# Source files we probe by raw filename for projects that don't ship a
# manifest (userscripts, browser extensions, Python scripts, demo repos).
# Bounded to keep the per-repo HTTP budget reasonable.
SOURCE_PROBE_PATHS = (
    "manifest.json",       # Chrome / Firefox extensions (separate from npm)
    "background.js",
    "content.js",
    "popup.js",
    "main.py",
    "app.py",
    "bot.py",
    "run.py",
    "cli.py",
    "scraper.py",
    "manager.py",
    "__main__.py",
    "main.js",
    "index.js",
    "bot.js",
    "script.js",
    "userscript.js",
    "script.user.js",
)


# Library / API signals detected from raw source code. (substring, display_name)
# Substring matched case-insensitively against the file content. Order matters —
# more specific first.
LIBRARY_SIGNALS: List[tuple] = [
    # ---- Browser extensions / userscripts ----
    ("manifest_version", "Chrome Extension"),
    ("chrome.runtime", "Chrome Extension"),
    ("chrome.tabs", "Chrome Extension"),
    ("chrome.storage", "Chrome Extension"),
    ("browser.runtime", "Browser Extension"),
    ("// ==userscript==", "Userscript"),
    ("@grant ", "Userscript"),
    ("gm_setvalue", "Userscript"),
    # ---- Browser automation ----
    ("from selenium", "Selenium"),
    ("import selenium", "Selenium"),
    ("playwright", "Playwright"),
    ("puppeteer", "Puppeteer"),
    # ---- Python HTTP / scraping ----
    ("import requests", "Requests"),
    ("from requests", "Requests"),
    ("import aiohttp", "aiohttp"),
    ("import httpx", "HTTPX"),
    ("from bs4", "BeautifulSoup"),
    ("beautifulsoup", "BeautifulSoup"),
    ("import scrapy", "Scrapy"),
    # ---- Social / messaging APIs ----
    ("instagrapi", "Instagrapi"),
    ("import tweepy", "Tweepy"),
    ("from tweepy", "Tweepy"),
    ("import praw", "PRAW"),
    ("discord.py", "discord.py"),
    ("import discord", "discord.py"),
    ("from discord", "discord.py"),
    ("telethon", "Telethon"),
    ("python-telegram-bot", "python-telegram-bot"),
    # ---- Email / network ----
    ("import smtplib", "SMTP"),
    ("smtplib.smtp", "SMTP"),
    ("import socket", "Sockets"),
    ("import dns", "dnspython"),
    ("dnspython", "dnspython"),
    ("import whois", "python-whois"),
    ("python-whois", "python-whois"),
    ("import shodan", "Shodan API"),
    ("nmap", "Nmap"),
    ("scapy", "Scapy"),
    # ---- AI / ML SDKs (in source) ----
    ("import openai", "OpenAI SDK"),
    ("from openai", "OpenAI SDK"),
    ("anthropic", "Anthropic SDK"),
    ("from langchain", "LangChain"),
    ("import langchain", "LangChain"),
    ("import torch", "PyTorch"),
    ("import tensorflow", "TensorFlow"),
    ("transformers", "Transformers"),
    # ---- Web3 ----
    ("from web3", "web3.py"),
    ("import web3", "web3.py"),
    ("solana.rpc", "Solana SDK"),
    ("anchorpy", "Anchor"),
    ("ethers", "ethers.js"),
    ("@solana/web3.js", "Solana web3.js"),
    # ---- JS HTTP / utility ----
    ("require('axios')", "Axios"),
    ('require("axios")', "Axios"),
    ("from 'axios'", "Axios"),
    ("require('cheerio')", "Cheerio"),
    ("require('node-fetch')", "node-fetch"),
    ("require('nodemailer')", "Nodemailer"),
    ("import nodemailer", "Nodemailer"),
    ("import express", "Express"),
    ("require('express')", "Express"),
    # ---- Crypto ----
    ("from cryptography", "cryptography"),
    ("pycryptodome", "PyCryptodome"),
    ("crypto.subtle", "WebCrypto"),
]


def detect_libraries_in_source(text: str) -> List[str]:
    """Scan a source file body for library/API signals."""
    if not text:
        return []
    haystack = text.lower()
    out: List[str] = []
    seen: set = set()
    for needle, display in LIBRARY_SIGNALS:
        if needle in haystack and display not in seen:
            seen.add(display)
            out.append(display)
    return out


# Lowercased substring → display name. Order matters: more specific matches go
# first so e.g. "react-native" wins over "react".
FRAMEWORK_SIGNALS: List[tuple] = [
    # ---- Frontend frameworks / UI ----
    ("react-native", "React Native"),
    ("next", "Next.js"),
    ("nextjs", "Next.js"),
    ("nuxt", "Nuxt"),
    ("svelte", "Svelte"),
    ("solid-js", "SolidJS"),
    ("astro", "Astro"),
    ("vue", "Vue"),
    ("react", "React"),
    ("angular", "Angular"),
    ("remix", "Remix"),
    ("tailwindcss", "Tailwind"),
    ("@radix-ui", "Radix UI"),
    ("shadcn", "shadcn/ui"),
    ("framer-motion", "Framer Motion"),
    ("chakra", "Chakra UI"),
    ("material-ui", "MUI"),
    ("@mui/", "MUI"),

    # ---- Node backend / runtimes ----
    ("express", "Express"),
    ("fastify", "Fastify"),
    ("@nestjs", "NestJS"),
    ("nest", "NestJS"),
    ("hono", "Hono"),
    ("trpc", "tRPC"),
    ("graphql", "GraphQL"),
    ("prisma", "Prisma"),
    ("drizzle", "Drizzle"),
    ("typeorm", "TypeORM"),
    ("mongoose", "Mongoose"),

    # ---- Python ----
    ("fastapi", "FastAPI"),
    ("starlette", "Starlette"),
    ("flask", "Flask"),
    ("django", "Django"),
    ("celery", "Celery"),
    ("pandas", "pandas"),
    ("numpy", "NumPy"),
    ("scipy", "SciPy"),
    ("scikit-learn", "scikit-learn"),
    ("transformers", "HuggingFace Transformers"),
    ("tensorflow", "TensorFlow"),
    ("torch", "PyTorch"),
    ("playwright", "Playwright"),
    ("selenium", "Selenium"),
    ("beautifulsoup", "BeautifulSoup"),
    ("scrapy", "Scrapy"),

    # ---- AI / LLM ----
    ("openai", "OpenAI SDK"),
    ("anthropic", "Anthropic SDK"),
    ("langchain", "LangChain"),
    ("llama-index", "LlamaIndex"),
    ("llamaindex", "LlamaIndex"),
    ("ollama", "Ollama"),

    # ---- Web3 / crypto ----
    ("@solana/web3.js", "Solana web3.js"),
    ("@solana", "Solana SDK"),
    ("@coral-xyz/anchor", "Anchor"),
    ("anchor-lang", "Anchor"),
    ("@metaplex", "Metaplex"),
    ("ethers", "ethers.js"),
    ("viem", "viem"),
    ("wagmi", "wagmi"),
    ("hardhat", "Hardhat"),
    ("foundry", "Foundry"),
    ("forge-std", "Foundry"),
    ("openzeppelin", "OpenZeppelin"),
    ("walletconnect", "WalletConnect"),
    ("rainbowkit", "RainbowKit"),

    # ---- Auth / infra ----
    ("clerk", "Clerk"),
    ("auth0", "Auth0"),
    ("nextauth", "NextAuth"),
    ("supabase", "Supabase"),
    ("firebase", "Firebase"),
    ("redis", "Redis"),
    ("postgres", "Postgres"),
    ("psycopg", "Postgres"),
    ("sqlalchemy", "SQLAlchemy"),
    ("kafka", "Kafka"),
    ("rabbitmq", "RabbitMQ"),

    # ---- Testing ----
    ("vitest", "Vitest"),
    ("jest", "Jest"),
    ("cypress", "Cypress"),
    ("pytest", "pytest"),

    # ---- Build / bundlers ----
    ("vite", "Vite"),
    ("turbo", "Turborepo"),
    ("webpack", "Webpack"),
    ("esbuild", "esbuild"),
    ("rollup", "Rollup"),

    # ---- Bots / messaging ----
    ("discord.py", "discord.py"),
    ("discord.js", "discord.js"),
    ("telegraf", "Telegraf"),
    ("python-telegram-bot", "python-telegram-bot"),
]


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------

@dataclass
class Project:
    name: str
    description: str
    url: str = ""
    language: str = ""
    stars: int = 0
    topics: List[str] = field(default_factory=list)
    pushed_at: str = ""
    score: float = 0.0
    frameworks: List[str] = field(default_factory=list)


@dataclass
class GithubProfile:
    username: str
    profile_url: str
    projects: List[Project] = field(default_factory=list)
    stack: List[str] = field(default_factory=list)
    interests: List[str] = field(default_factory=list)
    projects_summary: str = ""
    stack_summary: str = ""
    fetched_at: int = 0
    repos_scanned: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "username": self.username,
            "profile_url": self.profile_url,
            "projects": [asdict(p) for p in self.projects],
            "stack": list(self.stack),
            "interests": list(self.interests),
            "projects_summary": self.projects_summary,
            "stack_summary": self.stack_summary,
            "fetched_at": self.fetched_at,
            "repos_scanned": self.repos_scanned,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GithubProfile":
        projects = [Project(**p) for p in (data.get("projects") or [])]
        return cls(
            username=data.get("username", ""),
            profile_url=data.get("profile_url", ""),
            projects=projects,
            stack=list(data.get("stack") or []),
            interests=list(data.get("interests") or []),
            projects_summary=data.get("projects_summary", ""),
            stack_summary=data.get("stack_summary", ""),
            fetched_at=int(data.get("fetched_at") or 0),
            repos_scanned=int(data.get("repos_scanned") or 0),
        )


# ---------------------------------------------------------------------------
# Repo filtering + scoring (pure)
# ---------------------------------------------------------------------------

def is_real_repo(repo: Dict[str, Any], *, allow_private: bool = False) -> bool:
    """
    Skip noise that shouldn't show up in the profile. Forks and archived
    repos are always dropped; private repos are dropped unless the caller
    explicitly opts in (typically only after the user has authed in).
    """
    if repo.get("fork") or repo.get("archived"):
        return False
    if repo.get("private") and not allow_private:
        return False
    if int(repo.get("size") or 0) < 2:  # truly empty
        return False
    return True


def score_repo(repo: Dict[str, Any], now: Optional[datetime] = None) -> float:
    """Used only for ordering — every real repo is kept in the profile."""
    if not is_real_repo(repo):
        return -1.0

    stars = int(repo.get("stargazers_count") or 0)
    score = stars * 5.0

    description = (repo.get("description") or "").strip()
    if len(description) >= 10:
        score += 4
    topics = repo.get("topics") or []
    score += min(6, len(topics)) * 0.8

    pushed = _parse_iso(repo.get("pushed_at"))
    if pushed:
        ref = now or datetime.now(timezone.utc)
        months = max(0, (ref - pushed).days / 30.0)
        score += max(0.0, 6.0 - 0.5 * months)

    return score


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        v = value.replace("Z", "+00:00")
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def clean_description(text: str) -> str:
    """
    Strip the noise that bare GitHub descriptions tend to accumulate:
      - trailing punctuation (": " "; " "." "," "—" "-" "_")
      - trailing parenthetical status notes:
          (Step 1 + Step 2 complete) / (WIP) / (work in progress) / (v0.1) / (alpha)
          (in progress) / (todo: ...) / (Step N) / (Phase 2)
      - leading/trailing emoji-ish junk and excess whitespace
    Returns "" if nothing meaningful remains.
    """
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text).strip()

    # Drop trailing parenthetical status markers, possibly multiple.
    status_pat = re.compile(
        r"\s*\((?:"
        r"step\s*\d+(?:\s*\+\s*step\s*\d+)*(?:\s*(?:complete|done))?"
        r"|phase\s*\d+(?:\s*(?:complete|done))?"
        r"|wip"
        r"|work in progress"
        r"|in progress"
        r"|alpha|beta|rc|pre[-\s]?release"
        r"|v?\d+(?:\.\d+)+(?:[a-z\-\.]\w*)?"
        r"|todo[:\s].*"
        r"|tbd|draft|experimental|deprecated|archived|paused"
        r")\)\s*$",
        re.IGNORECASE,
    )
    while True:
        m = status_pat.search(s)
        if not m:
            break
        s = s[: m.start()].rstrip()

    # Trim trailing punctuation that often dangles after the parenthetical strip.
    s = re.sub(r"[\s\-—:;,_.]+$", "", s)

    # Drop dangling "scaffold" / "skeleton" suffixes that read like WIP markers.
    s = re.sub(r"\s+(scaffold|skeleton|template|starter)\s*$", "", s, flags=re.IGNORECASE)

    # Final tidy — collapse internal double-spacing again, return nothing if
    # the cleaned string is too short to be useful.
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) < 4:
        return ""
    return s


def repo_to_project(repo: Dict[str, Any], frameworks: Optional[List[str]] = None,
                    now: Optional[datetime] = None) -> Project:
    return Project(
        name=repo.get("name") or "",
        description=clean_description(repo.get("description") or ""),
        url=repo.get("html_url") or repo.get("url") or "",
        language=repo.get("language") or "",
        stars=int(repo.get("stargazers_count") or 0),
        topics=list(repo.get("topics") or []),
        pushed_at=repo.get("pushed_at") or "",
        score=round(score_repo(repo, now=now), 2),
        frameworks=list(frameworks or []),
    )


# ---------------------------------------------------------------------------
# Manifest parsing (pure)
# ---------------------------------------------------------------------------

def parse_manifest(path: str, content: str) -> List[str]:
    """
    Return the list of framework / library display-names detected in `content`
    based on the manifest type at `path`. Returns an empty list on parse error.
    """
    if not content:
        return []

    matches: List[str] = []

    # package.json: parse JSON for precision, then fall back to substring on
    # the raw text to catch deps that aren't in the standard fields (e.g.,
    # peerDependencies, optionalDependencies).
    if path.endswith("package.json"):
        try:
            data = json.loads(content)
            deps: Dict[str, Any] = {}
            for key in ("dependencies", "devDependencies", "peerDependencies",
                        "optionalDependencies"):
                if isinstance(data.get(key), dict):
                    deps.update(data[key])
            for dep_name in deps:
                d = dep_name.lower()
                for needle, display in FRAMEWORK_SIGNALS:
                    if needle in d:
                        matches.append(display)
                        break  # only credit one match per dep
        except (json.JSONDecodeError, AttributeError):
            pass

    # Generic substring scan (works for requirements.txt, pyproject.toml,
    # Cargo.toml, go.mod, Gemfile, etc.). Cheap and good enough — manifest
    # files are basically lists of dep names.
    text = content.lower()
    for needle, display in FRAMEWORK_SIGNALS:
        if needle in text:
            matches.append(display)

    return list(dict.fromkeys(matches))


# ---------------------------------------------------------------------------
# Interest categories (shared with company_intel for matching)
# ---------------------------------------------------------------------------

# Each (substring, category) — substring is matched (lowercase) against any of:
# repo description, repo topics, framework names, languages.
# Order matters for tie-breaking: more specific first.
INTEREST_SIGNALS: List[tuple] = [
    # Web3 / crypto
    ("solana", "Web3"),
    ("anchor", "Web3"),
    ("ethereum", "Web3"),
    ("evm", "Web3"),
    ("hardhat", "Web3"),
    ("foundry", "Web3"),
    ("smart contract", "Web3"),
    ("smart-contract", "Web3"),
    ("blockchain", "Web3"),
    ("web3", "Web3"),
    ("on-chain", "Web3"),
    ("on chain", "Web3"),
    ("defi", "Web3"),
    ("nft", "Web3"),
    ("crypto", "Web3"),
    ("dao", "Web3"),
    ("rollup", "Web3"),
    ("layer 2", "Web3"),
    ("l2", "Web3"),
    # AI / ML
    ("openai", "AI"),
    ("anthropic", "AI"),
    ("langchain", "AI"),
    ("llamaindex", "AI"),
    ("llm", "AI"),
    ("gpt", "AI"),
    ("claude", "AI"),
    ("embedding", "AI"),
    ("transformer", "AI"),
    ("agent", "AI"),
    ("pytorch", "AI"),
    ("tensorflow", "AI"),
    ("hugging face", "AI"),
    ("huggingface", "AI"),
    ("diffusion", "AI"),
    ("rag", "AI"),
    (" ai ", "AI"),
    ("artificial intelligence", "AI"),
    ("machine learning", "AI"),
    # Trading / fintech
    ("trading", "Trading"),
    ("arbitrage", "Trading"),
    ("market maker", "Trading"),
    ("market-maker", "Trading"),
    ("brokerage", "Trading"),
    ("hft", "Trading"),
    ("orderbook", "Trading"),
    ("limit order", "Trading"),
    ("payments", "Fintech"),
    ("fintech", "Fintech"),
    ("banking", "Fintech"),
    ("stablecoin", "Fintech"),
    # Cybersecurity
    ("ctf", "Cybersecurity"),
    ("infosec", "Cybersecurity"),
    ("pentest", "Cybersecurity"),
    ("malware", "Cybersecurity"),
    ("exploit", "Cybersecurity"),
    ("vulnerability", "Cybersecurity"),
    ("cybersecurity", "Cybersecurity"),
    ("cyber security", "Cybersecurity"),
    ("reverse engineer", "Cybersecurity"),
    ("osint", "Cybersecurity"),
    ("phishing", "Cybersecurity"),
    ("spoof", "Cybersecurity"),
    ("recon", "Cybersecurity"),
    ("self-audit", "Cybersecurity"),
    ("self audit", "Cybersecurity"),
    # Dev tools / infra
    ("developer tool", "Dev Tools"),
    ("devtool", "Dev Tools"),
    ("cli", "Dev Tools"),
    ("sdk", "Dev Tools"),
    ("observability", "Dev Tools"),
    ("kubernetes", "Dev Tools"),
    ("infrastructure", "Dev Tools"),
    # Robotics / hardware
    ("robotics", "Robotics"),
    ("embedded", "Robotics"),
    ("firmware", "Robotics"),
    ("iot", "Robotics"),
    ("drone", "Robotics"),
    # Gaming
    ("unity", "Gaming"),
    ("unreal", "Gaming"),
    ("godot", "Gaming"),
    ("multiplayer", "Gaming"),
    (" game ", "Gaming"),
    ("game engine", "Gaming"),
    # Healthcare / biotech
    ("healthcare", "Healthcare"),
    ("medical", "Healthcare"),
    ("clinical", "Healthcare"),
    ("biotech", "Healthcare"),
    # Mobile
    ("react-native", "Mobile"),
    ("react native", "Mobile"),
    ("flutter", "Mobile"),
    ("swiftui", "Mobile"),
    ("kotlin", "Mobile"),
    ("ios", "Mobile"),
    ("android", "Mobile"),
    # Web (broad)
    ("ecommerce", "E-commerce"),
    ("e-commerce", "E-commerce"),
    ("marketplace", "E-commerce"),
]


def categorize_text(text: str) -> List[str]:
    """Return ordered list of interest categories detected in `text`."""
    if not text:
        return []
    # Pad with spaces so word-boundary patterns like " ai " match at edges.
    haystack = " " + text.lower() + " "
    out: List[str] = []
    seen: set = set()
    for needle, cat in INTEREST_SIGNALS:
        if needle in haystack and cat not in seen:
            seen.add(cat)
            out.append(cat)
    return out


def derive_interests(projects: List["Project"]) -> List[str]:
    """
    Build the user's interest list from across their repos. Categories are
    ranked by how many repos hit each one, so the user's actual focus surfaces.
    """
    counts: Dict[str, int] = {}
    for p in projects:
        haystack_parts: List[str] = [
            p.description or "",
            " ".join(p.topics or []),
            " ".join(p.frameworks or []),
            p.language or "",
            p.name or "",
        ]
        text = " ".join(haystack_parts)
        for cat in categorize_text(text):
            counts[cat] = counts.get(cat, 0) + 1
    return [c for c, _ in sorted(counts.items(), key=lambda kv: -kv[1])]


# ---------------------------------------------------------------------------
# Description inference (pure)
# ---------------------------------------------------------------------------

README_PATHS = (
    "README.md", "readme.md", "Readme.md",
    "README.rst", "README.txt", "README",
)

_FW_PHRASES = {
    "Next.js": "a Next.js web app",
    "React": "a React app",
    "React Native": "a React Native mobile app",
    "Nuxt": "a Nuxt app",
    "Svelte": "a Svelte app",
    "Vue": "a Vue app",
    "FastAPI": "a FastAPI service",
    "Flask": "a Flask web app",
    "Django": "a Django web app",
    "Express": "an Express API",
    "NestJS": "a NestJS service",
    "Anchor": "a Solana Anchor program",
    "Solana web3.js": "a Solana web3 app",
    "Solana SDK": "a Solana program",
    "Hardhat": "a Hardhat smart-contract project",
    "Foundry": "a Foundry smart-contract project",
    "Tauri": "a Tauri desktop app",
    "Electron": "an Electron desktop app",
    "Flutter": "a Flutter mobile app",
    "LangChain": "a LangChain AI workflow",
    "OpenAI SDK": "an OpenAI-powered tool",
    "PyTorch": "a PyTorch ML project",
    "TensorFlow": "a TensorFlow ML project",
}


def extract_manifest_description(path: str, content: str) -> str:
    """Pull a description string out of a manifest file, if present."""
    if not content:
        return ""
    if path.endswith("package.json"):
        try:
            data = json.loads(content)
            d = data.get("description") if isinstance(data, dict) else None
            if isinstance(d, str):
                return d.strip()
        except (json.JSONDecodeError, AttributeError):
            pass
    # Cargo.toml / pyproject.toml / Anchor.toml all use TOML's `description = "..."`
    if path.endswith((".toml",)):
        m = re.search(r'(?mi)^\s*description\s*=\s*"([^"\n]+)"', content)
        if m:
            return m.group(1).strip()
    return ""


def extract_readme_description(content: str) -> str:
    """
    Return the first meaningful prose line of a README — skipping the title,
    badges, code fences, blockquotes, and HTML.
    """
    if not content:
        return ""
    # Cap input — README files can be huge and we only need the top.
    text = content[:8000]
    in_code = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        # Skip headings, badges, html, blockquotes, list bullets that are just
        # nav/anchor links, image-only lines.
        if line.startswith("#"):
            continue
        if line.startswith(("![", "<", ">", "|", "---", "===")):
            continue
        if line.startswith(("- [", "* [")) and line.endswith(")"):
            continue  # nav-style link list
        # Strip simple markdown emphasis and inline links so we keep the prose.
        cleaned = re.sub(r"`([^`]+)`", r"\1", line)
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
        cleaned = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", cleaned)
        cleaned = cleaned.strip()
        # Need at least a few words of actual prose.
        if len(cleaned.split()) < 3:
            continue
        # Drop trailing badges that survived stripping.
        cleaned = re.sub(r"\s*!\[.*$", "", cleaned).strip()
        return cleaned
    return ""


def derive_description_from_frameworks(frameworks: List[str], topics: List[str]) -> str:
    """Last-resort description built from the strongest detected framework."""
    for fw in frameworks or []:
        if fw in _FW_PHRASES:
            return _FW_PHRASES[fw]
    # No framework matched — fall back to topics if any look meaningful.
    for t in topics or []:
        t = t.replace("-", " ").strip()
        if t and len(t.split()) <= 3:
            return f"a {t} project"
    return ""


# ---------------------------------------------------------------------------
# Stack aggregation (pure)
# ---------------------------------------------------------------------------

def aggregate_stack(projects: Iterable[Project], limit: int = 8) -> List[str]:
    """
    Build the global "stack" by combining language frequency (one count per
    repo using `repo.language`) with framework counts from manifest scraping.
    Languages tend to be broad, frameworks are precise — we surface both.
    """
    lang_counts: Dict[str, int] = {}
    fw_counts: Dict[str, int] = {}

    for p in projects:
        if p.language:
            lang_counts[p.language] = lang_counts.get(p.language, 0) + 1
        for fw in p.frameworks or []:
            fw_counts[fw] = fw_counts.get(fw, 0) + 1

    top_langs = [n for n, _ in sorted(lang_counts.items(), key=lambda kv: -kv[1])[:5]]
    top_fws = [n for n, _ in sorted(fw_counts.items(), key=lambda kv: -kv[1])[:6]]

    out: List[str] = []
    seen: set = set()
    for name in top_langs + top_fws:
        key = name.lower()
        if key not in seen:
            seen.add(key)
            out.append(name)
    return out[:limit]


# ---------------------------------------------------------------------------
# Natural-language summaries (pure)
# ---------------------------------------------------------------------------

def format_projects_summary(projects: List[Project], max_items: int = SUMMARY_MAX_ITEMS) -> str:
    """
    Build a phrase like:
      "a Solana arbitrage bot, a Discord moderation toolkit, and an AI runner"

    Always uses the highest-scored projects so the email phrase stays short
    even when the profile contains many repos.
    """
    ordered = sorted(projects, key=lambda p: -p.score)
    pieces: List[str] = []
    for p in ordered[:max_items]:
        phrase = _project_phrase(p)
        if phrase:
            pieces.append(phrase)
    return _join_oxford(pieces)


def _project_phrase(p: Project) -> str:
    desc = _shorten(p.description)
    if desc:
        first = desc.split()[0].lower() if desc else ""
        if first in {"a", "an", "the"}:
            return desc
        # Preserve case — proper nouns ("Solana", "Discord") read awkwardly
        # forced to lowercase.
        article = "an" if desc[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
        return f"{article} {desc}"
    name = p.name.replace("-", " ").replace("_", " ")
    if p.language:
        return f"a {p.language} project ({name})"
    return f"a project called {name}"


def _shorten(text: str, max_chars: int = 90) -> str:
    text = (text or "").strip().rstrip(".")
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _join_oxford(items: List[str]) -> str:
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def format_stack_summary(stack: List[str]) -> str:
    return _join_oxford(stack[:5])


# ---------------------------------------------------------------------------
# Network: repos + manifest scraping
# ---------------------------------------------------------------------------

def fetch_user_repos(username: str, *, session: Optional[requests.Session] = None,
                     include_private: bool = False) -> List[Dict[str, Any]]:
    """
    Pull every repo for a user (paginated).

    When `include_private=True`, the call is sent to `/user/repos` (the
    authenticated endpoint) and returns the *session's* user's repos including
    private ones. The `username` is still required for validation but isn't
    used in the URL — GitHub uses the bearer token to identify the user.

    Raises ValueError on bad usernames or non-rate-limit API errors.
    """
    username = (username or "").strip()
    if not username:
        raise ValueError("username is required")
    if not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]){0,38}$", username):
        raise ValueError(f"invalid github username: {username!r}")

    s = session or _build_session()

    if include_private:
        url = "https://api.github.com/user/repos"
        params_extra = {"affiliation": "owner", "visibility": "all"}
    else:
        url = f"https://api.github.com/users/{username}/repos"
        params_extra = {"type": "owner"}

    repos: List[Dict[str, Any]] = []
    for page in range(1, MAX_REPOS_PAGES + 1):
        params = {"per_page": MAX_REPOS_PER_PAGE, "sort": "updated", "page": page}
        params.update(params_extra)
        resp = s.get(url, params=params, timeout=HTTP_TIMEOUT)
        if resp.status_code == 404:
            raise ValueError(f"github user {username!r} not found")
        if resp.status_code == 401:
            raise ValueError("github auth failed — log in again")
        if resp.status_code == 403 and "rate limit" in resp.text.lower():
            raise ValueError("github rate limit hit — log in to raise the cap")
        if not resp.ok:
            raise ValueError(f"github api error: {resp.status_code}")
        page_data = resp.json()
        if not isinstance(page_data, list):
            raise ValueError("unexpected github response shape")
        repos.extend(page_data)
        if len(page_data) < MAX_REPOS_PER_PAGE:
            break  # last page
    return repos


def _fetch_repo_file(owner: str, repo_name: str, branch: str, path: str,
                     session: Optional[requests.Session] = None,
                     authenticated: bool = False) -> str:
    """
    Fetch a single file. When authenticated, uses the GitHub API contents
    endpoint (works for private repos, respects token rate limits). Otherwise
    hits raw.githubusercontent.com (no API quota for public repos).
    """
    try:
        if authenticated and session is not None:
            api_url = f"https://api.github.com/repos/{owner}/{repo_name}/contents/{path}"
            r = session.get(api_url,
                            params={"ref": branch},
                            headers={"Accept": "application/vnd.github.raw"},
                            timeout=HTTP_TIMEOUT)
        else:
            url = f"https://raw.githubusercontent.com/{owner}/{repo_name}/{branch}/{path}"
            getter = session.get if session else requests.get
            r = getter(url, timeout=HTTP_TIMEOUT,
                       headers={"User-Agent": USER_AGENT})
    except requests.RequestException:
        return ""
    if not r.ok or not r.text:
        return ""
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "html" in ctype and "vnd.github.raw" not in ctype:
        return ""
    return r.text


def inspect_repo(owner: str, repo_name: str, default_branch: str,
                 topics: Optional[List[str]] = None,
                 session: Optional[requests.Session] = None,
                 authenticated: bool = False) -> Dict[str, Any]:
    """
    Probe manifests, source files, and README candidates for `repo_name`.
    Returns {"frameworks": [...], "inferred_description": "..."}.

    Source-file probing catches script/extension/userscript repos that ship
    no formal manifest — we scan a small set of common filenames at the root
    and look for known library imports/SDK calls.

    When `authenticated=True` and a `session` is provided, file fetches go
    through the GitHub API contents endpoint, so private repos work too.
    """
    branch = (default_branch or "HEAD").strip() or "HEAD"
    found: List[str] = []
    manifest_desc = ""

    for path in MANIFEST_PATHS:
        text = _fetch_repo_file(owner, repo_name, branch, path,
                                session=session, authenticated=authenticated)
        if not text:
            continue
        found.extend(parse_manifest(path, text))
        if not manifest_desc:
            manifest_desc = extract_manifest_description(path, text)

    # Source-file scan — caps at MAX_SOURCE_HITS positive matches so we don't
    # probe every filename for repos that already revealed their stack.
    MAX_SOURCE_HITS = 3
    source_hits = 0
    for path in SOURCE_PROBE_PATHS:
        if source_hits >= MAX_SOURCE_HITS:
            break
        text = _fetch_repo_file(owner, repo_name, branch, path,
                                session=session, authenticated=authenticated)
        if not text:
            continue
        libs = detect_libraries_in_source(text)
        if libs:
            found.extend(libs)
            source_hits += 1

    # Repo topics often name frameworks ("nextjs", "solana") — fold those in
    # for free, since they're already on the repo metadata.
    topic_text = " ".join(topics or []).lower()
    if topic_text:
        for needle, display in FRAMEWORK_SIGNALS:
            if needle in topic_text:
                found.append(display)

    frameworks = list(dict.fromkeys(found))

    # README is weaker than an explicit manifest description but stronger than
    # framework-derived prose.
    description = manifest_desc
    if not description:
        for path in README_PATHS:
            text = _fetch_repo_file(owner, repo_name, branch, path,
                                    session=session, authenticated=authenticated)
            if not text:
                continue
            description = extract_readme_description(text)
            if description:
                break

    if not description:
        description = derive_description_from_frameworks(frameworks, list(topics or []))

    return {"frameworks": frameworks, "inferred_description": description}


def _build_session(token: Optional[str] = None) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    token = token or os.environ.get("GITHUB_TOKEN")
    if token:
        s.headers["Authorization"] = f"Bearer {token}"
    return s


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------

def build_profile(username: str, *, token: Optional[str] = None,
                  include_private: bool = False) -> GithubProfile:
    """
    Fetch every real repo for `username` and analyze each one's CODE (not its
    README, not its GitHub-set description) to determine what it is.

    Each repo is analyzed via code_analyzer.analyze_repo, which walks the
    file tree, reads every manifest at any depth, samples source files, and
    synthesizes the description from framework cluster + folder layout +
    repo name.
    """
    # Local import to avoid an import cycle (code_analyzer imports from us).
    from code_analyzer import analyze_repo

    session = _build_session(token=token)
    authenticated = bool(token)

    repos_raw = fetch_user_repos(
        username,
        session=session,
        include_private=authenticated and include_private,
    )
    allow_private = authenticated and include_private
    real_repos = [r for r in repos_raw if is_real_repo(r, allow_private=allow_private)]

    now = datetime.now(timezone.utc)

    analyzed: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=MAX_DETECT_WORKERS) as pool:
        futures = {
            pool.submit(
                analyze_repo,
                r.get("owner", {}).get("login") or username,
                r,
                session,
                authenticated=authenticated and bool(r.get("private")),
            ): r["name"]
            for r in real_repos
        }
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                analyzed[name] = fut.result()
            except Exception as e:
                analyzed[name] = {
                    "frameworks": [], "stack": [], "description": "",
                    "evidence": [f"error:{e}"], "languages": [],
                }

    projects: List[Project] = []
    for r in real_repos:
        info = analyzed.get(r["name"], {})
        # Build the Project with code-derived description and framework list —
        # we deliberately ignore both the README and the GitHub description.
        proj = repo_to_project(r, frameworks=info.get("frameworks") or [], now=now)
        proj.description = info.get("description") or ""
        # Promote the analyzer's full stack (languages + frameworks, >=5 items)
        # onto the Project so the per-repo widget reflects what we found.
        proj.frameworks = list(info.get("stack") or info.get("frameworks") or [])
        projects.append(proj)
    projects.sort(key=lambda p: -p.score)

    stack = aggregate_stack(projects)
    interests = derive_interests(projects)
    return GithubProfile(
        username=username,
        profile_url=f"https://github.com/{username}",
        projects=projects,
        stack=stack,
        interests=interests,
        projects_summary=format_projects_summary(projects),
        stack_summary=format_stack_summary(stack),
        fetched_at=int(time.time()),
        repos_scanned=len(real_repos),
    )
