#!/usr/bin/env python3
"""Fetch and summarize a public GitHub.com repository's commits in a time window.

Standard library only. See SKILL.md for usage and references/github-api.md for
the API details. Run with --help for the argument interface.
"""

import argparse
import json
import os
import re
import sys
import urllib.parse
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timezone

# Ensure the bundled gh_common is importable regardless of the caller's CWD.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gh_common as gh

STATS_UNAUTH_THRESHOLD = 50  # refuse per-commit stats above this without a token

# Conventional-commit types we recognize, mapped to the section they render in.
# verl and most modern repos use "[scope] type: subject (#PR)".
TYPE_SECTIONS = OrderedDict([
    ("feat", "Features"),
    ("fix", "Fixes"),
    ("perf", "Fixes"),
    ("refactor", "Other"),
    ("revert", "Other"),
    ("docs", "Other"),
    ("build", "Other"),
    ("chore", "Other"),
    ("ci", "Other"),
    ("test", "Other"),
    ("style", "Other"),
])
KNOWN_TYPES = set(TYPE_SECTIONS)
# Low-signal types collapsed to a one-line summary by default (overridable).
LOW_SIGNAL_TYPES = {"chore", "ci", "test", "style", "build", "docs"}

_PR_RE = re.compile(r"\(#(\d+)\)\s*$")
_BRACKET_RE = re.compile(r"^\s*((?:\[[^\]]*\]\s*)+)")
_TYPE_RE = re.compile(r"^\s*([a-zA-Z]+)(?:\(([^)]*)\))?(!?):\s*")


def parse_conventional(subject):
    """Parse '[scope] type: subject (#PR)' into structured parts.

    Handles bracket scopes ([fsdp, model]), a [BREAKING] bracket, the
    conventional 'type(scope)!: ...' form, and a trailing (#PR). Returns a dict
    with ctype (or None), scopes (list), pr (str or None), breaking (bool),
    and clean (the human title with prefixes/PR stripped)."""
    s = subject.strip()
    breaking = False
    pr = None

    m = _PR_RE.search(s)
    if m:
        pr = m.group(1)
        s = s[:m.start()].strip()

    scopes = []
    bm = _BRACKET_RE.match(s)
    if bm:
        for tok in re.findall(r"\[([^\]]*)\]", bm.group(1)):
            for part in tok.split(","):
                p = part.strip()
                if not p:
                    continue
                if p.upper() == "BREAKING":
                    breaking = True
                else:
                    scopes.append(p)
        s = s[bm.end():].strip()

    ctype = None
    tm = _TYPE_RE.match(s)
    if tm and tm.group(1).lower() in KNOWN_TYPES:
        ctype = tm.group(1).lower()
        if tm.group(3) == "!":
            breaking = True
        if tm.group(2):
            scopes += [p.strip() for p in tm.group(2).split(",") if p.strip()]
        s = s[tm.end():].strip()

    # Deduplicate scopes preserving order.
    seen = set()
    scopes = [x for x in scopes if not (x in seen or seen.add(x))]
    return {"ctype": ctype, "scopes": scopes, "pr": pr,
            "breaking": breaking, "clean": s or subject.strip()}


def build_parser():
    p = argparse.ArgumentParser(
        prog="fetch_commits.py",
        description="Fetch and summarize a public GitHub repo's commits in a "
                    "time window into a Markdown (or JSON) digest, organized by "
                    "commit type (features first).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  fetch_commits.py octocat/Hello-World --days 7\n"
               "  fetch_commits.py volcengine/verl --days 7 --body-lines 2\n"
               "  fetch_commits.py volcengine/verl --days 7 --types feat,fix\n"
               "  fetch_commits.py octocat/Hello-World --since 2026-06-01 --until 2026-06-15\n"
               "  fetch_commits.py octocat/Hello-World --group-by date\n"
               "  GITHUB_TOKEN=xxx fetch_commits.py octocat/Hello-World --days 7 --stats --max 100\n",
    )
    p.add_argument("repo", help="owner/repo or https://github.com/owner/repo[.git]")

    w = p.add_argument_group("time window (explicit --since/--until override --days)")
    w.add_argument("--days", type=float, default=None,
                   help="window = last N*24h ending now (UTC); float allowed")
    w.add_argument("--since", default=None,
                   help="YYYY-MM-DD, full ISO-8601 timestamp, or 'N days ago'")
    w.add_argument("--until", default=None,
                   help="YYYY-MM-DD or full ISO-8601 timestamp (default: now)")

    f = p.add_argument_group("filters")
    f.add_argument("--branch", default=None, help="branch or ref (API 'sha' param)")
    f.add_argument("--sha", default=None, help="starting commit SHA (overrides --branch)")
    f.add_argument("--author", default=None, help="GitHub login or email")
    f.add_argument("--types", default=None,
                   help="comma-separated commit types to include and fully expand "
                        "(e.g. 'feat,fix'). Overrides the default collapsing of "
                        "low-signal types. Default: show all, collapse "
                        "chore/ci/test/docs/style/build.")

    g = p.add_argument_group("layout")
    g.add_argument("--group-by", choices=["type", "scope", "date"], default="type",
                   help="organize commits by type (default; features first), by "
                        "subsystem scope, or chronologically by date")
    g.add_argument("--body-lines", type=int, default=0, metavar="N",
                   help="show up to N lines of each commit's PR description body "
                        "for features and breaking changes (0 = off; no extra API cost)")

    p.add_argument("--stats", action="store_true",
                   help="fetch per-commit additions/deletions (1 extra API call "
                        "per commit; guarded without a token)")

    o = p.add_argument_group("output")
    o.add_argument("--format", choices=["md", "json"], default="md")
    o.add_argument("--output", default=None, help="write to file instead of stdout")
    o.add_argument("--max", type=int, default=500, dest="max_n",
                   help="cap total commits fetched (default 500)")

    p.add_argument("--token", default=None,
                   help="explicit token; else GITHUB_TOKEN / GH_TOKEN env")
    p.add_argument("--timeout", type=float, default=30, help="per-request timeout (s)")
    p.add_argument("-q", "--quiet", action="store_true", help="suppress stderr notes")
    return p


def extract_commit(raw):
    """Map a list-endpoint commit object to our flat record, parsed."""
    commit = raw.get("commit", {}) or {}
    cauthor = commit.get("author", {}) or {}
    gh_author = raw.get("author") or {}
    message = commit.get("message", "") or ""
    lines = message.splitlines()
    subject = lines[0] if lines else ""
    body = "\n".join(lines[1:]).strip()
    login = gh_author.get("login")
    parsed = parse_conventional(subject)
    return {
        "sha": raw.get("sha", ""),
        "short_sha": (raw.get("sha", "") or "")[:7],
        "author_name": cauthor.get("name", "") or "",
        "author_login": login,        # may be None
        "author": login or cauthor.get("name", "") or "unknown",
        "date": cauthor.get("date", ""),   # ISO-8601 UTC string from API
        "subject": subject,
        "body": body,
        "html_url": raw.get("html_url", ""),
        "is_merge": len(raw.get("parents", []) or []) > 1,
        # parsed conventional-commit fields
        "type": parsed["ctype"],
        "scopes": parsed["scopes"],
        "pr": parsed["pr"],
        "breaking": parsed["breaking"],
        "title": parsed["clean"],
    }


def fetch_stats(owner, repo, commits, token, timeout, last_headers, quiet):
    """Enrich commits with additions/deletions via per-commit calls. Guarded."""
    n = len(commits)
    if n == 0:
        return False, 0
    if not token and n > STATS_UNAUTH_THRESHOLD:
        gh.warn(f"--stats skipped: {n} commits exceeds the unauthenticated "
                f"safety threshold ({STATS_UNAUTH_THRESHOLD}). Set GITHUB_TOKEN, "
                f"narrow the window, or lower --max.", quiet)
        return False, 0

    remaining = last_headers.get("X-RateLimit-Remaining")
    budget = int(remaining) if (remaining and remaining.isdigit()) else None
    if budget is not None and budget < n:
        gh.warn(f"--stats: only {budget} API calls left but {n} commits; "
                f"fetching stats for the first {budget} only.", quiet)

    done = 0
    for c in commits:
        if budget is not None and done >= budget:
            break
        url = f"{gh.API_ROOT}/repos/{urllib.parse.quote(owner)}/" \
              f"{urllib.parse.quote(repo)}/commits/{c['sha']}"
        status, headers, body = gh.make_request(url, token, timeout)
        if status != 200:
            gh.warn(f"--stats: stopped at {done}/{n} (HTTP {status}).", quiet)
            break
        data = json.loads(body)
        st = data.get("stats", {}) or {}
        c["stats"] = {
            "additions": st.get("additions", 0),
            "deletions": st.get("deletions", 0),
            "total": st.get("total", 0),
        }
        done += 1
    return True, done


# --------------------------------------------------------------------------
# Rendering helpers
# --------------------------------------------------------------------------

def _scope_label(c):
    return ", ".join(c["scopes"]) if c["scopes"] else "general"


def _stats_suffix(c):
    if c.get("stats"):
        return f" (+{c['stats']['additions']}/-{c['stats']['deletions']})"
    return ""


def _commit_line(c, show_scope=True):
    """One Markdown bullet for a commit."""
    pr_link = f" ([#{c['pr']}]({c['html_url']}))" if c["pr"] else ""
    scope = ""
    if show_scope and c["scopes"]:
        scope = f"`{', '.join(c['scopes'])}` "
    brk = "**[BREAKING]** " if c["breaking"] else ""
    title = c["title"] or c["subject"]
    return (f"- {brk}{scope}{title}{pr_link} — **{c['author']}** "
            f"[`{c['short_sha']}`]({c['html_url']}){_stats_suffix(c)}")


def _body_block(c, body_lines):
    """Indented snippet of the commit/PR body, first body_lines non-empty lines."""
    if body_lines <= 0 or not c["body"]:
        return []
    picked = []
    for ln in c["body"].splitlines():
        s = ln.strip()
        # Skip noise lines common in PR-squash bodies.
        if not s:
            continue
        if s.lower().startswith(("co-authored-by", "signed-off-by", "### ",
                                 "checklist", "- [ ]", "- [x]")):
            continue
        picked.append(s)
        if len(picked) >= body_lines:
            break
    return [f"    {p}" for p in picked]


def _classify_section(c):
    if c["breaking"]:
        return "Breaking"
    if c["type"] in TYPE_SECTIONS:
        return TYPE_SECTIONS[c["type"]]
    return "Other"


def render_grouped_by_type(out, commits, body_lines, types_filter, quiet):
    """Sections: Breaking, Features, Fixes, Other. Within a section, group by
    scope. Low-signal types are collapsed unless explicitly requested."""
    sections = OrderedDict([("Breaking", []), ("Features", []),
                            ("Fixes", []), ("Other", [])])
    collapsed = []  # (type, commit) for low-signal types we summarize in one block
    explicit = set(types_filter) if types_filter else None

    for c in commits:
        if explicit is not None and (c["type"] or "none") not in explicit:
            continue
        # Collapse low-signal types only when no explicit --types was given and
        # the commit is not a breaking change.
        if (explicit is None and not c["breaking"]
                and c["type"] in LOW_SIGNAL_TYPES):
            collapsed.append(c)
            continue
        sections[_classify_section(c)].append(c)

    for name, items in sections.items():
        if not items:
            continue
        out.append(f"## {name} ({len(items)})")
        out.append("")
        by_scope = defaultdict(list)
        for c in items:
            by_scope[_scope_label(c)].append(c)
        # Scopes with more commits first, then alphabetical.
        for scope in sorted(by_scope, key=lambda s: (-len(by_scope[s]), s)):
            rows = by_scope[scope]
            out.append(f"### `{scope}` ({len(rows)})")
            for c in sorted(rows, key=lambda c: c["date"], reverse=True):
                out.append(_commit_line(c, show_scope=False))
                out.extend(_body_block(c, body_lines if name in
                                       ("Breaking", "Features") else 0))
            out.append("")

    if collapsed:
        by_type = Counter(c["type"] for c in collapsed)
        summary = ", ".join(f"{t}×{n}" for t, n in by_type.most_common())
        out.append(f"## Chores ({len(collapsed)})")
        out.append("")
        out.append(f"_Collapsed low-signal commits: {summary}. "
                   f"Pass `--types {','.join(sorted(set(c['type'] for c in collapsed)))}` "
                   f"to expand._")
        out.append("")


def render_grouped_by_scope(out, commits, body_lines, types_filter):
    explicit = set(types_filter) if types_filter else None
    by_scope = defaultdict(list)
    for c in commits:
        if explicit is not None and (c["type"] or "none") not in explicit:
            continue
        by_scope[_scope_label(c)].append(c)
    for scope in sorted(by_scope, key=lambda s: (-len(by_scope[s]), s)):
        rows = by_scope[scope]
        out.append(f"## `{scope}` ({len(rows)})")
        out.append("")
        # feat first, then fix, then the rest; newest within each.
        order = {"feat": 0, "fix": 1, "perf": 1}
        for c in sorted(rows, key=lambda c: (order.get(c["type"], 2),
                                             _neg_date(c))):
            tprefix = f"{c['type']}: " if c["type"] else ""
            out.append("- " + tprefix + _commit_line(c, show_scope=False)[2:])
            out.extend(_body_block(c, body_lines if c["type"] == "feat"
                                   or c["breaking"] else 0))
        out.append("")


def _neg_date(c):
    # Sort key helper: newest first by ISO date string.
    return tuple(-ord(ch) for ch in c["date"]) if c["date"] else ()


def render_grouped_by_date(out, commits, body_lines, types_filter):
    explicit = set(types_filter) if types_filter else None
    groups = defaultdict(list)
    for c in commits:
        if explicit is not None and (c["type"] or "none") not in explicit:
            continue
        day = (c["date"][:10] if c["date"] else "unknown")
        groups[day].append(c)
    for day in sorted(groups.keys(), reverse=True):
        rows = sorted(groups[day], key=lambda c: c["date"], reverse=True)
        noun = "commit" if len(rows) == 1 else "commits"
        out.append(f"## {day} ({len(rows)} {noun})")
        out.append("")
        for c in rows:
            hm = c["date"][11:16] if len(c["date"]) >= 16 else "--:--"
            tprefix = f"{c['type']}: " if c["type"] else ""
            brk = "**[BREAKING]** " if c["breaking"] else ""
            scope = f"`{', '.join(c['scopes'])}` " if c["scopes"] else ""
            pr_link = f" ([#{c['pr']}]({c['html_url']}))" if c["pr"] else ""
            out.append(f"- {hm} UTC — {brk}{scope}{tprefix}{c['title']}{pr_link} "
                       f"— **{c['author']}** [`{c['short_sha']}`]({c['html_url']})"
                       f"{_stats_suffix(c)}")
        out.append("")


def render_md(meta, commits):
    owner, repo = meta["owner"], meta["repo"]
    by_author = Counter(c["author"] for c in commits)
    by_type = Counter(c["type"] or "other" for c in commits)
    breaking = [c for c in commits if c["breaking"]]

    out = []
    out.append(f"# Commit Digest — {owner}/{repo}")
    out.append("")
    out.append(f"- **Repository:** [{owner}/{repo}](https://github.com/{owner}/{repo})")
    out.append(f"- **Branch/ref:** {meta['branch']}")
    out.append(f"- **Window:** {meta['since']} -> {meta['until']} (UTC){meta['source_note']}")
    out.append(f"- **Generated:** {meta['generated_at']} (UTC)")
    out.append(f"- **Layout:** grouped by {meta['group_by']}"
               + (f"; types={','.join(meta['types_filter'])}" if meta['types_filter'] else "")
               + (f"; author={meta['author']}" if meta['author'] else ""))
    out.append("")
    out.append("## Summary")
    out.append("")
    trunc = " (truncated at --max)" if meta["truncated"] else ""
    out.append(f"- **Total commits:** {len(commits)}{trunc}")
    # Type breakdown, features first.
    type_order = ["feat", "fix", "perf", "refactor", "revert", "docs",
                  "build", "chore", "ci", "test", "style", "other"]
    parts = [f"{t}×{by_type[t]}" for t in type_order if by_type.get(t)]
    if parts:
        out.append(f"- **By type:** {', '.join(parts)}")
    if breaking:
        out.append(f"- **⚠ Breaking changes:** {len(breaking)} "
                   f"({', '.join('#' + c['pr'] for c in breaking if c['pr'])})")
    out.append(f"- **Distinct authors:** {len(by_author)}")
    if by_author:
        top = ", ".join(f"{n} ({c})" for n, c in by_author.most_common(5))
        more = "" if len(by_author) <= 5 else f", +{len(by_author) - 5} more"
        out.append(f"- **Top authors:** {top}{more}")
    if meta.get("stats_done"):
        add = sum(c.get("stats", {}).get("additions", 0) for c in commits)
        dele = sum(c.get("stats", {}).get("deletions", 0) for c in commits)
        note = "" if meta["stats_done"] == len(commits) else \
            f" (stats for {meta['stats_done']} of {len(commits)} commits)"
        out.append(f"- **Total changes:** +{add} / -{dele}{note}")
    out.append("")

    if not commits:
        out.append("_No commits in this window._")
        return "\n".join(out) + "\n"

    body_lines = meta["body_lines"]
    tf = meta["types_filter"]
    if meta["group_by"] == "scope":
        render_grouped_by_scope(out, commits, body_lines, tf)
    elif meta["group_by"] == "date":
        render_grouped_by_date(out, commits, body_lines, tf)
    else:
        render_grouped_by_type(out, commits, body_lines, tf, meta.get("quiet"))

    return "\n".join(out).rstrip() + "\n"


def render_json(meta, commits):
    by_author = Counter(c["author"] for c in commits)
    by_type = Counter(c["type"] or "other" for c in commits)
    summary = {
        "total": len(commits),
        "by_type": dict(by_type.most_common()),
        "breaking": [c["pr"] for c in commits if c["breaking"]],
        "distinct_authors": len(by_author),
        "by_author": dict(by_author.most_common()),
    }
    if meta.get("stats_done"):
        add = sum(c.get("stats", {}).get("additions", 0) for c in commits)
        dele = sum(c.get("stats", {}).get("deletions", 0) for c in commits)
        summary["stats"] = {"additions": add, "deletions": dele,
                            "commits_with_stats": meta["stats_done"]}
    obj = {
        "repo": f"{meta['owner']}/{meta['repo']}",
        "branch": meta["branch"],
        "window": {"since": meta["since"], "until": meta["until"],
                   "source": meta["source_note"].strip() or "explicit"},
        "generated_at": meta["generated_at"],
        "filters": {"author": meta["author"], "types": meta["types_filter"]},
        "truncated": meta["truncated"],
        "summary": summary,
        "commits": commits,
    }
    return json.dumps(obj, indent=2, ensure_ascii=False)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        owner, repo = gh.normalize_repo(args.repo)
        since, until, source_note = gh.resolve_window(
            days=args.days, since=args.since, until=args.until, quiet=args.quiet)
        token = gh.get_token(args.token)
        types_filter = None
        if args.types:
            types_filter = [t.strip().lower() for t in args.types.split(",")
                            if t.strip()]

        ref = args.sha or args.branch  # API 'sha' param accepts a branch name too
        params = {"per_page": "100", "since": since, "until": until}
        if ref:
            params["sha"] = ref
        if args.author:
            params["author"] = args.author
        url = (f"{gh.API_ROOT}/repos/{urllib.parse.quote(owner)}/"
               f"{urllib.parse.quote(repo)}/commits?"
               f"{urllib.parse.urlencode(params)}")

        raw, truncated, last_headers = gh.paginate(
            url, token=token, timeout=args.timeout, max_n=args.max_n,
            owner=owner, repo=repo, quiet=args.quiet)
        gh.report_quota(last_headers, args.quiet)
        if truncated:
            gh.warn(f"Result truncated at --max={args.max_n}; narrow the window "
                    f"for complete coverage.", args.quiet)

        commits = [extract_commit(r) for r in raw]

        stats_done = 0
        if args.stats:
            _, stats_done = fetch_stats(owner, repo, commits, token,
                                        args.timeout, last_headers, args.quiet)

        meta = {
            "owner": owner, "repo": repo,
            "branch": ref or "default",
            "since": since, "until": until, "source_note": source_note,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "author": args.author,
            "types_filter": types_filter,
            "group_by": args.group_by,
            "body_lines": args.body_lines,
            "truncated": truncated,
            "stats_done": stats_done,
            "quiet": args.quiet,
        }

        text = render_json(meta, commits) if args.format == "json" \
            else render_md(meta, commits)

        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
            gh.warn(f"Wrote digest to {args.output} ({len(commits)} commits).",
                    args.quiet)
        else:
            try:
                sys.stdout.reconfigure(encoding="utf-8")
            except Exception:
                pass
            print(text)
        return gh.EXIT_OK

    except gh.GHError as e:
        print(f"[repo-watcher] error: {e.message}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
