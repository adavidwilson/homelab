#!/usr/bin/env python3
"""Fast-forward mgmt's local bare repo main from public GitHub main."""

import argparse
import fcntl
import sys

sys.path.insert(0, "/usr/local/lib/homelab-ops")
from lib import (
    BARE,
    GITHUB_URL,
    STATE,
    git,
    git_out,
    log,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    lock_path = STATE / "github-sync.lock"
    lockf = lock_path.open("w")
    fcntl.flock(lockf, fcntl.LOCK_EX)
    try:
        p = git(
            [
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                GITHUB_URL,
                "+refs/heads/main:refs/remotes/github/main",
            ],
            cwd=BARE,
            check=False,
        )
        if p.returncode != 0:
            log(f"github sync fetch failed: {(p.stderr or '').strip()[-500:]}")
            return 1
        cur = git_out(["rev-parse", "refs/heads/main"], cwd=BARE)
        new = git_out(["rev-parse", "refs/remotes/github/main"], cwd=BARE)
        if cur == new:
            if not args.quiet:
                log(f"github sync: main already at {new}")
            return 0
        cur_is_anc = (
            git(
                ["merge-base", "--is-ancestor", cur, new], cwd=BARE, check=False
            ).returncode
            == 0
        )
        new_is_anc = (
            git(
                ["merge-base", "--is-ancestor", new, cur], cwd=BARE, check=False
            ).returncode
            == 0
        )
        if cur_is_anc:
            git(["update-ref", "refs/heads/main", new], cwd=BARE)
            log(f"github sync: fast-forwarded main {cur} -> {new}")
            return 0
        if new_is_anc:
            if not args.quiet:
                log(
                    f"github sync: local main {cur} is ahead of GitHub {new}; keeping local"
                )
            return 0
        log(f"github sync: diverged local={cur} github={new}; refusing to move main")
        return 1
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    sys.exit(main())
