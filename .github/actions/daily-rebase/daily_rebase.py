#!/usr/bin/env python3
"""Daily rebase helper for qvictl/cc-connect's dev branch onto upstream/main."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

UPSTREAM_PR_RE = re.compile(r"(?m)^Upstream-PR:\s*#(\d+)\s*$")
SUBJECT_PR_RE = re.compile(r"\(#(\d+)\)\s*$")
FORK_INFRA_RE = re.compile(r"(?m)^Fork-Infra:\s*(\S+)\s*$")
CONFLICT_ISSUE_TITLE = "Daily upstream rebase conflict on dev"
CONFLICT_ISSUE_LABEL = "auto-rebase-conflict"


@dataclass
class CommitInfo:
    sha: str
    subject: str
    body: str
    pr_number: int | None
    fork_infra: str | None


def run(
    cmd: list[str],
    *,
    cwd: str | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        check=check,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], check=check)


def gh_json(args: list[str]) -> object:
    proc = run(["gh", *args], check=True)
    return json.loads(proc.stdout)


def ensure_upstream_remote(upstream_url: str) -> None:
    remotes = git("remote").stdout.splitlines()
    if "upstream" not in remotes:
        git("remote", "add", "upstream", upstream_url)
    else:
        git("remote", "set-url", "upstream", upstream_url)


def normalize_subject(s: str) -> str:
    return SUBJECT_PR_RE.sub("", s).strip()


def parse_commits(rev_range: str) -> list[CommitInfo]:
    fmt = "%H%x1f%s%x1f%b%x1e"
    out = git("log", "--reverse", f"--format={fmt}", rev_range).stdout
    commits: list[CommitInfo] = []
    for raw in out.split("\x1e"):
        raw = raw.strip("\n")
        if not raw:
            continue
        parts = raw.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, subject, body = parts
        pr_match = UPSTREAM_PR_RE.search(body) or SUBJECT_PR_RE.search(subject)
        infra_match = FORK_INFRA_RE.search(body)
        commits.append(
            CommitInfo(
                sha=sha,
                subject=subject,
                body=body,
                pr_number=int(pr_match.group(1)) if pr_match else None,
                fork_infra=infra_match.group(1) if infra_match else None,
            )
        )
    return commits


def fetch_author_prs(upstream_repo: str, author: str) -> tuple[dict[int, str], list[dict[str, object]], dict[str, tuple[int, str]]]:
    """Fetch PR metadata in one API call, returning states by number, all PR dicts, and normalized titles."""
    data = gh_json(
        [
            "pr",
            "list",
            "-R",
            upstream_repo,
            "--author",
            author,
            "--state",
            "all",
            "--limit",
            "200",
            "--json",
            "number,title,state,isDraft",
        ]
    )
    assert isinstance(data, list)
    states: dict[int, str] = {}
    title_to_pr: dict[str, tuple[int, str]] = {}
    for item in data:
        num = int(item["number"])
        state = str(item["state"])
        title = str(item["title"])
        states[num] = state
        title_to_pr[normalize_subject(title)] = (num, state)
    return states, data, title_to_pr


def fetch_missing_pr_states(upstream_repo: str, pr_numbers: list[int], states: dict[int, str]) -> None:
    missing = sorted({n for n in pr_numbers if n not in states})
    if not missing:
        return
    owner, repo = upstream_repo.split("/", 1)
    fields = "\n".join(f"pr_{n}: pullRequest(number: {n}) {{ state }}" for n in missing)
    query = f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(repo)}) {{ {fields} }} }}"
    data = gh_json(["api", "graphql", "-f", f"query={query}"])
    assert isinstance(data, dict)
    repo_data = data.get("data", {}).get("repository", {})
    for n in missing:
        node = repo_data.get(f"pr_{n}")
        if isinstance(node, dict) and "state" in node:
            states[n] = str(node["state"])


def is_clean_empty_cherry_pick() -> bool:
    status = git("status", "--porcelain").stdout.strip()
    return status == ""


def ensure_git_identity() -> None:
    if git("config", "user.name", check=False).returncode != 0:
        git("config", "user.name", "github-actions[bot]")
    if git("config", "user.email", check=False).returncode != 0:
        git("config", "user.email", "github-actions[bot]@users.noreply.github.com")


def verify_build() -> None:
    run(["pnpm", "--dir", "web", "install", "--frozen-lockfile"], capture=False)
    run(["pnpm", "--dir", "web", "build"], capture=False)
    run(["go", "vet", "-tags", "goolm", "./..."], capture=False)
    run(["go", "run", "./cmd/logcheck", "."], capture=False)
    run(
        ["go", "build", "-tags", "goolm", "-trimpath", "-o", "/tmp/cc-connect-rebase-check", "./cmd/cc-connect"],
        capture=False,
    )
    if os.path.exists("/tmp/cc-connect-rebase-check"):
        os.remove("/tmp/cc-connect-rebase-check")


def ensure_label(fork_repo: str) -> None:
    run(
        [
            "gh",
            "label",
            "create",
            CONFLICT_ISSUE_LABEL,
            "-R",
            fork_repo,
            "--color",
            "d93f0b",
            "--description",
            "Automated daily rebase conflict",
            "--force",
        ],
        check=False,
    )


def report_conflict_issue(fork_repo: str, details: str, dry_run: bool) -> None:
    print(details, file=sys.stderr)
    if dry_run:
        return
    ensure_label(fork_repo)
    existing = gh_json(
        [
            "issue",
            "list",
            "-R",
            fork_repo,
            "--label",
            CONFLICT_ISSUE_LABEL,
            "--state",
            "open",
            "--json",
            "number",
        ]
    )
    assert isinstance(existing, list)
    if existing:
        issue_num = str(existing[0]["number"])
        run(["gh", "issue", "comment", issue_num, "-R", fork_repo, "--body", details], check=False)
    else:
        run(
            [
                "gh",
                "issue",
                "create",
                "-R",
                fork_repo,
                "--title",
                CONFLICT_ISSUE_TITLE,
                "--label",
                CONFLICT_ISSUE_LABEL,
                "--body",
                details,
            ],
            check=False,
        )


def close_conflict_issues(fork_repo: str, dry_run: bool) -> None:
    if dry_run:
        return
    existing = gh_json(
        [
            "issue",
            "list",
            "-R",
            fork_repo,
            "--label",
            CONFLICT_ISSUE_LABEL,
            "--state",
            "open",
            "--json",
            "number",
        ]
    )
    assert isinstance(existing, list)
    for item in existing:
        run(
            [
                "gh",
                "issue",
                "close",
                str(item["number"]),
                "-R",
                fork_repo,
                "--comment",
                "Resolved: automated daily rebase succeeded.",
            ],
            check=False,
        )


def cherry_pick_or_skip_empty(commit: CommitInfo, upstream_sha: str, fork_repo: str, dry_run: bool, skipped_empty: list[str]) -> bool:
    proc = git("cherry-pick", "--allow-empty", commit.sha, check=False)
    if proc.returncode != 0:
        status = git("status", "--short").stdout
        git("cherry-pick", "--abort", check=False)
        report_conflict_issue(
            fork_repo,
            f"Auto-rebase aborted on commit `{commit.sha[:12]}` (`{commit.subject}`) while rebasing onto `{upstream_sha[:12]}`.\n\n```\n{proc.stdout}\n{status}\n```",
            dry_run,
        )
        return False
    parent = git("rev-parse", "HEAD~1").stdout.strip()
    if git("diff", "--quiet", parent, "HEAD", check=False).returncode == 0:
        skipped_empty.append(commit.subject)
        git("reset", "--hard", parent)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream-repo", default="chenhg5/cc-connect")
    parser.add_argument("--fork-repo", default="qvictl/cc-connect")
    parser.add_argument("--pr-author", default="qvictl")
    parser.add_argument("--upstream-branch", default="main")
    parser.add_argument("--dev-branch", default="dev")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-new-prs", action="store_true")
    parser.add_argument("--skip-verify", action="store_true")
    args = parser.parse_args()

    ensure_git_identity()
    ensure_upstream_remote(f"https://github.com/{args.upstream_repo}.git")
    git("fetch", "upstream", args.upstream_branch, "--prune")
    git("fetch", "origin", args.upstream_branch, args.dev_branch, "--prune")

    upstream_ref = f"upstream/{args.upstream_branch}"
    origin_main_ref = f"origin/{args.upstream_branch}"
    origin_dev_ref = f"origin/{args.dev_branch}"

    upstream_sha = git("rev-parse", upstream_ref).stdout.strip()
    origin_main_sha = git("rev-parse", origin_main_ref).stdout.strip()
    origin_dev_sha = git("rev-parse", origin_dev_ref).stdout.strip()

    if origin_main_sha != upstream_sha:
        can_ff = git("merge-base", "--is-ancestor", origin_main_sha, upstream_sha, check=False).returncode == 0
        if can_ff and not args.dry_run:
            git("push", "origin", f"{upstream_sha}:refs/heads/{args.upstream_branch}")
        elif not can_ff:
            print(f"::warning::{origin_main_ref} diverged from {upstream_ref}; leaving {args.upstream_branch} untouched.")

    commits = parse_commits(f"{upstream_sha}..{origin_dev_sha}")
    pr_states, all_author_prs, title_to_pr = fetch_author_prs(args.upstream_repo, args.pr_author)
    pr_numbers = [c.pr_number for c in commits if c.pr_number is not None]
    fetch_missing_pr_states(args.upstream_repo, pr_numbers, pr_states)

    kept_pre_infra_commits: list[CommitInfo] = []
    kept_post_infra_commits: list[CommitInfo] = []
    dropped_prs: list[tuple[int, str]] = []
    existing_prs: set[int] = set()
    for commit in commits:
        if commit.pr_number is not None:
            state = pr_states.get(commit.pr_number, "OPEN")
            if state in ("MERGED", "CLOSED"):
                dropped_prs.append((commit.pr_number, state))
                continue
            existing_prs.add(commit.pr_number)
            kept_pre_infra_commits.append(commit)
        elif commit.fork_infra is not None:
            if commit.fork_infra == "integration-reconcile":
                kept_pre_infra_commits.append(commit)
            else:
                kept_post_infra_commits.append(commit)
        else:
            norm = normalize_subject(commit.subject)
            if norm in title_to_pr:
                pr_num, state = title_to_pr[norm]
                if state in ("MERGED", "CLOSED"):
                    dropped_prs.append((pr_num, state))
                    continue
                existing_prs.add(pr_num)
            kept_pre_infra_commits.append(commit)
    already_synced = (
        git("merge-base", "--is-ancestor", upstream_sha, origin_dev_sha, check=False).returncode == 0
        and not dropped_prs
        and not args.include_new_prs
    )
    if already_synced:
        print("dev is already rebased onto latest upstream/main with no merged/closed PRs to drop.")
        return 0

    new_candidates: list[dict[str, object]] = []
    if args.include_new_prs:
        new_candidates = sorted(
            [
                pr
                for pr in all_author_prs
                if str(pr.get("state")) == "OPEN"
                and not bool(pr.get("isDraft"))
                and int(pr["number"]) not in existing_prs
            ],
            key=lambda item: int(item["number"]),
        )

    if (
        git("merge-base", "--is-ancestor", upstream_sha, origin_dev_sha, check=False).returncode == 0
        and not dropped_prs
        and not new_candidates
    ):
        print("dev is already up to date with upstream/main and open PRs.")
        return 0

    git("checkout", "-B", "rebased-dev", upstream_sha)

    skipped_empty: list[str] = []
    for commit in kept_pre_infra_commits:
        if not cherry_pick_or_skip_empty(commit, upstream_sha, args.fork_repo, args.dry_run, skipped_empty):
            return 1

    added_new_prs: list[int] = []
    skipped_new_prs: list[tuple[int, str]] = []
    for pr in new_candidates:
        pr_num = int(pr["number"])
        title = str(pr["title"])
        fetch_proc = git("fetch", "upstream", f"pull/{pr_num}/head:refs/upstream-pr/{pr_num}", check=False)
        if fetch_proc.returncode != 0:
            skipped_new_prs.append((pr_num, "fetch failed"))
            continue
        merge_proc = git("merge", "--squash", f"refs/upstream-pr/{pr_num}", check=False)
        if merge_proc.returncode != 0:
            git("reset", "--hard", "HEAD")
            skipped_new_prs.append((pr_num, "merge conflict"))
            continue
        if is_clean_empty_cherry_pick():
            skipped_new_prs.append((pr_num, "empty diff"))
            continue
        git(
            "commit",
            "-m",
            f"{title} (#{pr_num})",
            "-m",
            f"Upstream-PR: #{pr_num}",
        )
        added_new_prs.append(pr_num)

    for commit in kept_post_infra_commits:
        if not cherry_pick_or_skip_empty(commit, upstream_sha, args.fork_repo, args.dry_run, skipped_empty):
            return 1

    if git("diff", "--quiet", origin_dev_sha, "HEAD", check=False).returncode == 0 and (
        git("merge-base", "--is-ancestor", upstream_sha, origin_dev_sha, check=False).returncode == 0
    ):
        print("Resulting tree matches origin/dev; no push needed.")
        close_conflict_issues(args.fork_repo, args.dry_run)
        return 0

    if not args.skip_verify:
        verify_build()

    print(
        f"Summary: base={upstream_sha[:12]} dropped={dropped_prs} added_new={added_new_prs} "
        f"skipped_new={skipped_new_prs} empty_dropped={len(skipped_empty)}"
    )

    if args.dry_run:
        print("Dry-run enabled; skipping git push.")
        return 0

    git("push", f"--force-with-lease=refs/heads/{args.dev_branch}:{origin_dev_sha}", "origin", f"HEAD:refs/heads/{args.dev_branch}")
    close_conflict_issues(args.fork_repo, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
