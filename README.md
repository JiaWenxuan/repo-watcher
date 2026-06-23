# repo-watcher

A [Claude Code](https://claude.com/claude-code) **skill** that fetches a public
GitHub.com repository's commit activity within a time window and renders a
structured Markdown digest — organized by commit type, with features first.
Built for periodic invocation (daily/weekly progress reports).

## What it does

- Fetches commits via the GitHub REST API using **Python standard library only**
  — no `gh` CLI, no `jq`, no `pip install`.
- Parses each commit subject as a **conventional commit**
  (`[scope] type: subject (#PR)`), extracting type, subsystem scope, PR number,
  and any `BREAKING` marker.
- Groups output by type (`Breaking → Features → Fixes → Other`), clustering by
  subsystem and collapsing low-signal commits so features stand out.
- Works unauthenticated for public repos (60 req/hr); set `GITHUB_TOKEN` to
  raise the limit to 5000/hr.

## Usage

```bash
# Last 7 days, grouped by type (features first)
python3 scripts/fetch_commits.py volcengine/verl --days 7

# Show a short PR-description snippet under each feature / breaking change
python3 scripts/fetch_commits.py volcengine/verl --days 7 --body-lines 2

# Only features and fixes, fully expanded
python3 scripts/fetch_commits.py volcengine/verl --days 7 --types feat,fix

# Other layouts: by subsystem, or chronological
python3 scripts/fetch_commits.py volcengine/verl --days 7 --group-by scope
python3 scripts/fetch_commits.py volcengine/verl --days 7 --group-by date

# Explicit date range (--until is inclusive of the whole named day)
python3 scripts/fetch_commits.py octocat/Hello-World --since 2026-06-01 --until 2026-06-15

# JSON output for pipelines; save to a file
python3 scripts/fetch_commits.py octocat/Hello-World --days 7 --format json --output digest.json
```

Run `python3 scripts/fetch_commits.py --help` for the full interface.

## Layout

```
repo-watcher/
├── SKILL.md                 Skill manifest: trigger phrases + usage guide
├── scripts/
│   ├── gh_common.py         Shared layer: HTTP, auth, pagination, time-window,
│   │                        error handling (reusable extension seam)
│   └── fetch_commits.py     Commit fetcher: parse, classify, render (md/json)
└── references/
    └── github-api.md        GitHub API quick-reference + future endpoints
```

## Exit codes

| Exit | Meaning |
|------|---------|
| 0 | Success (including an empty window) |
| 2 | Bad arguments / unparsable repo / `since > until` |
| 3 | Repo not found or private |
| 4 | Network error / timeout |
| 5 | Rate limit hit — set `GITHUB_TOKEN` or wait |
| 6 | `GITHUB_TOKEN` invalid/expired |
| 7 | Other GitHub API error |

## Roadmap

The shared logic in `scripts/gh_common.py` is factored so future fetchers can
reuse it: `fetch_issues.py`, `fetch_prs.py`, `fetch_refs.py` (branches/tags).
See `references/github-api.md` for the relevant endpoints.

## Requirements

- Python 3.8+ (standard library only)
- Optional: `GITHUB_TOKEN` environment variable for higher rate limits
