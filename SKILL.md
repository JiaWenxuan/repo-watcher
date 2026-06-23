---
name: repo-watcher
description: Fetch and summarize a public GitHub.com repository's recent commit activity within a time window, producing a structured Markdown digest. Use when the user wants to track what changed in a repo, get a commit summary or progress report, or run a periodic/scheduled digest of a repository. Triggers on phrases like "fetch repo progress", "what changed in a repo this week", "summarize commits in owner/repo", "recent commits", "repo activity digest", "weekly commit report", "抓取仓库进展", "这个repo最近的commit", "总结某仓库最近的提交", "仓库本周更新". Works unauthenticated for public repos and optionally uses GITHUB_TOKEN to raise rate limits. Designed to extend later to issues, pull requests, branches, and tags.
allowed-tools: Bash, Read, Write
metadata:
  version: 1.0.0
  description_zh: "抓取并总结 GitHub 公开仓库在指定时间窗口内的提交（commit）活动，生成结构化 Markdown 进展摘要；支持定期 digest，可扩展到 issue/PR。"
  description_en: "Fetch and summarize a public GitHub repo's recent commits within a time window into a structured Markdown digest; supports periodic runs, extensible to issues/PRs."
---

# repo-watcher

Fetch a **public GitHub.com** repository's commit activity within a time window
and render a structured Markdown progress digest. Built for periodic invocation
(daily/weekly), e.g. to summarize "what changed in this repo since last time".

## Environment / prerequisites

- Needs only `python3` (standard library — no `gh`, `glab`, `jq`, or `pip` installs).
- Works unauthenticated for public repos at **60 requests/hour** (per IP).
- Optional: set `GITHUB_TOKEN` (or `GH_TOKEN`) to raise the limit to **5000/hr**.
  The token is read from the environment automatically; never hard-code it.

## Quick start

Always check the interface first:

```bash
python3 scripts/fetch_commits.py --help
```

Then fetch a digest (the script is the source of truth for behavior — treat it
as a black box and read its output, don't reimplement its logic):

```bash
python3 scripts/fetch_commits.py octocat/Hello-World --days 7
```

## Usage examples

```bash
# Relative window: last 7 days, Markdown to stdout (grouped by type, features first)
python3 scripts/fetch_commits.py octocat/Hello-World --days 7

# Show a short PR-description snippet under each feature / breaking change
python3 scripts/fetch_commits.py volcengine/verl --days 7 --body-lines 2

# Only features and fixes, fully expanded (overrides the default chore-collapsing)
python3 scripts/fetch_commits.py volcengine/verl --days 7 --types feat,fix

# Organize by subsystem instead ("what did each scope do") or chronologically
python3 scripts/fetch_commits.py volcengine/verl --days 7 --group-by scope
python3 scripts/fetch_commits.py volcengine/verl --days 7 --group-by date

# A full URL works too (https://..., trailing .git, or git@github.com: form)
python3 scripts/fetch_commits.py https://github.com/octocat/Hello-World.git --days 14

# Explicit date range — note: --until is inclusive of the whole named day
python3 scripts/fetch_commits.py octocat/Hello-World --since 2026-06-01 --until 2026-06-15

# Relative phrase as --since
python3 scripts/fetch_commits.py octocat/Hello-World --since "30 days ago"

# Specific branch + author filter
python3 scripts/fetch_commits.py octocat/Hello-World --branch develop --author octocat --days 30

# With token (5000/hr) — prefer the environment variable over --token
GITHUB_TOKEN=ghp_xxx python3 scripts/fetch_commits.py octocat/Hello-World --days 7

# Per-commit line stats (+adds/-dels). Costs 1 API call PER commit;
# use a token and cap the window. Without a token it is skipped above 50 commits.
GITHUB_TOKEN=ghp_xxx python3 scripts/fetch_commits.py octocat/Hello-World --days 7 --stats --max 100

# Save to a file instead of stdout
python3 scripts/fetch_commits.py octocat/Hello-World --days 7 --output digest.md

# JSON output for programmatic/periodic pipelines (keeps full commit message bodies)
python3 scripts/fetch_commits.py octocat/Hello-World --days 7 --format json
```

## Interpreting the output

The script parses each commit subject as a **conventional commit**
(`[scope] type: subject (#PR)`, the format verl and most modern repos use),
extracting the type (feat/fix/refactor/docs/chore/…), subsystem scope(s), PR
number, and any `BREAKING` marker. The Markdown digest has three parts:

1. **Header** — repository link, branch/ref, the resolved UTC window (always in
   UTC so periodic callers can verify it), generation time, and active layout.
2. **Summary** — total commits, a **by-type breakdown** (features first), a
   **breaking-changes** callout with PR numbers, distinct author count, top
   authors, and (only with `--stats`) total additions/deletions.
3. **Body** — laid out per `--group-by`:
   - `type` (default): sections `Breaking → Features → Fixes → Other`, each
     grouped by subsystem scope. Low-signal types (chore/ci/test/docs/style/
     build) are collapsed into a one-line `Chores` summary so features stand
     out; pass `--types` to expand them.
   - `scope`: one section per subsystem, feat before fix within each.
   - `date`: chronological (the original timeline view).

Use `--body-lines N` to surface a short snippet of each feature's / breaking
change's PR description (squash-merge bodies; **no extra API cost**). The
Summary's by-type counts always reflect the whole window even when `--types`
filters the body, so you can see what was filtered out.

An empty window is **normal**, not an error — the digest renders
"_No commits in this window._" and exits 0.

After running, you can summarize the digest into a human-facing report. When
doing so, lead with features and breaking changes, describe each concretely
(what it does and why it matters, drawing on the `--body-lines` snippets), and
summarize fixes/chores briefly rather than listing them one by one.

## Rate limits & tokens

- Set `GITHUB_TOKEN` when iterating, watching busy repos, or using `--stats`.
- Each run echoes the remaining quota to stderr (e.g. `API quota remaining: 58/60`).
- On a rate-limit error the script prints the reset time (UTC + local + "in Xm Ys")
  and suggests setting a token.

## Periodic / digest use

- Safe to run on a schedule. Match `--days` to the cadence: a daily cron uses
  `--days 1`, a weekly one `--days 7`.
- The window is a rolling `N*24h` ending at "now" (UTC) — stateless, no
  bookkeeping needed between runs.
- For piping into another tool, use `--format json`.

## Troubleshooting (exit codes)

| Exit | Meaning |
|------|---------|
| 0 | Success (including an empty window) |
| 2 | Bad arguments, unparsable repo, or `since > until` |
| 3 | Repo not found or private (this skill is public-repo only) |
| 4 | Network error / timeout |
| 5 | Rate limit hit — set `GITHUB_TOKEN` or wait for reset |
| 6 | `GITHUB_TOKEN` invalid/expired — unset it or provide a valid one |
| 7 | Other GitHub API error (e.g. 5xx) |

## Extending to issues / PRs / branches / tags (future)

This skill is intentionally factored for growth. The shared HTTP, auth,
pagination, time-window, and error-handling logic lives in
`scripts/gh_common.py`. To add a new resource type, create a sibling fetcher
that reuses it and only defines its endpoint, params, field extraction, and
renderer:

- `fetch_issues.py` — `GET /repos/{owner}/{repo}/issues?since=&state=`
- `fetch_prs.py` — `GET /repos/{owner}/{repo}/pulls` plus filtering for PRs
  merged within the window
- `fetch_refs.py` — `GET /repos/{owner}/{repo}/branches` and `/tags`

See `references/github-api.md` for the endpoint quick-reference. The digest
header/summary layout is resource-agnostic and can be reused across fetchers.
