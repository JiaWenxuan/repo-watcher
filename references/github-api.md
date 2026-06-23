# GitHub REST API quick reference (for repo-watcher)

Base URL: `https://api.github.com`. All requests should send:

| Header | Value |
|--------|-------|
| `Accept` | `application/vnd.github+json` |
| `X-GitHub-Api-Version` | `2022-11-28` |
| `User-Agent` | any identifier (GitHub requires one), e.g. `repo-watcher/1.0` |
| `Authorization` | `Bearer <token>` — only when a token is available |

Unauthenticated: 60 requests/hour per IP. Authenticated: 5000/hour.

## Commits (what this skill uses today)

**List commits**

```
GET /repos/{owner}/{repo}/commits
```

Query params:

| Param | Meaning |
|-------|---------|
| `sha` | branch name, tag, or commit SHA to start from. Omit to use the repo's default branch. |
| `since` | ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`); only commits after this time. |
| `until` | ISO-8601 UTC; only commits before this time. |
| `author` | GitHub login or email to filter by. |
| `per_page` | up to `100` (always request 100 to minimize calls). |
| `page` | page number; prefer following the `Link` header instead. |

Useful fields in each array item:

| Field | Path |
|-------|------|
| full SHA | `sha` |
| author display name | `commit.author.name` |
| author GitHub login (nullable) | `author.login` |
| commit date (UTC) | `commit.author.date` |
| message (subject = first line) | `commit.message` |
| web URL | `html_url` |
| parents (merge if >1) | `parents` |

**Gotcha:** the list endpoint does **not** include `stats` or `files`. To get
additions/deletions you must call the single-commit endpoint per commit:

```
GET /repos/{owner}/{repo}/commits/{sha}
```

→ `stats.additions`, `stats.deletions`, `stats.total`, and a `files` array.
This costs one API call per commit — expensive under the 60/hr unauthenticated
limit (≈55 commits exhausts it). Guard with a token and a window/`--max` cap.

## Pagination

Follow the `Link` response header rather than incrementing `page`:

```
Link: <https://api.github.com/...&page=2>; rel="next", <...&page=9>; rel="last"
```

Stop when there is no `rel="next"`. This terminates cleanly and respects
server-side paging.

## Rate-limit headers

Present on every response:

| Header | Meaning |
|--------|---------|
| `X-RateLimit-Limit` | total allowed in the window |
| `X-RateLimit-Remaining` | calls left (`0` → primary limit hit) |
| `X-RateLimit-Reset` | epoch seconds when the window resets |
| `Retry-After` | seconds to wait (secondary/abuse limit, on 403/429) |

Primary-limit exhaustion returns HTTP 403 with `X-RateLimit-Remaining: 0`.

## Other status codes

- `404` — repo not found or private (a token does not grant access to repos it
  cannot see).
- `401` — token invalid/expired.
- `403`/`429` — rate limited (see headers above).
- `5xx` — GitHub-side error; safe to retry later.

## Endpoints for future resource types (extension seam)

These slot in as sibling fetchers reusing `scripts/gh_common.py`:

| Resource | Endpoint | Window param |
|----------|----------|--------------|
| Issues | `GET /repos/{owner}/{repo}/issues?state=all&since=` | `since` (updated-at); filter client-side by created/closed within window. Note: this endpoint also returns PRs — filter out items having a `pull_request` key. |
| Pull requests | `GET /repos/{owner}/{repo}/pulls?state=all&sort=updated&direction=desc` | no `since`; paginate sorted-by-updated and stop once older than the window. Detect merged via `merged_at`. |
| Branches | `GET /repos/{owner}/{repo}/branches?per_page=100` | none; compare against a prior snapshot to find new branches. |
| Tags | `GET /repos/{owner}/{repo}/tags?per_page=100` | none; same snapshot-diff approach. |
| Releases | `GET /repos/{owner}/{repo}/releases?per_page=100` | filter by `published_at` within the window. |
| Repo metadata | `GET /repos/{owner}/{repo}` | one-shot; `default_branch`, description, etc. |

## Caveats

- A digest is a **snapshot** of the ref's current state. Force-pushed or rebased
  history means previously-listed commits may disappear from later runs.
- Merge commits are included by default (flagged `[merge]`); the list endpoint
  has no server-side no-merges filter, so excluding them would be client-side.
- Bare calendar dates are interpreted in the host's local timezone; the script
  always prints the resolved UTC bounds so the actual window is unambiguous.
