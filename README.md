# yc-cold-outreach

A Flask dashboard for browsing Y Combinator companies and sending **personalized** cold emails to their founders through your own Gmail account. Personalization is automatic — the app reads your GitHub repos, infers what you've actually built, and writes the body of each email to match the company you're targeting.

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.9+-3776AB?style=for-the-badge&logo=python&logoColor=white">
  <img alt="Flask" src="https://img.shields.io/badge/Flask-3.1-000000?style=for-the-badge&logo=flask&logoColor=white">
  <img alt="Gmail API" src="https://img.shields.io/badge/Gmail_API-EA4335?style=for-the-badge&logo=gmail&logoColor=white">
  <img alt="GitHub OAuth" src="https://img.shields.io/badge/GitHub_OAuth-181717?style=for-the-badge&logo=github&logoColor=white">
  <img alt="Groq" src="https://img.shields.io/badge/Groq-LLM-F55036?style=for-the-badge">
  <img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow?style=for-the-badge">
</p>

<p align="center">
  <img alt="HTML5" src="https://img.shields.io/badge/HTML5-E34F26?style=flat&logo=html5&logoColor=white">
  <img alt="CSS3" src="https://img.shields.io/badge/CSS3-1572B6?style=flat&logo=css3&logoColor=white">
  <img alt="JavaScript" src="https://img.shields.io/badge/JavaScript-F7DF1E?style=flat&logo=javascript&logoColor=black">
  <img alt="BeautifulSoup" src="https://img.shields.io/badge/BeautifulSoup-43B02A?style=flat">
  <img alt="lxml" src="https://img.shields.io/badge/lxml-005C5C?style=flat">
  <img alt="Google API" src="https://img.shields.io/badge/Google_API_Client-4285F4?style=flat&logo=google&logoColor=white">
</p>

---

## What it does

- Browse **every public Y Combinator company** in one searchable list.
- Add your own custom targets (any company by URL).
- One-click **GitHub login** — your repos become the source of truth for what you say you've built.
- One-click **Gmail login** — outbound mail goes from your own address.
- **Recipient discovery** finds founder / leadership names from six free public sources (The Org, DuckDuckGo LinkedIn dorks, GitHub user search, Wellfound, Crunchbase, and the company's own `/team` / `/about` / `/people` pages). No paid APIs, no credit caps.
- **Template engine** with `{name} {company} {projects} {topics}` placeholders. The `{projects}` snippet is rewritten per-company using a free Groq LLM call so it stays specific.
- **Editable preview** before send, with per-company body overrides that stick.
- **Drafts and sends through Gmail** via OAuth — no SMTP credentials.

## Tech stack

| Layer | Stack |
|------|-------|
| Backend | Python 3.9+, Flask 3 |
| Frontend | Vanilla HTML / CSS / JS in a single Jinja template |
| Auth | Google OAuth 2.0 (Gmail), GitHub OAuth (read:user, repo) |
| HTML parsing | BeautifulSoup + lxml |
| LLM rewriter | Groq (free tier) — optional |
| Email validation | `email-validator`, `dnspython` (optional) |
| Storage | Plain JSON files in `data/` (no database) |

## Quickstart

```bash
git clone https://github.com/JacobisGreat/yc-cold-outreach.git
cd yc-cold-outreach

python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env                 # then fill in the OAuth IDs
cp client_secret.example.json client_secret.json   # then paste your Google creds

python app.py
```

Open <http://127.0.0.1:5000>.

> The first run downloads the YC company list to `data/companies.json` if it isn't already there. The app is otherwise stateless — everything else is generated as you click around.

## Setup — three OAuth apps

You need three credentials before the app does anything useful. All three are free.

### 1. Google / Gmail (required to send mail)

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create a new project.
2. Enable the **Gmail API**.
3. Under **APIs & Services → OAuth consent screen**, set the app to **External**, fill in the required fields, and add your own Gmail under **Test users** (so you can sign in while the app is in "Testing" mode).
4. Under **APIs & Services → Credentials**, create an **OAuth client ID** of type **Web application**.
5. Add `http://localhost:5000/auth/callback` to **Authorized redirect URIs**.
6. Download the JSON, rename it to `client_secret.json`, and drop it in the project root.

### 2. GitHub (required for repo-based personalization)

1. Open <https://github.com/settings/developers> and create a **new OAuth App**.
2. Set the Authorization callback URL to: `http://127.0.0.1:5000/auth/github/callback`.
3. Copy the **Client ID** and **Client Secret** into `.env`.

### 3. Groq (optional — for polishing the `{projects}` line)

1. Grab a free key from <https://console.groq.com/keys>.
2. Drop it into `.env` as `GROQ_API_KEY=...`.

Without a Groq key the `{projects}` text falls back to a simple summary of your top repos.

## Environment variables

| Variable | Required | What it does |
|---------|---------|--------------|
| `GITHUB_CLIENT_ID` | yes | GitHub OAuth client ID |
| `GITHUB_CLIENT_SECRET` | yes | GitHub OAuth client secret |
| `GROQ_API_KEY` | no | Enables LLM rewriting of the `{projects}` placeholder |
| `GITHUB_TOKEN` | no | Raises the unauthenticated GitHub rate limit for analysis scripts |
| `FLASK_SECRET` | no | Override the auto-generated Flask session secret |
| `FLASK_ENV` | no | Set to anything other than `development` in production (forces HTTPS for OAuth) |

## Using the app

1. **Sign in with Google** — picks the Gmail address mail will be sent from.
2. **Sign in with GitHub** — the app pulls your repos, infers your stack and project areas, and saves a tiny profile to `data/user_profile.json`.
3. **Pick a company** from the YC list, or add a custom one via URL.
4. Click **Find names** — the six free sources run in parallel and populate the recipient list.
5. Optionally **edit the preview** — anything you change is stored as a per-company override.
6. **Send.**

## Project layout

```
yc-cold-outreach/
├── app.py                   # Flask app + all routes
├── github_profile.py        # GitHub OAuth + repo analysis
├── company_intel.py         # Scrapes each company's site for {topics} hints
├── personalize.py           # Matches your repos to a target company
├── projects_polish.py       # Groq LLM rewrite of the {projects} line
├── name_finder.py           # Six-source recipient discovery
├── code_analyzer.py         # Per-repo stack/idea detection
├── idea_synth.py            # Project-summary phrasing
├── scraper.py               # Lightweight HTML scraper helpers
├── scripts/
│   ├── run_repo_analysis.py        # CLI: dump a structured GitHub profile to data/
│   └── rewrite_personalization.py  # CLI: ground the {projects} sentence against that profile
├── templates/index.html     # The whole dashboard UI
├── data/
│   └── companies.json       # YC seed list (committed)
├── requirements.txt
├── .env.example
└── client_secret.example.json
```

## Privacy and ethics

This tool sends cold email. Some ground rules built into the design:

- **Your address, your reputation.** Mail goes through your own Gmail via OAuth. The app never proxies or relays.
- **Public info only.** Recipient discovery uses public sources (company team pages, GitHub, Wellfound, Crunchbase, The Org). No purchased data brokers, no LinkedIn scraping that violates the LinkedIn ToS.
- **Single email format.** Only `firstname@domain` is generated to avoid spraying multiple guessed addresses at one person.
- **No tracking pixels.** The HTML body is whatever you typed — nothing is injected.

Please use this responsibly. Don't send to people who haven't asked. Respect unsubscribes the moment you get one. Email regulation differs by country — read up on CAN-SPAM, GDPR, and CASL before sending at any volume.

## Roadmap / ideas

- Per-batch send rate limiting.
- One-click follow-up sequence (1 follow-up, 7 days later).
- Pluggable LLM provider (OpenAI / Anthropic / local) in place of Groq.
- "Why we matched you" trace exposed in the UI.

## License

MIT — see [LICENSE](./LICENSE).

## Acknowledgements

- Y Combinator's public company list.
- The Org, Wellfound, Crunchbase, and DuckDuckGo for being scrapeable without a credit-card-gated API.
- Groq for fast, free LLM inference.
