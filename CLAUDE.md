
## Required Workflow

### 1) Fetch Repositories
- Pull repositories with GitHub API using the authenticated token when available.
- Include private repos only when the authenticated GitHub user matches the requested profile.
- Ignore forks, archived repos, and near-empty repos.

### 2) Process Repositories One by One
- Iterate repositories sequentially, repo 1 to repo N.
- Do not skip directly to aggregate summaries.
- Build one complete analysis record per repo before moving to the next repo.

### 3) Deep Read Per Repository
For each repo, read all high-signal data sources available (with request/time limits):
- Repo metadata: name, topics, primary language, stars, pushed date.
- README and docs: `README*`, `docs/*`.
- Manifests/configs when present:
  - `package.json`, `pnpm-lock.yaml`, `yarn.lock`
  - `pyproject.toml`, `requirements.txt`, `Pipfile`
  - `Cargo.toml`, `go.mod`, `pom.xml`, `build.gradle*`
  - `docker-compose.yml`, `Dockerfile`, `.github/workflows/*`
- Optional source-file probing for stack hints when manifests are missing.

### 4) Derive Per-Repo Output
For every repository, produce:
- `repo_name`
- `repo_url`
- `is_private`
- `main_idea_short`: one short sentence about what the project does.
- `field`: category such as web app, AI/ML, devtools, security, fintech, blockchain, infra, automation, data, etc.
- `stack`: normalized list of languages/frameworks/tools.
- `evidence`: file-level signals used to infer stack and idea.

Do not rely only on the GitHub `description` field when README/manifests provide better data.

### 5) Export Structured Analysis
After scanning all repos, export structured data to a durable artifact (JSON), for example:
- `data/github_repo_analysis_<username>.json`

This export must include all per-repo records plus aggregate fields:
- `top_projects`
- `top_stack`
- `top_topics`

### 6) Rewrite Personalization Sentence Using AI
Use the exported analysis to rewrite this section so it is coherent and specific:
- `I've worked on things like {projects}, mostly with {stack}. I'm really interested in {topics}, which is why {company} stood out to me.`

Rewrite rules:
- Keep it short and natural.
- Ground claims in analyzed repo data.
- Mention concrete project types and realistic stack.
- Mention actual interest areas derived from repo categories.
- No em dashes.
- Avoid buzzword stuffing and repeated terms.

### 7) Quality Gates
Before finalizing the sentence:
- Ensure every mentioned project/stack/topic appears in exported analysis.
- Remove weak or generic repos from the surfaced examples.
- Prefer recency + signal quality over stars alone.
- If confidence is low, use conservative phrasing.

## Private Repo Handling
- Keep the current GitHub auth path for private repos.
- Never attempt private repo reads without valid token scope.
- Clearly mark whether each analyzed repo was private or public.

## Recipient Discovery
- Recipient lookup now lives in `name_finder.py`. Six 100% free public sources
  are used: The Org, DuckDuckGo LinkedIn dorks, GitHub user search, Wellfound,
  Crunchbase, and the company's own /team /about /people pages. No API keys,
  no credit-capped tiers (Hunter / Apollo / Snov are intentionally NOT used).
- For each detected person, only `firstname@domain` is emitted.
- The `/api/find-names` endpoint runs all six sources in parallel, dedupes
  people by (first, last) case-insensitively, and persists results into the
  company's `founders[]` field so the existing send/preview UI keeps working.

## Optional Tooling Upgrades
These repos are useful if deeper stack detection is needed:
- PyGithub (`https://github.com/PyGithub/PyGithub`) for robust authenticated GitHub API handling.
- GitHub Linguist (`https://github.com/github-linguist/linguist`) for language breakdown logic used by GitHub.
- go-enry (`https://github.com/go-enry/go-enry`) for fast language detection with Python bindings.
- specfy/stack-analyser (`https://github.com/specfy/stack-analyser`) for broad tech/dependency detection.

If adopted, keep the current authenticated private-repo flow intact.
