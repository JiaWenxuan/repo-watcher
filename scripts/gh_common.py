"""Shared helpers for GitHub REST API fetchers (commits, and future issues/PRs).

Standard library only — no third-party dependencies. This module is the
extension seam: fetch_commits.py uses it today, and future fetch_issues.py /
fetch_prs.py / fetch_refs.py should reuse the same HTTP, auth, pagination,
time-window, and error-handling logic.
"""

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API_ROOT = "https://api.github.com"
USER_AGENT = "repo-watcher/1.0"
API_VERSION = "2022-11-28"

# Exit codes (kept stable so callers / SKILL.md troubleshooting can rely on them).
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_NETWORK = 4
EXIT_RATELIMIT = 5
EXIT_AUTH = 6
EXIT_HTTP = 7


class GHError(Exception):
    """Raised for handled API/usage errors. Carries an exit code and message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def die(code, message):
    raise GHError(code, message)


def warn(message, quiet=False):
    if not quiet:
        print(f"[repo-watcher] {message}", file=sys.stderr)


# --------------------------------------------------------------------------
# Repo normalization
# --------------------------------------------------------------------------

def normalize_repo(value):
    """Accept owner/repo, https://github.com/owner/repo[.git][/], or
    git@github.com:owner/repo.git. Return (owner, repo)."""
    s = (value or "").strip()
    m = re.search(r"github\.com[/:]+([^/]+)/([^/]+)", s)
    if m:
        owner, repo = m.group(1), m.group(2)
    else:
        parts = [p for p in s.split("/") if p]
        if len(parts) < 2:
            die(EXIT_USAGE,
                f"Cannot parse repository from '{value}'. "
                f"Use owner/repo or a github.com URL.")
        owner, repo = parts[0], parts[1]
    repo = re.sub(r"\.git$", "", repo)
    owner = owner.strip()
    repo = repo.strip()
    if not owner or not repo:
        die(EXIT_USAGE, f"Cannot parse repository from '{value}'.")
    return owner, repo


# --------------------------------------------------------------------------
# Time-window resolution
# --------------------------------------------------------------------------

_REL_RE = re.compile(r"^\s*(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago\s*$",
                     re.IGNORECASE)
_REL_UNITS = {
    "second": timedelta(seconds=1),
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),   # documented approximation
    "year": timedelta(days=365),   # documented approximation
}


def _now_utc():
    return datetime.now(timezone.utc)


def _local_tz():
    # Host local timezone (aware). Used to interpret bare calendar dates.
    return datetime.now(timezone.utc).astimezone().tzinfo


def _parse_moment(text, is_until):
    """Parse a --since/--until value into an aware UTC datetime.

    Accepts:
      - 'N <unit> ago' relative phrases
      - 'YYYY-MM-DD' bare dates (interpreted in host-local time)
      - full ISO-8601 timestamps (with or without tz)

    For bare dates: --since is the local start-of-day; --until is the local
    start of the NEXT day (so the named day is fully included)."""
    s = (text or "").strip()

    rel = _REL_RE.match(s)
    if rel:
        n = int(rel.group(1))
        unit = rel.group(2).lower()
        return _now_utc() - n * _REL_UNITS[unit]

    if s.lower() == "yesterday":
        return _now_utc() - timedelta(days=1)
    if s.lower() == "today" or s.lower() == "now":
        return _now_utc()

    # Bare date YYYY-MM-DD (no time component).
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            d = datetime.strptime(s, "%Y-%m-%d")
        except ValueError:
            die(EXIT_USAGE, f"Invalid date '{text}'. Expected YYYY-MM-DD.")
        local = d.replace(tzinfo=_local_tz())
        if is_until:
            local = local + timedelta(days=1)  # include the whole named day
        return local.astimezone(timezone.utc)

    # Full ISO-8601 timestamp.
    iso = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        die(EXIT_USAGE,
            f"Cannot parse time '{text}'. Use YYYY-MM-DD, a full ISO-8601 "
            f"timestamp, or 'N days ago'.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_local_tz())
    return dt.astimezone(timezone.utc)


def _to_api_iso(dt):
    """Format an aware UTC datetime as ...Z that GitHub's since/until expect."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_window(days=None, since=None, until=None, quiet=False, default_days=7):
    """Resolve (since_iso, until_iso, source_note) per the precedence rules.

    Precedence: explicit --since/--until win over --days; if both given, --days
    is ignored with a warning. With nothing given, default to last default_days."""
    if since is not None or until is not None:
        if days is not None:
            warn("--days ignored because --since/--until was provided.", quiet)
        since_dt = _parse_moment(since, is_until=False) if since is not None else None
        until_dt = _parse_moment(until, is_until=True) if until is not None else _now_utc()
        if since_dt is None:
            # Only --until given: open-ended start. Use a far-past anchor.
            since_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
            note = " (until-only; from repo start)"
        else:
            note = ""
    elif days is not None:
        if days <= 0:
            die(EXIT_USAGE, "--days must be greater than 0.")
        until_dt = _now_utc()
        since_dt = until_dt - timedelta(days=float(days))
        note = f" (from --days {days})"
    else:
        until_dt = _now_utc()
        since_dt = until_dt - timedelta(days=default_days)
        note = f" (default last {default_days} days)"

    if since_dt > until_dt:
        die(EXIT_USAGE,
            f"Resolved window is empty/invalid: since ({_to_api_iso(since_dt)}) "
            f"is after until ({_to_api_iso(until_dt)}).")
    return _to_api_iso(since_dt), _to_api_iso(until_dt), note


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def make_request(url, token=None, timeout=30):
    """Issue a GET. Return (status, headers_dict, body_bytes).

    Network-level failures raise GHError(EXIT_NETWORK). HTTP errors are returned
    (not raised) so the caller can inspect rate-limit headers."""
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", API_VERSION)
    req.add_header("User-Agent", USER_AGENT)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except urllib.error.URLError as e:
        die(EXIT_NETWORK,
            f"Network error contacting GitHub: {getattr(e, 'reason', e)}. "
            f"Check connectivity.")
    except TimeoutError:
        die(EXIT_NETWORK, f"Request to GitHub timed out after {timeout}s.")


def _fmt_reset(headers):
    reset = headers.get("X-RateLimit-Reset")
    if not reset:
        return "unknown time"
    try:
        epoch = int(reset)
    except ValueError:
        return "unknown time"
    reset_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
    reset_local = reset_utc.astimezone()
    secs = max(0, epoch - int(time.time()))
    return (f"{reset_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} UTC "
            f"({reset_local.strftime('%H:%M:%S %Z')}, in "
            f"{secs // 60}m {secs % 60}s)")


def handle_error_status(status, headers, body, owner, repo):
    """Translate a non-200 HTTP status into a GHError with a helpful message."""
    remaining = headers.get("X-RateLimit-Remaining")
    if status == 404:
        die(EXIT_NOT_FOUND,
            f"Repository {owner}/{repo} not found or is private. This skill "
            f"only supports public repos.")
    if status == 401:
        die(EXIT_AUTH,
            "GITHUB_TOKEN is invalid or expired. Unset it to fall back to "
            "unauthenticated access (60/hr), or provide a valid token.")
    if status in (403, 429):
        retry_after = headers.get("Retry-After")
        if retry_after:
            die(EXIT_RATELIMIT,
                f"GitHub secondary rate limit hit; retry after {retry_after}s.")
        if remaining == "0":
            limit = headers.get("X-RateLimit-Limit", "?")
            die(EXIT_RATELIMIT,
                f"GitHub rate limit exceeded (limit={limit}). Resets at "
                f"{_fmt_reset(headers)}. Set GITHUB_TOKEN to raise the limit "
                f"to 5000/hr.")
        # 403 without remaining==0: surface the body message.
        die(EXIT_RATELIMIT, f"GitHub returned 403: {_extract_message(body)}")
    die(EXIT_HTTP, f"GitHub API error {status}: {_extract_message(body)}")


def _extract_message(body):
    try:
        data = json.loads(body)
        return data.get("message", body.decode("utf-8", "replace")[:200])
    except Exception:
        return body.decode("utf-8", "replace")[:200] if body else "(no body)"


def _parse_link_next(link_header):
    """Return the rel="next" URL from a Link header, or None."""
    if not link_header:
        return None
    for part in link_header.split(","):
        seg = part.split(";")
        if len(seg) >= 2 and 'rel="next"' in seg[1]:
            return seg[0].strip().lstrip("<").rstrip(">")
    return None


def paginate(url, token=None, timeout=30, max_n=500, owner="", repo="", quiet=False):
    """Follow Link rel=next, accumulating JSON-array items up to max_n.

    Returns (items, truncated, last_headers)."""
    items = []
    truncated = False
    last_headers = {}
    while url:
        status, headers, body = make_request(url, token, timeout)
        last_headers = headers
        if status != 200:
            handle_error_status(status, headers, body, owner, repo)
        page = json.loads(body)
        if not isinstance(page, list):
            die(EXIT_HTTP, f"Unexpected API response shape (not a list).")
        items.extend(page)
        if len(items) >= max_n:
            items = items[:max_n]
            truncated = True
            break
        url = _parse_link_next(headers.get("Link", ""))
    return items, truncated, last_headers


def get_token(explicit=None):
    """Resolve a token: explicit flag, then GITHUB_TOKEN, then GH_TOKEN env."""
    import os
    return explicit or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def report_quota(headers, quiet=False):
    """Echo remaining rate-limit budget to stderr for periodic-run monitoring."""
    remaining = headers.get("X-RateLimit-Remaining")
    limit = headers.get("X-RateLimit-Limit")
    if remaining is not None:
        warn(f"API quota remaining: {remaining}/{limit}", quiet)
