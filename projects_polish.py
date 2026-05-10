"""
Polish the `{projects}` snippet with a free LLM (Groq) so the inline list
reads naturally. Three specific bugs we saw without polish:

  - Repo names leaking in ("a Solana app (Nova)") — the recipient has no
    idea what "Nova" is, and "Nova" collides with an unrelated public project.
  - Near-duplicate phrases stitched together ("a Solana app and a Solana app
    for sniping") — two distinct repos that share a kind read as a glitch.
  - Stack/library mentions ("built with Flask and pandas", "a NumPy
    pipeline") — the email intentionally avoids tech-stack name-dropping
    because it reads like a resume bullet, not a pitch.

The polish call is scoped to JUST this snippet, never the whole email,
because the rest of the template is hand-tuned and we don't want a model
rewriting it. The local regex stripper runs unconditionally so even when
GROQ_API_KEY is unset / the call fails, library names still get removed.
"""

from __future__ import annotations

import json
import os
import re
from typing import List, Optional

import requests


_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
_MODEL = "llama-3.1-8b-instant"
_TIMEOUT_S = 6.0


_SYSTEM = (
    "You rewrite ONE inline phrase that fills the {projects} slot in this "
    "sentence: \"I've built things like {projects}.\" Rules: "
    "(1) NEVER include repository names, codenames, or project names — describe "
    "what each thing DOES. "
    "(2) NEVER mention programming languages, frameworks, or libraries by name "
    "(no Python, JavaScript, TypeScript, React, Flask, FastAPI, Django, Express, "
    "Next.js, NumPy, pandas, PyTorch, TensorFlow, HuggingFace, etc.). Describe "
    "what the project does, not how it was built. "
    "(3) NEVER repeat the same kind back-to-back (e.g. don't say 'a Solana "
    "app and a Solana app for sniping' — combine or differentiate). "
    "(4) Output ONLY the phrase, no leading 'I've built', no trailing period, "
    "no quotes, no explanation. "
    "(5) Keep it short — at most two items, joined with 'and'. "
    "(6) Lowercase article ('a Solana sniper bot', not 'A Solana sniper bot'). "
    "(7) No em dashes. "
    "Domain words like 'Solana', 'Web3', 'AI', 'Discord', 'Telegram' ARE allowed "
    "because they describe the domain, not the implementation stack."
)


# Library / framework / language tokens we never want surfaced in the email.
# Domain words (Solana, Web3, AI, Discord, Telegram) are intentionally absent
# because they describe what the project IS, not how it's built.
_STACK_TOKENS = [
    "python", "javascript", "typescript", "node", "node.js", "nodejs",
    "react", "next.js", "nextjs", "vue", "svelte", "angular",
    "flask", "fastapi", "django", "express", "express.js",
    "numpy", "pandas", "scipy", "matplotlib",
    "pytorch", "tensorflow", "keras", "scikit-learn", "sklearn",
    "huggingface", "hugging face", "transformers",
    "rust", "go", "golang", "java", "kotlin", "swift", "ruby", "php",
    "tailwind", "bootstrap", "redux", "zustand",
    "anchor", "hardhat", "foundry", "ethers", "ethers.js", "web3.js",
    "postgres", "postgresql", "mysql", "sqlite", "mongodb", "redis",
]


def _strip_stack_mentions(phrase: str) -> str:
    """Remove library/framework/language mentions from a projects phrase.

    Handles three shapes seen in cached descriptions:
      "...for X built with Flask and pandas"   -> "...for X"
      "...for X using Flask and pandas"        -> "...for X"
      "a NumPy pipeline for X"                 -> "a pipeline for X"
    Then collapses any "a/an  for" or trailing fragments left behind.
    """
    if not phrase:
        return phrase
    s = phrase

    # Drop trailing "built with ..." / "using ..." clauses up to next item separator.
    s = re.sub(r",?\s+(?:built\s+with|using|powered\s+by)\s+[^,]+(?=,|$)", "", s, flags=re.IGNORECASE)

    # Remove standalone stack tokens (case-insensitive whole-word).
    pattern = r"\b(" + "|".join(re.escape(t) for t in _STACK_TOKENS) + r")\b"
    s = re.sub(pattern, "", s, flags=re.IGNORECASE)

    # Clean up leftover artifacts:
    #   "a   pipeline" -> "a pipeline"
    #   "a + React app" -> "a React app" handled (React stripped already)
    #   "a  +  app"     -> "a app"
    s = re.sub(r"\s*\+\s*", " ", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"\s+,", ",", s)
    s = re.sub(r",\s*,", ",", s)
    s = re.sub(r",\s*and\s*,", ", and ", s)
    s = re.sub(r"\bfull-stack\s+app\b", "app", s, flags=re.IGNORECASE)
    # "a  for X" -> "a project for X"  (we removed the noun-modifier)
    s = re.sub(r"\b(an?)\s+for\b", r"\1 project for", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip().strip(",").strip()
    # Re-grade articles after token removal: "a app" -> "an app",
    # "an Solana" -> "a Solana". Apply lowercase-only so we don't touch
    # sentence-initial "A".
    def _fix_article(m: re.Match) -> str:
        art, word = m.group(1), m.group(2)
        starts_vowel = word[:1].lower() in {"a", "e", "i", "o", "u"}
        new_art = "an" if starts_vowel else "a"
        # preserve original case of article
        if art[0].isupper():
            new_art = new_art.capitalize()
        return f"{new_art} {word}"
    s = re.sub(r"\b(a|an|A|An)\s+([A-Za-z][\w-]*)", _fix_article, s)
    return s


def _build_user_prompt(current_phrase: str, project_meta: List[dict]) -> str:
    bullets = []
    for p in project_meta[:5]:
        desc = (p.get("description") or "").strip()
        lang = (p.get("language") or "").strip()
        frameworks = ", ".join((p.get("frameworks") or [])[:3])
        topics = ", ".join((p.get("topics") or [])[:3])
        meta_bits = [b for b in [lang, frameworks, topics] if b]
        meta = f" [{' | '.join(meta_bits)}]" if meta_bits else ""
        bullets.append(f"- {desc}{meta}")
    bullets_text = "\n".join(bullets) if bullets else "(no metadata)"
    return (
        f"Current phrase (may have repo names or duplicates):\n"
        f"{current_phrase}\n\n"
        f"Underlying projects (use these to describe what they DO, never their names):\n"
        f"{bullets_text}\n\n"
        f"Rewrite the phrase."
    )


def polish_projects_phrase(
    current_phrase: str,
    matched_projects: Optional[List[dict]] = None,
) -> str:
    """Return a cleaned-up version of `current_phrase`.

    Always runs the local stack-mention stripper. Then, if GROQ_API_KEY is
    set, asks Groq to dedupe near-identical kinds and read naturally. The
    stripper runs again on the model's output as a safety net in case the
    model ignored the no-libraries rule.
    """
    phrase = _strip_stack_mentions((current_phrase or "").strip())
    if not phrase:
        return phrase

    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        return phrase

    try:
        resp = requests.post(
            _GROQ_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            data=json.dumps({
                "model": _MODEL,
                "temperature": 0.3,
                "max_tokens": 80,
                "messages": [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": _build_user_prompt(phrase, matched_projects or [])},
                ],
            }),
            timeout=_TIMEOUT_S,
        )
        if resp.status_code != 200:
            return phrase
        data = resp.json()
        polished = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        polished = polished.strip().strip('"').strip("'").rstrip(".").strip()
        if not polished:
            return phrase
        # Safety net — strip stack tokens again in case the model slipped
        # one through despite the system prompt.
        return _strip_stack_mentions(polished) or phrase
    except Exception:
        return phrase
