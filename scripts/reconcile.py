#!/usr/bin/env python3
"""Scheduled Git reconciliation for the homelab management guest.

Flow:
  1. Fetch the configured branch from origin (local bare repo or Gitea later).
  2. Fast-forward the working tree if there are changes (never discard local state).
  3. Validate configuration (render_config.py, tofu validate, ansible syntax).
  4. Generate an OpenTofu plan and classify changes.
  5. Refuse destructive plans (delete/replace) unless explicitly approved.
  6. Apply safe plans, run Ansible, run health checks.
  7. Record status in /var/lib/homelab/reconcile-status.json and the journal.

A failed Git fetch, invalid plan or failed deployment never destroys the
running homelab: destructive changes are never applied automatically.
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/srv/homelab")
LOCK = Path("/var/lib/homelab/reconcile.lock")
STATUS = Path("/var/lib/homelab/reconcile-status.json")
LOG = Path("/var/log/homelab/reconcile.log")
BRANCH = "main"
SAFE_ACTIONS = {"no-op", "create", "update", "read"}


def log(msg):
    line = time.strftime("[%Y-%m-%dT%H:%M:%SZ] ", time.gmtime()) + msg
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def run(cmd, cwd=REPO, timeout=1800, capture=True):
    p = subprocess.run(
        cmd,
        cwd=str(cwd),
        check=False,
        text=True,
        capture_output=capture,
        timeout=timeout,
    )
    if p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n{(p.stdout or '')[-1500:]}\n{(p.stderr or '')[-1500:]}"
        )
    return p.stdout if capture else ""


def write_status(state, **extra):
    data = {
        "state": state,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **extra,
    }
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(STATUS)
    log(f"status={state} {json.dumps(extra, sort_keys=True)}")


def classify_plan(plan_json):
    plan = json.loads(plan_json)
    changes = plan.get("resource_changes", []) or []
    actions = []
    destructive = []
    for rc in changes:
        change = rc.get("change") or {}
        acts = change.get("actions") or []
        if acts == ["no-op"] or not acts:
            continue
        actions.append({"address": rc.get("address"), "actions": acts})
        if any(a not in SAFE_ACTIONS for a in acts):
            destructive.append({"address": rc.get("address"), "actions": acts})
    return actions, destructive


def git_sync():
    run(["git", "fetch", "origin", BRANCH], timeout=180)
    local = run(["git", "rev-parse", "HEAD"]).strip()
    remote = run(["git", "rev-parse", f"origin/{BRANCH}"]).strip()
    if local == remote:
        return local, False
    status = run(["git", "status", "--porcelain"]).strip()
    if status:
        raise RuntimeError(
            "working tree has uncommitted changes; refusing to fast-forward"
        )
    run(["git", "merge", "--ff-only", f"origin/{BRANCH}"], timeout=180)
    return remote, True


def write_health_status(commit, changed=False, changes=None):
    try:
        out = run(["python3", "scripts/health_checks.py"], timeout=300)
        health = json.loads(out)
        healthy = all(v == "pass" for v in health.values() if isinstance(v, str))
        write_status(
            "healthy" if healthy else "degraded",
            step="health",
            commit=commit,
            changed=changed,
            changes=changes or [],
            health=health,
        )
        return 0 if healthy else 1
    except Exception as exc:  # noqa: BLE001 - record any failure and keep running
        write_status("error", step="health", commit=commit, message=str(exc))
        return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--once", action="store_true", help="run one reconciliation pass (timer mode)"
    )
    ap.add_argument(
        "--force-plan", action="store_true", help="run plan even when Git is unchanged"
    )
    args = ap.parse_args()

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lockf = LOCK.open("w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another reconciliation run holds the lock; exiting")
        return 0

    try:
        try:
            commit, changed = git_sync()
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="git-fetch", message=str(exc))
            return 1

        if not changed and not args.force_plan:
            # Still validate configuration and run health checks; no apply needed.
            try:
                run(
                    [
                        "python3",
                        "scripts/render_config.py",
                        "--homelab",
                        "config/homelab.yaml",
                        "--site-env",
                        "site.env",
                        "--out",
                        "out/render",
                    ],
                    timeout=120,
                )
            except Exception as exc:  # noqa: BLE001 - record any failure and keep running
                write_status("error", step="validate", commit=commit, message=str(exc))
                return 1
            return write_health_status(commit, changed=False, changes=[])

        write_status("running", step="validate", commit=commit)
        try:
            run(
                [
                    "python3",
                    "scripts/render_config.py",
                    "--homelab",
                    "config/homelab.yaml",
                    "--site-env",
                    "site.env",
                    "--out",
                    "out/render",
                ],
                timeout=120,
            )
            run(["tofu", "-chdir=tofu", "validate", "-no-color"], timeout=300)
            run(
                [
                    "ansible-playbook",
                    "--syntax-check",
                    "-i",
                    "/srv/homelab/out/render/inventory/hosts.yml",
                    "playbooks/site.yml",
                ],
                cwd=REPO / "ansible",
                timeout=300,
            )
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="validate", commit=commit, message=str(exc))
            return 1

        write_status("running", step="plan", commit=commit)
        planfile = Path("/var/lib/homelab/reconcile.tfplan")
        try:
            run(
                [
                    "tofu",
                    "-chdir=tofu",
                    "plan",
                    "-input=false",
                    "-no-color",
                    "-var-file=/srv/homelab/out/render/tofu.tfvars.json",
                    "-out",
                    str(planfile),
                ],
                timeout=600,
            )
            plan_json = run(
                ["tofu", "-chdir=tofu", "show", "-json", str(planfile)], timeout=300
            )
            actions, destructive = classify_plan(plan_json)
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="plan", commit=commit, message=str(exc))
            return 1

        if destructive:
            write_status(
                "needs_approval",
                step="plan",
                commit=commit,
                destructive=destructive,
                changes=actions,
                message="destructive OpenTofu changes require explicit approval; nothing applied",
            )
            return 0

        if not actions:
            return write_health_status(commit, changed=changed, changes=[])

        write_status("running", step="apply", commit=commit, changes=actions)
        try:
            # Back up state before applying changes.
            state_src = REPO / "tofu" / "terraform.tfstate"
            if state_src.exists():
                backup = (
                    REPO
                    / ".."
                    / "var"
                    / "lib"
                    / "homelab"
                    / "state-backups"
                    / (
                        "terraform.tfstate."
                        + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                    )
                )
                backup.parent.mkdir(parents=True, exist_ok=True)
                backup.write_bytes(state_src.read_bytes())
                os.chmod(backup, 0o600)
            run(
                [
                    "tofu",
                    "-chdir=tofu",
                    "apply",
                    "-input=false",
                    "-no-color",
                    "-auto-approve",
                    str(planfile),
                ],
                timeout=1800,
            )
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="apply", commit=commit, message=str(exc))
            return 1

        write_status("running", step="ansible", commit=commit)
        try:
            run(
                [
                    "ansible-playbook",
                    "-i",
                    "/srv/homelab/out/render/inventory/hosts.yml",
                    "playbooks/site.yml",
                ],
                cwd=REPO / "ansible",
                timeout=3600,
            )
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="ansible", commit=commit, message=str(exc))
            return 1

        write_status("running", step="health", commit=commit)
        try:
            out = run(["python3", "scripts/health_checks.py"], timeout=300)
            health = json.loads(out)
            healthy = all(v == "pass" for v in health.values() if isinstance(v, str))
            write_status(
                "healthy" if healthy else "degraded",
                step="health",
                commit=commit,
                changed=changed,
                changes=actions,
                health=health,
            )
            return 0 if healthy else 1
        except Exception as exc:  # noqa: BLE001 - record any failure and keep running
            write_status("error", step="health", commit=commit, message=str(exc))
            return 1
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    sys.exit(main())
