#!/usr/bin/env python3
"""Roll back a recorded change: delete only created instances, restore state,
baseline configuration, snapshots, Caddy data, Git refs and applied commit."""

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, "/usr/local/lib/homelab-ops")
from lib import (  # noqa: E402
    APPLIED,
    BARE,
    CHANGES,
    LOCK,
    PROTECTED,
    REPO,
    SHA_RE,
    STATE,
    STATUS,
    analyze_change,
    atomic_write_json,
    atomic_write_text,
    caddy_certs_from_tar,
    caddy_tar_bytes,
    git,
    git_out,
    guest_caddy_tree_hash,
    incus,
    incus_config_get,
    incus_exists,
    incus_guests,
    log,
    read_applied_commit,
    run,
    sha256_bytes,
    sha256_file,
    state_guest_names,
    wait_guest_ready,
    wait_systemd_ready,
    write_applied_commit,
)

ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")


def systemctl(*args):
    return run(["systemctl"] + list(args), check=False)


def ensure_timers_paused():
    for t in ("homelab-reconcile.timer", "homelab-github-sync.timer"):
        if systemctl("cat", t).returncode == 0:
            systemctl("stop", t)
            systemctl("disable", t)


def clear_dirty_marker():
    """Clear the reconcile dirty marker only after a fully successful rollback."""
    try:
        (STATE / "reconcile-dirty").unlink()
    except FileNotFoundError:
        pass


def snapshot_exists(guest, snap):
    p = incus(
        ["snapshot", "list", guest, "--format", "csv", "-c", "n"], check=False
    )
    return snap in {line.strip() for line in p.stdout.splitlines() if line.strip()}


def validate_manifest(change_id):
    if not ID_RE.match(change_id):
        raise RuntimeError(f"invalid change id: {change_id!r}")
    change_dir = CHANGES / change_id
    manifest_path = change_dir / "manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"no manifest for change {change_id}")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("id") != change_id:
        raise RuntimeError("manifest id mismatch")
    if manifest.get("status") != "active" and manifest.get("status") != "rollback_failed":
        raise RuntimeError(
            f"change {change_id} status is {manifest.get('status')!r}, not active"
        )
    baseline = manifest.get("baseline_commit")
    change = manifest.get("change_commit")
    if not SHA_RE.match(baseline or "") or not SHA_RE.match(change or ""):
        raise RuntimeError("manifest has invalid commit ids")
    created = list(manifest.get("created_instances") or [])
    modified = list(manifest.get("modified_guests") or [])
    if len(set(created)) != len(created) or len(set(modified)) != len(modified):
        raise RuntimeError("manifest has duplicate guest names")
    if set(created) & set(modified):
        raise RuntimeError("manifest created/modified sets overlap")
    if PROTECTED & (set(created) | set(modified)):
        raise RuntimeError(
            f"refusing: manifest touches protected guest(s) {sorted(PROTECTED & (set(created) | set(modified)))}"
        )
    for name in created + modified:
        if not re.match(r"^[a-z0-9][a-z0-9-]*$", name):
            raise RuntimeError(f"invalid guest name in manifest: {name!r}")
    snapshots = manifest.get("snapshots") or {}
    if set(snapshots) != set(modified):
        raise RuntimeError("manifest snapshots do not match modified guests")
    sb = manifest.get("state_backup") or {}
    sb_path = Path(sb.get("path", ""))
    if change_dir not in sb_path.parents or not sb_path.exists():
        raise RuntimeError("state backup path is missing or outside change directory")
    if sha256_file(sb_path) != sb.get("sha256"):
        raise RuntimeError("state backup checksum mismatch")
    if "caddy" in modified:
        caddy = manifest.get("caddy") or {}
        tar_path = Path(caddy.get("tar_path", ""))
        if change_dir not in tar_path.parents or not tar_path.exists():
            raise RuntimeError("caddy backup path missing or outside change directory")
        if sha256_file(tar_path) != caddy.get("tar_sha256"):
            raise RuntimeError("caddy backup checksum mismatch")
    return change_dir, manifest, sb_path


def freeze_incus_config(name, *keys):
    values = {}
    for key in keys:
        values[key] = incus_config_get(name, key)
    return values


def main_impl(change_id, manifest_path, manifest, change_dir, state_backup):
    baseline = manifest["baseline_commit"]
    change = manifest["change_commit"]
    created = list(manifest.get("created_instances") or [])
    modified = list(manifest.get("modified_guests") or [])
    snapshots = manifest.get("snapshots") or {}

    head = git_out(["rev-parse", "HEAD"])
    if head not in (change, baseline):
        raise RuntimeError(
            f"working tree HEAD {head} is neither change {change} nor baseline {baseline}"
        )
    if git(["status", "--porcelain"]).stdout.strip():
        raise RuntimeError("working tree is dirty; refusing rollback")
    bare_main = git_out(["rev-parse", "refs/heads/main"], cwd=BARE)
    if bare_main not in (change, baseline):
        raise RuntimeError(
            f"bare main {bare_main} is neither change nor baseline; refusing rollback"
        )

    baseline_guests = state_guest_names(state_backup)
    for name in created:
        if name in baseline_guests:
            raise RuntimeError(f"created guest {name} is present in baseline state")
    for name in modified:
        if name not in baseline_guests:
            raise RuntimeError(f"modified guest {name} is absent from baseline state")

    # Preflight all destructive/restorative targets before mutating anything.
    guests_now = incus_guests()
    for name in created:
        if name in guests_now:
            if name in baseline_guests:
                raise RuntimeError(f"refusing to delete baseline guest {name}")
            owner = incus_config_get(name, "user.homelab.owner")
            if owner != "opentofu":
                raise RuntimeError(
                    f"refusing to delete {name}: user.homelab.owner={owner!r}"
                )
    for name in modified:
        if name not in guests_now:
            raise RuntimeError(f"modified guest {name} is missing from host")
        if not snapshot_exists(name, snapshots[name]):
            raise RuntimeError(f"snapshot {snapshots[name]} missing on {name}")
    caddy_tar = None
    if "caddy" in modified:
        caddy_tar = Path(manifest["caddy"]["tar_path"]).read_bytes()
        if sha256_bytes(caddy_tar) != manifest["caddy"]["tar_sha256"]:
            raise RuntimeError("caddy backup changed during preflight")

    # 1. Delete ONLY instances recorded as created by this change.
    for name in created:
        if incus_exists(name):
            log(f"rollback {change_id}: deleting created instance {name}")
            incus(["delete", "--force", name], timeout=600)
            if incus_exists(name):
                raise RuntimeError(f"created instance {name} still exists after delete")

    # 2. Restore the baseline OpenTofu state (avoids prevent_destroy on Tofu).
    log(f"rollback {change_id}: restoring Tofu state")
    dst_state = REPO / "tofu" / "terraform.tfstate"
    tmp_state = dst_state.with_name("terraform.tfstate.rollback")
    shutil.copy2(state_backup, tmp_state)
    os.chmod(tmp_state, 0o600)
    tmp_state.replace(dst_state)
    if sha256_file(dst_state) != manifest["state_backup"]["sha256"]:
        raise RuntimeError("restored Tofu state checksum mismatch")

    # 3. Reset working repo, bare main, and applied commit to baseline.
    log(f"rollback {change_id}: resetting Git refs to {baseline}")
    branch = git_out(["rev-parse", "--abbrev-ref", "HEAD"])
    if branch == "HEAD":
        git(["checkout", "-B", "main", baseline])
    else:
        git(["reset", "--hard", baseline])
    git(["update-ref", "refs/remotes/origin/main", baseline])
    git(["update-ref", "refs/heads/main", baseline], cwd=BARE)
    git(["update-ref", "-d", "refs/heads/homelab-candidate"], cwd=BARE, check=False)
    write_applied_commit(baseline)

    # 4. Converge baseline OpenTofu config (only guests recorded as modified).
    log(f"rollback {change_id}: converging baseline OpenTofu config")
    run(
        [
            "/usr/bin/python3",
            str(REPO / "scripts" / "render_config.py"),
            "--homelab",
            str(REPO / "config" / "homelab.yaml"),
            "--site-env",
            str(REPO / "site.env"),
            "--out",
            str(REPO / "out" / "render"),
        ],
        timeout=120,
    )
    planfile = change_dir / "rollback-baseline.tfplan"
    p = run(
        [
            "tofu",
            "-chdir",
            str(REPO / "tofu"),
            "plan",
            "-input=false",
            "-no-color",
            "-var-file",
            str(REPO / "out" / "render" / "tofu.tfvars.json"),
            "-out",
            str(planfile),
        ],
        timeout=600,
        check=False,
    )
    if p.returncode != 0:
        raise RuntimeError(
            f"baseline tofu plan failed:\n{(p.stdout or '')[-2500:]}\n{(p.stderr or '')[-1500:]}"
        )
    show = run(
        ["tofu", "-chdir", str(REPO / "tofu"), "show", "-json", str(planfile)],
        timeout=300,
    ).stdout
    from lib import parse_plan_actions

    guests_plan, other_plan = parse_plan_actions(show)
    if other_plan:
        raise RuntimeError(f"baseline plan changes non-guest resources: {other_plan}")
    for name, acts in guests_plan.items():
        if name not in modified:
            raise RuntimeError(
                f"baseline plan touches unrecorded guest {name} ({acts}); refusing"
            )
        if acts != ["update"]:
            raise RuntimeError(
                f"baseline plan has non-update action for {name}: {acts}; refusing"
            )
    if guests_plan:
        log(f"rollback {change_id}: applying baseline config updates for {sorted(guests_plan)}")
        run(
            [
                "tofu",
                "-chdir",
                str(REPO / "tofu"),
                "apply",
                "-input=false",
                "-no-color",
                "-auto-approve",
                str(planfile),
            ],
            timeout=1200,
        )
        check = run(
            [
                "tofu",
                "-chdir",
                str(REPO / "tofu"),
                "plan",
                "-input=false",
                "-no-color",
                "-detailed-exitcode",
                "-var-file",
                str(REPO / "out" / "render" / "tofu.tfvars.json"),
            ],
            timeout=600,
            check=False,
        )
        if check.returncode == 2:
            raise RuntimeError(
                f"baseline config still has pending changes after apply:\n{(check.stdout or '')[-2500:]}"
            )
        if check.returncode != 0:
            raise RuntimeError(
                f"baseline plan verification failed:\n{(check.stderr or '')[-1500:]}"
            )

    # 5. Restore snapshots of modified guests.
    for name in modified:
        snap = snapshots[name]
        log(f"rollback {change_id}: restoring snapshot {name}@{snap}")
        incus(["stop", name, "--timeout", "60"], check=False, timeout=120)
        incus(["snapshot", "restore", name, snap], timeout=600)
        incus(["start", name], check=False, timeout=300)
        wait_guest_ready(name, timeout=180)
        wait_systemd_ready(name, timeout=180)
        if name == "caddy":
            last_err = ""
            for _ in range(15):
                stop_caddy = incus(
                    ["exec", "-T", "caddy", "--", "systemctl", "stop", "caddy"],
                    check=False,
                    timeout=120,
                )
                if stop_caddy.returncode == 0:
                    break
                last_err = (stop_caddy.stderr or stop_caddy.stdout or "").strip()
                time.sleep(2)
            else:
                raise RuntimeError(
                    f"could not stop caddy service before restoring data: {last_err[-500:]}"
                )
            incus(
                [
                    "exec",
                    "-T",
                    "caddy",
                    "--",
                    "sh",
                    "-c",
                    "rm -rf /var/lib/caddy && mkdir -p /var/lib/caddy && tar -C /var/lib -xf -",
                ],
                timeout=600,
                input_bytes=caddy_tar,
            )
            last_err = ""
            for _ in range(15):
                start_caddy = incus(
                    ["exec", "-T", "caddy", "--", "systemctl", "start", "caddy"],
                    check=False,
                    timeout=120,
                )
                if start_caddy.returncode == 0:
                    break
                last_err = (start_caddy.stderr or start_caddy.stdout or "").strip()
                time.sleep(2)
            else:
                raise RuntimeError(
                    f"could not start caddy service after restoring data: {last_err[-500:]}"
                )
            deadline = time.time() + 90
            while time.time() < deadline:
                p = incus(
                    ["exec", "-T", "caddy", "--", "systemctl", "is-active", "caddy"],
                    check=False,
                    timeout=30,
                )
                if p.returncode == 0 and p.stdout.strip() == "active":
                    break
                time.sleep(2)
            else:
                raise RuntimeError("caddy did not become active after restore")
            tree_after = guest_caddy_tree_hash("caddy")
            if tree_after != manifest["caddy"]["tree_sha256"]:
                raise RuntimeError(
                    f"caddy /var/lib/caddy changed after rollback: {tree_after} != {manifest['caddy']['tree_sha256']}"
                )
            new_tar = caddy_tar_bytes()
            before_shas = sorted(c["sha256"] for c in manifest["caddy"].get("certs", []))
            after_shas = sorted(c["sha256"] for c in caddy_certs_from_tar(new_tar))
            if before_shas != after_shas:
                raise RuntimeError("caddy certificate files changed after rollback")

    # 6. Health checks and status. Services restored from snapshots can take
    # a short while to become ready, so retry before declaring degraded.
    health = {}
    healthy = False
    for _ in range(30):
        p = run(
            ["/usr/bin/python3", str(REPO / "scripts" / "health_checks.py")],
            timeout=300,
            check=False,
        )
        try:
            health = json.loads(p.stdout)
        except Exception:  # noqa: BLE001
            health = {"health_checks_parse": "fail"}
        healthy = (
            p.returncode == 0
            and bool(health)
            and all(v == "pass" for v in health.values() if isinstance(v, str))
        )
        if healthy:
            break
        time.sleep(3)
    result = {
        "state": "rolled_back" if healthy else "rolled_back_degraded",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "step": "rollback",
        "change_id": change_id,
        "commit": baseline,
        "applied_commit": read_applied_commit(),
        "rolled_back_from": change,
        "health": health,
    }
    atomic_write_json(STATUS, result, mode=0o644)
    manifest["status"] = "rolled_back"
    manifest["rolled_back_at"] = result["updated_at"]
    manifest["rollback_health"] = health
    atomic_write_json(manifest_path, manifest, mode=0o600)
    print(json.dumps(result, indent=2))
    if not healthy:
        log(f"rollback {change_id}: incomplete (health degraded) state={result['state']}")
        raise SystemExit(1)
    clear_dirty_marker()
    log(f"rollback {change_id}: complete state={result['state']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("change_id")
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    lockf = LOCK.open("w")
    fcntl.flock(lockf, fcntl.LOCK_EX)
    manifest_path = change_dir = None
    manifest = None
    try:
        ensure_timers_paused()
        change_dir, manifest, state_backup = validate_manifest(args.change_id)
        manifest_path = change_dir / "manifest.json"
        main_impl(args.change_id, manifest_path, manifest, change_dir, state_backup)
    except Exception as exc:  # noqa: BLE001
        log(f"rollback {args.change_id}: FAILED: {exc}")
        if manifest_path and manifest is not None:
            manifest["status"] = "rollback_failed"
            manifest["error"] = str(exc)
            try:
                atomic_write_json(manifest_path, manifest, mode=0o600)
            except OSError:
                pass
        raise
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    main()
