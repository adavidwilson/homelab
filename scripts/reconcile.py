#!/usr/bin/env python3
"""Scheduled Git reconciliation for the homelab management guest.

Flow:
  1. Fetch the configured branch from origin (local bare repo).
  2. Fast-forward the working tree if there are changes (never discard local state).
  3. Validate configuration (render_config.py, tofu validate, ansible syntax).
  4. Generate an OpenTofu plan and classify changes.
  5. Refuse destructive plans (delete/replace) unless explicitly approved.
  6. Apply safe plans, run Ansible only for what changed, run health checks.
  7. Record status in /var/lib/homelab/reconcile-status.json and the journal.

The last fully applied commit is tracked in /var/lib/homelab/applied-commit.
A commit is only recorded as applied after OpenTofu apply and Ansible both
succeed, even when the plan is empty (for example a role-only change). Health
status is reported separately and never masks a failed or incomplete apply.
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MGMT_FILES = ROOT / "mgmt" / "files"
if str(MGMT_FILES) not in sys.path:
    sys.path.insert(0, str(MGMT_FILES))
import opslib

try:
    import yaml
except ImportError:  # pragma: no cover - management guest has python3-yaml
    yaml = None

REPO = Path("/srv/homelab")
STATE_DIR = Path("/var/lib/homelab")
APPLIED_COMMIT = STATE_DIR / "applied-commit"
DIRTY_MARKER = STATE_DIR / "reconcile-dirty"
LOCK = STATE_DIR / "reconcile.lock"
STATUS = STATE_DIR / "reconcile-status.json"
LOG = Path("/var/log/homelab/reconcile.log")
BRANCH = "main"
SAFE_ACTIONS = {"no-op", "create", "update", "read"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GUEST_ADDR_RE = re.compile(r'^incus_instance\.guest\["([^"]+)"\]$')

KNOWN_NO_ANSIBLE_FILES = opslib.KNOWN_NO_ANSIBLE_FILES
SHARED_ANSIBLE_FILES = opslib.SHARED_ANSIBLE_FILES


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


def read_applied_commit():
    return opslib.read_sha_file(APPLIED_COMMIT, SHA_RE)


def write_applied_commit(commit):
    opslib.write_sha_file(
        APPLIED_COMMIT, commit, SHA_RE, "refusing to record invalid applied commit"
    )


def dirty_marker_exists():
    return DIRTY_MARKER.exists()


def read_dirty_commit():
    return opslib.read_sha_file(DIRTY_MARKER, SHA_RE)


def write_dirty_marker(commit):
    opslib.write_sha_file(
        DIRTY_MARKER, commit, SHA_RE, "refusing to record invalid dirty commit"
    )


def clear_dirty_marker():
    opslib.clear_file(DIRTY_MARKER)


def approval_file(kind, commit):
    return opslib.approval_path(STATE_DIR, kind, commit, SHA_RE, invalid_is_none=True)


def has_approval(kind, commit):
    path = approval_file(kind, commit)
    if path is None:
        return False
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return False
    return bool(lines) and lines[0].strip() == commit


def consume_approval(kind, commit):
    path = approval_file(kind, commit)
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def write_status(state, **extra):
    extra.setdefault("applied_commit", read_applied_commit())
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


def plan_guest_actions(plan_json):
    plan = json.loads(plan_json)
    result = []
    for rc in plan.get("resource_changes", []) or []:
        m = GUEST_ADDR_RE.match(rc.get("address") or "")
        if not m:
            continue
        acts = (rc.get("change") or {}).get("actions") or []
        if acts == ["no-op"] or not acts:
            continue
        result.append({"name": m.group(1), "actions": acts})
    return result


def git_sync():
    run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "fetch",
            "--upload-pack=/usr/local/lib/homelab-ops/git-upload-pack-deploy",
            "origin",
            BRANCH,
        ],
        timeout=180,
    )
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


def _load_config_text(text):
    if yaml is None:
        raise RuntimeError("PyYAML is required for change classification")
    return yaml.safe_load(text) or {}


def _config_at(commit):
    return _load_config_text(run(["git", "show", f"{commit}:config/homelab.yaml"]))


def _render_commit_outputs(commit):
    return opslib.render_commit_outputs(commit, REPO)


def _scope_show_file(commit, path):
    return run(["git", "show", f"{commit}:{path}"])


def _scope_grep_key(head, key):
    return (
        subprocess.run(
            [
                "git",
                "grep",
                "-q",
                "-F",
                key,
                head,
                "--",
                "ansible/roles",
                "ansible/playbooks",
            ],
            cwd=str(REPO),
            check=False,
        ).returncode
        == 0
    )


def _scope_grep_files(head, key):
    return subprocess.run(
        ["git", "grep", "-l", "-F", key, head, "--", "ansible/roles"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=False,
    )


def compute_change_scope(base, head):
    """Classify changed files into Ansible targets and catalog effects."""
    return opslib.compute_scope(
        base,
        head,
        diff_files=lambda b, h: [
            line.strip()
            for line in run(["git", "diff", "--name-only", b, h]).splitlines()
            if line.strip()
        ],
        config_at=_config_at,
        render_outputs=_render_commit_outputs,
        show_file=_scope_show_file,
        grep_key=_scope_grep_key,
        grep_files=_scope_grep_files,
        load_yaml=_load_config_text,
        unknown_targets_none=True,
    )


def merge_scopes(first, second):
    """Merge two change scopes; target sets are unioned when scoped."""
    merged = {
        "shared_all": bool(first.get("shared_all") or second.get("shared_all")),
        "manual_mgmt": bool(first.get("manual_mgmt") or second.get("manual_mgmt")),
        "catalog_changed": bool(
            first.get("catalog_changed") or second.get("catalog_changed")
        ),
        "created_from_catalog": set(first.get("created_from_catalog") or set())
        | set(second.get("created_from_catalog") or set()),
        "modified_from_catalog": set(first.get("modified_from_catalog") or set())
        | set(second.get("modified_from_catalog") or set()),
        "removed_from_catalog": set(first.get("removed_from_catalog") or set())
        | set(second.get("removed_from_catalog") or set()),
        "notes": [],
        "targets": set(),
    }
    for note in list(first.get("notes") or []) + list(second.get("notes") or []):
        if note not in merged["notes"]:
            merged["notes"].append(note)
    t1 = first.get("targets")
    t2 = second.get("targets")
    if t1 is None or t2 is None:
        merged["targets"] = None
    else:
        merged["targets"] = set(t1) | set(t2)
    return merged


def change_summary(scope):
    return {
        "shared_all": bool(scope.get("shared_all")),
        "targets": sorted(scope["targets"])
        if scope.get("targets") is not None
        else "all",
        "manual_mgmt": bool(scope.get("manual_mgmt")),
        "created": sorted(scope.get("created_from_catalog") or []),
        "modified": sorted(scope.get("modified_from_catalog") or []),
        "removed": sorted(scope.get("removed_from_catalog") or []),
        "notes": list(scope.get("notes") or []),
    }


def write_health_status(commit, changed=False, changes=None, applied_commit=None):
    try:
        out = run(["/usr/bin/python3", "scripts/health_checks.py"], timeout=300)
        health = json.loads(out)
        healthy = all(v == "pass" for v in health.values() if isinstance(v, str))
        write_status(
            "healthy" if healthy else "degraded",
            step="health",
            commit=commit,
            changed=changed,
            changes=changes or [],
            applied_commit=applied_commit or commit,
            health=health,
        )
        return 0 if healthy else 1
    except Exception as exc:  # noqa: BLE001 - record any failure and keep running
        write_status(
            "error",
            step="health",
            commit=commit,
            applied_commit=applied_commit,
            changed=changed,
            changes=changes or [],
            message=str(exc),
        )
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
        applied = read_applied_commit()
        try:
            commit, changed = git_sync()
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error", step="git-fetch", applied_commit=applied, message=str(exc)
            )
            return 1

        # If git_sync checked out a commit that changes this script, re-exec it
        # so the candidate's own scoping logic is used before applying anything.
        if (
            changed
            and commit != applied
            and os.environ.get("HOMELAB_RECONCILE_REEXEC") != commit
        ):
            env = os.environ.copy()
            env["HOMELAB_RECONCILE_REEXEC"] = commit
            os.execve(
                sys.executable,
                [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                env,
            )

        dirty = dirty_marker_exists()
        dirty_commit = read_dirty_commit() if dirty else None
        if dirty and not dirty_commit:
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=applied,
                message="dirty marker contains an invalid commit; refusing to guess scope",
            )
            return 1

        needs_apply = args.force_plan or commit != applied or dirty
        if not needs_apply:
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
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="validate",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1
            return write_health_status(
                commit, changed=False, changes=[], applied_commit=applied
            )

        write_status("running", step="validate", commit=commit, applied_commit=applied)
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
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="validate",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        write_status("running", step="plan", commit=commit, applied_commit=applied)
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
            guest_actions = plan_guest_actions(plan_json)
            scope = compute_change_scope(applied, commit)
            for item in guest_actions:
                if (
                    any(a in ("create", "update") for a in item["actions"])
                    and scope.get("targets") is not None
                ):
                    scope["targets"].add(item["name"])
            if dirty_commit:
                scope = merge_scopes(scope, compute_change_scope(applied, dirty_commit))
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="plan",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        approved_destructive = False
        approved_manual_mgmt = False
        if destructive:
            if has_approval("destructive", commit):
                approved_destructive = True
            else:
                write_status(
                    "needs_approval",
                    step="plan",
                    commit=commit,
                    applied_commit=applied,
                    destructive=destructive,
                    changes=actions,
                    scope=change_summary(scope),
                    message="destructive OpenTofu changes require explicit approval; nothing applied",
                )
                return 0

        if scope.get("manual_mgmt"):
            if has_approval("manual-mgmt", commit):
                approved_manual_mgmt = True
            else:
                write_status(
                    "needs_manual_mgmt",
                    step="ansible",
                    commit=commit,
                    applied_commit=applied,
                    changes=actions,
                    scope=change_summary(scope),
                    message="management role changes require the separate hand-run mgmt step; nothing applied",
                )
                return 0

        # Keep the last good applied commit as the scoping baseline and mark
        # the working state dirty before mutating anything. On failure the
        # marker forces a retry (and blocks a false healthy no-op); it is
        # cleared only after Tofu and Ansible both succeed.
        try:
            write_dirty_marker(commit)
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        if actions:
            write_status(
                "running",
                step="apply",
                commit=commit,
                applied_commit=applied,
                changes=actions,
                scope=change_summary(scope),
            )
            try:
                state_src = REPO / "tofu" / "terraform.tfstate"
                if state_src.exists():
                    backup = (
                        STATE_DIR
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
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="apply",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1

        targets = scope.get("targets")
        run_ansible = bool(scope.get("shared_all")) or bool(targets) or bool(actions)
        if run_ansible:
            write_status(
                "running",
                step="ansible",
                commit=commit,
                applied_commit=applied,
                changes=actions,
                scope=change_summary(scope),
            )
            cmd = [
                "ansible-playbook",
                "-i",
                "/srv/homelab/out/render/inventory/hosts.yml",
                "playbooks/site.yml",
            ]
            if not scope.get("shared_all") and targets:
                cmd += ["--limit", ",".join(sorted(targets))]
            try:
                run(cmd, cwd=REPO / "ansible", timeout=3600)
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="ansible",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1

        if approved_destructive:
            consume_approval("destructive", commit)
        if approved_manual_mgmt:
            consume_approval("manual-mgmt", commit)
        try:
            write_applied_commit(commit)
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="record-applied",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1
        try:
            clear_dirty_marker()
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=commit,
                message=str(exc),
            )
            return 1

        write_status(
            "running",
            step="health",
            commit=commit,
            applied_commit=commit,
            changes=actions,
            scope=change_summary(scope),
        )
        return write_health_status(
            commit,
            changed=changed,
            changes=actions,
            applied_commit=commit,
        )
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    sys.exit(main())
