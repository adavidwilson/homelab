#!/usr/bin/env python3
"""Record or revoke a root-only approval for one specific commit.

The deploy user (and the Hermes VM) must not be able to record approvals:
this command requires real uid 0 and is deliberately not in sudoers.
"""

import argparse
import os
import re
import sys
import time
from pathlib import Path

STATE_DIR = Path("/var/lib/homelab")
KINDS = ("manual-mgmt", "destructive")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def approval_file(kind, commit, state_dir=STATE_DIR):
    if kind not in KINDS:
        raise ValueError(f"unknown approval kind: {kind}")
    if not SHA_RE.match(commit or ""):
        raise ValueError(f"invalid commit: {commit!r}")
    return Path(state_dir) / "approvals" / kind / f"{commit}.approved"


def record_approval(kind, commit, state_dir=STATE_DIR):
    path = approval_file(kind, commit, state_dir)
    approvals = Path(state_dir) / "approvals"
    approvals.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(approvals, 0o700)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        commit + "\n" + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n"
    )
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def revoke_approval(kind, commit, state_dir=STATE_DIR):
    path = approval_file(kind, commit, state_dir)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return path


def main(argv=None):
    if os.geteuid() != 0:
        print("homelab_approve.py must be run as root", file=sys.stderr)
        return 1
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=KINDS)
    ap.add_argument("commit")
    ap.add_argument("--revoke", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.revoke:
            path = revoke_approval(args.kind, args.commit)
            print(f"revoked {path}")
        else:
            path = record_approval(args.kind, args.commit)
            print(f"recorded {path}")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
