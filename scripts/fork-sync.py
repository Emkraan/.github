#!/usr/bin/env python3
"""Sync an Emkraan fork with its upstream (fork-upstream-sync-standard.md).

Reads `.fork.json` at the repo root, finds the newest upstream release, and 3-way merges
it into the fork with the recorded base tag as the merge base. Works without shared
history (a squash-merged fork has none) because the base is named explicitly.

  fork-sync.py plan      print what would happen (JSON), change nothing
  fork-sync.py sync      create/push the upstream-sync/<tag> branch, open the PR, or on a
                         conflict open an agent:eir issue pointing at the marker branch
  fork-sync.py release   tag <upstream>-emkraan.<n> on the current head when .fork.json
                         base_tag has no release yet

Needs git, gh (GH_TOKEN) and the repo checked out with full history of main.
Exit codes: 0 ok or nothing to do, 2 conflicts reported, 1 error.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

MANIFEST = ".fork.json"


def sh(
    *cmd: str, check: bool = True, cwd: str | None = None, inp: str | None = None
) -> str:
    r = subprocess.run(
        cmd, capture_output=True, text=True, cwd=cwd, input=inp, check=False
    )
    if check and r.returncode != 0:
        sys.exit(f"command failed: {' '.join(cmd)}\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip() if r.returncode == 0 else (r.stdout + r.stderr).strip()


def load() -> dict:
    m = json.loads(Path(MANIFEST).read_text())
    for k in ("upstream", "base_tag"):
        if not m.get(k):
            sys.exit(f"{MANIFEST}: missing {k}")
    m.setdefault("track", "release")
    m.setdefault("tag_pattern", r"^v?\d+(\.\d+)*$")
    m.setdefault("version_scheme", "{upstream}-emkraan.{n}")
    m.setdefault("eir_label", "agent:eir")
    m.setdefault("sync_branch_prefix", "upstream-sync/")
    return m


def latest_upstream(m: dict) -> str:
    up = m["upstream"]
    if m["track"] == "release":
        return sh("gh", "api", f"repos/{up}/releases/latest", "--jq", ".tag_name")
    tags = sh("gh", "api", f"repos/{up}/tags?per_page=100", "--jq", ".[].name").split()
    pat = re.compile(m["tag_pattern"])
    tags = [t for t in tags if pat.match(t)]
    if not tags:
        sys.exit("no upstream tag matches tag_pattern")
    return tags[0]


def fetch_tag(m: dict, tag: str) -> str:
    sh(
        "git",
        "fetch",
        "--no-tags",
        "--depth=1",
        f"https://github.com/{m['upstream']}.git",
        f"refs/tags/{tag}:refs/upstream/{tag}",
    )
    return sh("git", "rev-parse", f"refs/upstream/{tag}^{{commit}}")


def plan(m: dict) -> dict:
    latest = latest_upstream(m)
    return {
        "upstream": m["upstream"],
        "base_tag": m["base_tag"],
        "latest": latest,
        "behind": latest != m["base_tag"],
    }


def open_pr_exists(branch: str) -> bool:
    out = sh(
        "gh",
        "pr",
        "list",
        "--head",
        branch,
        "--state",
        "open",
        "--json",
        "number",
        "--jq",
        "length",
    )
    return out not in ("", "0")


def sync(m: dict) -> int:
    p = plan(m)
    print(json.dumps(p))
    if not p["behind"]:
        return 0
    tag = p["latest"]
    branch = f"{m['sync_branch_prefix']}{tag}"
    if open_pr_exists(branch):
        print(f"sync PR for {tag} already open")
        return 0
    base = fetch_tag(m, m["base_tag"])
    new = fetch_tag(m, tag)
    head = sh("git", "rev-parse", "HEAD")
    r = subprocess.run(
        [
            "git",
            "merge-tree",
            "--write-tree",
            "--name-only",
            f"--merge-base={base}",
            head,
            new,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = r.stdout.splitlines()
    tree = lines[0] if lines else ""
    conflicted = lines[1:] if r.returncode == 1 else []
    if r.returncode not in (0, 1) or not tree:
        sys.exit(f"merge-tree failed: {r.stdout}\n{r.stderr}")
    if os.environ.get("FORK_SYNC_DRY") == "1":
        print(
            json.dumps(
                {"tree": tree, "conflicted": conflicted, "clean": not conflicted}
            )
        )
        return 2 if conflicted else 0
    msg = f"chore(upstream): sync to {m['upstream']} {tag}"
    commit = sh("git", "commit-tree", tree, "-p", head, "-p", new, "-m", msg)
    sh("git", "checkout", "-q", "-B", branch, commit)
    # record the new base in the manifest
    m2 = json.loads(Path(MANIFEST).read_text())
    m2["base_tag"] = tag
    Path(MANIFEST).write_text(json.dumps(m2, indent=2) + "\n")
    cl = Path("CHANGELOG.md")
    if cl.exists() and "## Unreleased" in cl.read_text():
        t = cl.read_text().replace(
            "## Unreleased",
            f"## Unreleased\n\n### Changed\n- Synced with upstream {tag}.",
            1,
        )
        cl.write_text(t)
    sh("git", "add", "-A")
    sh(
        "git",
        "-c",
        "user.name=emkraan-fork-sync",
        "-c",
        "user.email=fork-sync@emkraan.com",
        "commit",
        "-q",
        "-m",
        f"chore(upstream): record base {tag}"
        if not conflicted
        else f"wip(upstream): conflict markers for {tag}",
    )
    sh(
        "git",
        "push",
        "-q",
        "--force-with-lease",
        "origin",
        f"HEAD:refs/heads/{branch}",
        check=False,
    )
    notes = f"https://github.com/{m['upstream']}/releases/tag/{tag}"
    if conflicted:
        body = (
            f"Upstream {m['upstream']} released {tag}; merging it into this fork conflicts in:\n\n"
            + "\n".join(f"- `{c}`" for c in conflicted)
            + f"\n\nBranch `{branch}` holds the merge with conflict markers committed. Resolve the markers keeping the fork's "
            "additions listed in NOTICE, keep upstream's changes, make the repo's CI pass, and open a PR from the branch "
            f"with `No issue:` or `Refs #<this issue>`. Upstream release notes: {notes}\n\n"
            "Reproduce: `python3 fork-sync.py sync` from the Emkraan/.github scripts directory."
        )
        title = f"Upstream sync to {tag} has conflicts"
        existing = sh(
            "gh",
            "issue",
            "list",
            "--state",
            "open",
            "--search",
            f'"{title}" in:title',
            "--json",
            "number",
            "--jq",
            "length",
        )
        if existing in ("", "0"):
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
                f.write(body)
            sh(
                "gh",
                "issue",
                "create",
                "--title",
                title,
                "--body-file",
                f.name,
                "--label",
                m["eir_label"],
            )
        print(f"conflicts in {len(conflicted)} file(s): reported")
        return 2
    body = (
        f"Merges upstream {m['upstream']} {tag} into the fork, with {m['base_tag']} as the merge base. "
        f"Clean merge, no conflicts. Release notes: {notes}\n\n"
        "After merge the fork-release job tags the next `-emkraan.N` release.\n\nNo issue: automated upstream sync."
    )
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(body)
    sh(
        "gh",
        "pr",
        "create",
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        msg,
        "--body-file",
        f.name,
    )
    return 0


def release(m: dict) -> int:
    base = m["base_tag"]
    prefix = m["version_scheme"].split("{n}")[0].replace("{upstream}", base)
    tags = sh(
        "git", "ls-remote", "--tags", "origin", f"refs/tags/{prefix}*"
    ).splitlines()
    n = 1 + len([t for t in tags if t.strip()])
    new = m["version_scheme"].replace("{upstream}", base).replace("{n}", str(n))
    print(new)
    if tags and os.environ.get("FORK_RELEASE_FORCE") != "1":
        # a release for this base already exists; only cut another when asked (own patch change)
        print(f"release exists for base {base}; set FORK_RELEASE_FORCE=1 to cut {new}")
        return 0
    sh("git", "tag", "-a", new, "-m", new)
    sh("git", "push", "origin", f"refs/tags/{new}")
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("plan", "sync", "release"):
        print(__doc__)
        return 1
    m = load()
    if sys.argv[1] == "plan":
        print(json.dumps(plan(m), indent=2))
        return 0
    return sync(m) if sys.argv[1] == "sync" else release(m)


if __name__ == "__main__":
    raise SystemExit(main())
