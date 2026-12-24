#!/usr/bin/env python3
"""Pause reconciliation and record a rollback point for a candidate change."""

import argparse
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, "/usr/local/lib/homelab-ops")
from lib import (
    BARE,
    CHANGES,
    LOCK,
    PROTECTED,
    REPO,
    SHA_RE,
    STATE,
    analyze_change,
    atomic_write_json,
    caddy_certs_from_tar,
    caddy_tar_bytes,
    git,
    git_out,
    guest_caddy_tree_hash,
    incus,
    incus_exists,
    log,
    plan_commit,
    read_applied_commit,
    sha256_bytes,
    sha256_file,
    state_guest_names,
)

TIMERS = ["homelab-reconcile.timer", "homelab-github-sync.timer"]
ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")


def systemctl(*args):
    from lib import run

    return run(["systemctl"] + list(args), check=False)


def timer_state():
    state = {}
    for t in TIMERS:
        active = systemctl("is-active", t).stdout.strip()
        enabled = systemctl("is-enabled", t).stdout.strip()
        exists = systemctl("cat", t).returncode == 0
        state[t] = {
            "exists": exists,
            "active": active == "active",
            "enabled": enabled == "enabled",
        }
    return state


def pause_timers():
    state = timer_state()
    for t in TIMERS:
        if state[t]["exists"]:
            systemctl("stop", t)
            systemctl("disable", t)
    return state


def restore_timers(state):
    for t, st in state.items():
        if not st.get("exists"):
            continue
        if st.get("enabled"):
            systemctl("enable", t)
        if st.get("active"):
            systemctl("start", t)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("change_commit")
    ap.add_argument("--id", default=None)
    args = ap.parse_args()
    change = args.change_commit.strip()
    if not SHA_RE.match(change):
        raise SystemExit(f"invalid change commit: {change!r}")

    STATE.mkdir(parents=True, exist_ok=True)
    CHANGES.mkdir(parents=True, exist_ok=True)
    lockf = LOCK.open("w")
    import fcntl

    fcntl.flock(lockf, fcntl.LOCK_EX)

    timers_before = pause_timers()
    snapshots_created = []
    change_dir = None
    ok = False
    try:
        if git(["status", "--porcelain"]).stdout.strip():
            raise RuntimeError("working tree is dirty; refusing snapshot")
        base = read_applied_commit()
        if not base:
            raise RuntimeError("no applied-commit record; initialize baseline first")
        head = git_out(["rev-parse", "HEAD"])
        if head != base:
            raise RuntimeError(
                f"working tree HEAD {head} != applied commit {base}; refusing snapshot"
            )
        if change == base:
            raise RuntimeError("change commit equals baseline")
        if git(["cat-file", "-e", f"{change}^{{commit}}"], check=False).returncode != 0:
            # Candidate objects are published to a staging branch in the bare repo.
            for ref in ("refs/heads/homelab-candidate", "refs/heads/main"):
                if (
                    git(
                        ["cat-file", "-e", f"{change}^{{commit}}"], check=False
                    ).returncode
                    == 0
                ):
                    break
                git(
                    [
                        "fetch",
                        "--quiet",
                        "--upload-pack=/usr/local/lib/homelab-ops/git-upload-pack-deploy",
                        "origin",
                        f"{ref}:refs/remotes/origin/{ref.split('/')[-1]}",
                    ],
                    check=False,
                )
        if git(["cat-file", "-e", f"{change}^{{commit}}"], check=False).returncode != 0:
            raise RuntimeError(f"change commit {change} not found in {BARE}")
        if (
            git(["merge-base", "--is-ancestor", base, change], check=False).returncode
            != 0
        ):
            raise RuntimeError(f"baseline {base} is not an ancestor of change {change}")

        analysis = analyze_change(base, change)
        if analysis["manual_mgmt"]:
            raise RuntimeError("change touches the management role; stop and ask")
        if PROTECTED & analysis["targets"]:
            raise RuntimeError(
                f"change touches protected guest(s) {sorted(PROTECTED & analysis['targets'])}; stop and ask"
            )
        if analysis["removed"]:
            raise RuntimeError(
                f"change removes guest(s) {sorted(analysis['removed'])}; destructive changes require manual approval"
            )

        plan = plan_commit(change)
        if plan["other"]:
            raise RuntimeError(
                f"change alters non-guest OpenTofu resources {plan['other']}; refusing snapshot"
            )
        created = []
        modified_plan = []
        for name, acts in sorted(plan["guests"].items()):
            if acts == ["create"]:
                created.append(name)
            elif acts == ["update"]:
                modified_plan.append(name)
            else:
                raise RuntimeError(
                    f"unsupported/destructive plan action for guest {name}: {acts}"
                )

        baseline_guests = state_guest_names(REPO / "tofu" / "terraform.tfstate")
        for name in created:
            if name in baseline_guests:
                raise RuntimeError(
                    f"created guest {name} already exists in baseline state"
                )
            if incus_exists(name):
                raise RuntimeError(f"created guest {name} already exists on the host")
        for name in analysis["created"]:
            if name not in created:
                # e.g. deploy_test false in a non-test deployment; do not touch it.
                if name in baseline_guests:
                    continue
                raise RuntimeError(
                    f"catalog creates guest {name} but plan does not create it"
                )
        for name in modified_plan:
            if name not in baseline_guests:
                raise RuntimeError(
                    f"updated guest {name} is absent from baseline state"
                )

        modified = set(modified_plan)
        for name in analysis["targets"]:
            if name in created:
                continue
            if name not in baseline_guests:
                raise RuntimeError(
                    f"Ansible target {name} is not an existing baseline guest"
                )
            modified.add(name)
        modified -= set(created)
        if PROTECTED & set(created):
            raise RuntimeError("change creates a protected guest; stop and ask")
        if PROTECTED & modified:
            raise RuntimeError(
                f"change modifies protected guest(s) {sorted(PROTECTED & modified)}; stop and ask"
            )

        change_id = args.id or (
            time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + change[:8]
        )
        if not ID_RE.match(change_id):
            raise RuntimeError(f"invalid change id: {change_id!r}")
        change_dir = CHANGES / change_id
        if change_dir.exists():
            raise RuntimeError(f"change directory already exists: {change_dir}")
        change_dir.mkdir(mode=0o700)

        snapname = f"homelab-{change_id}"
        snapshots = {}
        for name in sorted(modified):
            if not incus_exists(name):
                raise RuntimeError(f"guest {name} does not exist for snapshot")
            existing = incus(
                ["snapshot", "list", name, "--format", "csv", "-c", "n"], check=False
            ).stdout.splitlines()
            if snapname in [line.strip() for line in existing if line.strip()]:
                raise RuntimeError(f"snapshot {snapname} already exists on {name}")
            incus(["snapshot", "create", name, snapname], timeout=600)
            snapshots[name] = snapname
            snapshots_created.append((name, snapname))

        state_src = REPO / "tofu" / "terraform.tfstate"
        if not state_src.exists():
            raise RuntimeError("OpenTofu state file is missing")
        state_backup = change_dir / "terraform.tfstate.baseline"
        shutil.copy2(state_src, state_backup)
        os.chmod(state_backup, 0o600)
        state_sha = sha256_file(state_backup)

        caddy_info = None
        if "caddy" in modified:
            tree_before = guest_caddy_tree_hash("caddy")
            if not tree_before:
                raise RuntimeError("could not hash caddy /var/lib/caddy before change")
            tar_bytes = caddy_tar_bytes()
            tar_path = change_dir / "caddy-var-lib-caddy.tar"
            tar_path.write_bytes(tar_bytes)
            os.chmod(tar_path, 0o600)
            caddy_info = {
                "tar_path": str(tar_path),
                "tar_sha256": sha256_bytes(tar_bytes),
                "tree_sha256": tree_before,
                "certs": caddy_certs_from_tar(tar_bytes),
            }

        manifest = {
            "id": change_id,
            "status": "active",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "baseline_commit": base,
            "change_commit": change,
            "created_instances": created,
            "modified_guests": sorted(modified),
            "snapshots": snapshots,
            "state_backup": {"path": str(state_backup), "sha256": state_sha},
            "caddy": caddy_info,
            "timers_before": timers_before,
            "analysis": {
                "files": analysis["files"],
                "targets": sorted(analysis["targets"]),
                "shared_all": analysis["shared_all"],
                "notes": analysis["notes"],
            },
            "plan_guest_actions": plan["guests"],
        }
        atomic_write_json(change_dir / "manifest.json", manifest, mode=0o600)
        log(
            f"snapshot {change_id}: baseline={base} change={change} "
            f"created={created} modified={sorted(modified)}"
        )
        ok = True
        print(json.dumps(manifest, indent=2))
    finally:
        if not ok:
            for name, snapname in reversed(snapshots_created):
                incus(["snapshot", "delete", name, snapname], check=False)
            if change_dir and change_dir.exists():
                shutil.rmtree(change_dir, ignore_errors=True)
            restore_timers(timers_before)
            log("snapshot failed; timers restored and snapshots cleaned")
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    main()
