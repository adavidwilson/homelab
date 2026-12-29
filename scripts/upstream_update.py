#!/usr/bin/env python3
"""Rebase the local IncusOS patch stack onto a newer upstream revision.

The local modifications live in ``patches/*.patch`` and apply to the commit
pinned in ``upstream.lock``.  Updating upstream means replaying those patches
as a commit stack on the new revision, exporting the resolved stack back into
``patches/`` and bumping the lock.  Conflicts leave a real git worktree in
``out/cache/upstream-update/repo`` with a rebase in progress so they can be
resolved with ordinary git commands, then ``--resume`` finishes the job.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "upstream.lock"
PATCH_DIR = ROOT / "patches"
MIRROR = ROOT / "out" / "cache" / "upstream.git"
STATE_DIR = ROOT / "out" / "cache" / "upstream-update"
REPO = STATE_DIR / "repo"
STATE = STATE_DIR / "state.json"
BRANCH = "atlas"
DEFAULT_REF = "origin/main"
SCRATCH_NAME = "Atlas Upstream Update"
SCRATCH_EMAIL = "atlas-upstream@localhost"

COMMIT_TRAILERS = (
    "Co-authored-by: Hermes Agent <hermes@adavidwilson.com>\n"
    "Assisted-by: Hermes Agent\n"
)


def run(argv: list[str], *, cwd: Path | None = None, check: bool = True):
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"{' '.join(argv)} failed" + (f":\n{detail}" if detail else "")
        )
    return proc


def git(repo: Path, *args: str, check: bool = True):
    return run(["git", "-C", str(repo), *args], check=check)


def git_bytes(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed:\n{proc.stderr.decode(errors='replace')}"
        )
    return proc.stdout


def read_lock(path: Path = LOCK) -> dict[str, str]:
    data: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()
    if "UPSTREAM_COMMIT" not in data:
        raise RuntimeError(f"{path} does not define UPSTREAM_COMMIT")
    return data


def write_lock(commit: str, date: str, path: Path = LOCK) -> None:
    lines = path.read_text().splitlines(keepends=True)
    seen_commit = False
    seen_date = False
    out: list[str] = []
    for line in lines:
        if line.startswith("UPSTREAM_COMMIT="):
            line = f"UPSTREAM_COMMIT={commit}\n"
            seen_commit = True
        elif line.startswith("UPSTREAM_DATE="):
            line = f"UPSTREAM_DATE={date}\n"
            seen_date = True
        out.append(line)
    if not seen_commit:
        out.append(f"UPSTREAM_COMMIT={commit}\n")
    if not seen_date:
        out.append(f"UPSTREAM_DATE={date}\n")
    path.write_text("".join(out))


def patch_files() -> list[Path]:
    files = sorted(PATCH_DIR.glob("*.patch"))
    if not files:
        raise RuntimeError(f"no patches found in {PATCH_DIR}")
    return files


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return slug or "patch"


def ensure_mirror(url: str) -> None:
    if not (MIRROR / "HEAD").exists():
        MIRROR.parent.mkdir(parents=True, exist_ok=True)
        run(
            [
                "git",
                "clone",
                "--bare",
                "--filter=blob:none",
                "--quiet",
                url,
                str(MIRROR),
            ]
        )
    proc = git(
        MIRROR,
        "fetch",
        "--quiet",
        "--prune",
        "origin",
        "+refs/heads/*:refs/remotes/origin/*",
        "+refs/tags/*:refs/tags/*",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"fetching {url} failed:\n{proc.stderr.strip()}")


def resolve_target(args: argparse.Namespace) -> str:
    if args.commit:
        ref = args.commit
    else:
        ref = args.ref
    if ref in ("main", "master"):
        ref = f"origin/{ref}"
    proc = git(MIRROR, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"cannot resolve upstream revision {ref!r} in {MIRROR}:\n"
            f"{proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def commit_date(commit: str) -> str:
    return git(MIRROR, "show", "-s", "--format=%cs", commit).stdout.strip()


def git_path(rel: str) -> Path:
    out = git(REPO, "rev-parse", "--git-path", rel).stdout.strip()
    path = Path(out)
    if not path.is_absolute():
        path = REPO / path
    return path


def rebase_in_progress() -> bool:
    if not (REPO / ".git").exists():
        return False
    return git_path("rebase-merge").exists() or git_path("rebase-apply").exists()


def remove_stack() -> None:
    if (REPO / ".git").exists():
        git(MIRROR, "worktree", "remove", "--force", str(REPO), check=False)
    if REPO.exists():
        shutil.rmtree(REPO)
    git(MIRROR, "worktree", "prune", check=False)
    git(MIRROR, "branch", "-D", BRANCH, check=False)


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2) + "\n")


def load_state() -> dict:
    if not STATE.exists():
        raise RuntimeError(
            "no upstream update state found; run the update first "
            "(only --resume/--export use the saved stack)"
        )
    return json.loads(STATE.read_text())


def create_stack(old_commit: str, files: list[Path]) -> None:
    remove_stack()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    git(MIRROR, "worktree", "add", "--detach", str(REPO), old_commit)
    git(REPO, "config", "user.name", SCRATCH_NAME)
    git(REPO, "config", "user.email", SCRATCH_EMAIL)
    git(REPO, "switch", "-q", "-c", BRANCH)
    for path in files:
        git(REPO, "apply", "--whitespace=nowarn", str(path))
        git(REPO, "add", "-A")
        git(REPO, "commit", "-q", "-m", path.stem)


def start_rebase(old_commit: str, target: str) -> int:
    proc = git(
        REPO,
        "rebase",
        "--onto",
        target,
        old_commit,
        BRANCH,
        check=False,
    )
    if proc.returncode == 0:
        print("== rebase applied cleanly")
        return 0
    if rebase_in_progress():
        return 1
    raise RuntimeError(
        "git rebase failed:\n" + (proc.stderr or proc.stdout or "").strip()
    )


def report_conflict() -> None:
    files = [
        line
        for line in git(
            REPO, "diff", "--name-only", "--diff-filter=U"
        ).stdout.splitlines()
        if line
    ]
    subject = git(REPO, "log", "-1", "--format=%s", "REBASE_HEAD", check=False)
    patch = subject.stdout.strip() if subject.returncode == 0 else "unknown"
    print(f"== rebase stopped while replaying {patch}")
    for name in files:
        print(f"   conflict: {name}")
    print()
    print("Resolve the conflicts in the stack worktree:")
    print(f"  cd {REPO}")
    print("  # edit the conflicted files, then for each one:")
    print("  git add <file>")
    print("  GIT_EDITOR=true git rebase --continue")
    print("  # repeat until the rebase completes, then run:")
    print("  ./bin/mise run upstream:update -- --resume")


def export_stack(base: str, existing_names: list[str]) -> list[str]:
    commits = git(REPO, "rev-list", "--reverse", f"{base}..{BRANCH}").stdout.split()
    if not commits:
        raise RuntimeError(f"no patch commits found above {base}")

    names: list[str] = []
    for index, commit in enumerate(commits):
        subject = git(REPO, "log", "-1", "--format=%s", commit).stdout.strip()
        if index < len(existing_names):
            name = existing_names[index]
        elif re.match(r"^\d{4}-", subject):
            name = f"{subject}.patch"
        else:
            number = index + 1
            name = f"{number:04d}-{slugify(subject)}.patch"
        names.append(name)

        diff = git_bytes(REPO, "diff", f"{commit}^", commit)
        if not diff.strip():
            raise RuntimeError(f"patch commit {commit} has an empty diff")
        (PATCH_DIR / name).write_bytes(diff)
        print(f"   wrote patches/{name}")

    keep = set(names)
    for path in sorted(PATCH_DIR.glob("*.patch")):
        if path.name not in keep:
            print(f"   removing stale patches/{path.name}")
            path.unlink()

    return names


def verify() -> bool:
    print("== running scripts/validate_project.sh")
    proc = subprocess.run(
        ["bash", "scripts/validate_project.sh"],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        summary = [
            line for line in proc.stdout.splitlines() if "Validation summary" in line
        ]
        print("   " + (summary[-1] if summary else "validation passed"))
        return True
    lines = (proc.stdout + "\n" + proc.stderr).splitlines()
    print("\n".join(lines[-60:]))
    return False


def commit_changes(
    target: str, previous: str, upstream_count: int, was_clean: bool
) -> None:
    if not was_clean:
        print("!! working tree had uncommitted changes; skipping commit")
        return
    branch = f"upstream/incusos-{target[:8]}"
    existing = git(ROOT, "rev-parse", "--verify", branch, check=False)
    if existing.returncode == 0:
        print(f"!! branch {branch} already exists; skipping commit")
        return
    git(ROOT, "switch", "-q", "-c", branch)
    git(ROOT, "add", "-A", "--", "patches", "upstream.lock")
    short_prev = previous[:8]
    short_target = target[:8]
    message = (
        f"Update upstream IncusOS to {short_target}\n"
        "\n"
        f"Rebase the patch stack from {short_prev} onto {short_target} "
        f"({upstream_count} upstream commits), regenerate patches/*.patch and "
        "bump upstream.lock.\n"
        "\n"
        f"{COMMIT_TRAILERS}"
    )
    msg_file = STATE_DIR / "commit-message.txt"
    msg_file.write_text(message)
    git(ROOT, "commit", "-q", "-F", str(msg_file))
    print(f"== committed update on branch {branch}")


def finish(args: argparse.Namespace, state: dict, *, commit: bool) -> int:
    names = state.get("patches") or []
    names = export_stack(state["target"], names)
    write_lock(state["target"], state["target_date"])
    state["patches"] = names
    state["phase"] = "exported"
    save_state(state)

    if not args.no_verify and not verify():
        print("== verification failed; files updated but not committed")
        return 1

    if commit and not args.no_commit:
        commit_changes(
            state["target"],
            state["previous"],
            int(state.get("upstream_count", 0)),
            bool(state.get("clean", False)),
        )
    return 0


def check_target(old_commit: str, target: str, files: list[Path]) -> int:
    count = git(MIRROR, "rev-list", "--count", f"{old_commit}..{target}").stdout.strip()
    print(f"pinned: {old_commit[:8]}  target: {target[:8]}  ({count} commits behind)")
    if old_commit == target:
        print("already pinned to the target revision")
        return 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    scratch = STATE_DIR / "check"
    if scratch.exists():
        shutil.rmtree(scratch)
    git(MIRROR, "worktree", "add", "--detach", str(scratch), target)
    rc = 0
    try:
        for path in files:
            proc = git(scratch, "apply", "--whitespace=nowarn", str(path), check=False)
            if proc.returncode != 0:
                print(f"would conflict: patches/{path.name}")
                print(proc.stderr.strip())
                rc = 1
                break
            print(f"applies cleanly: patches/{path.name}")
    finally:
        git(MIRROR, "worktree", "remove", "--force", str(scratch), check=False)
    return rc


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Rebase patches/*.patch onto a newer upstream IncusOS revision and "
            "update upstream.lock."
        )
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="report upstream drift and whether the patches apply; change nothing",
    )
    ap.add_argument(
        "--commit",
        metavar="SHA",
        help="target upstream commit (default: origin/main)",
    )
    ap.add_argument(
        "--ref",
        default=DEFAULT_REF,
        help=f"target upstream ref (default: {DEFAULT_REF})",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="finish the update after resolving conflicts in the stack worktree",
    )
    ap.add_argument(
        "--export",
        action="store_true",
        help="regenerate patches/ from the current stack worktree only",
    )
    ap.add_argument(
        "--no-verify",
        action="store_true",
        help="skip scripts/validate_project.sh",
    )
    ap.add_argument(
        "--no-commit",
        action="store_true",
        help="leave the patch and lock changes uncommitted",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.resume or args.export:
        state = load_state()
        if rebase_in_progress():
            report_conflict()
            return 2
        return finish(args, state, commit=args.resume)

    lock = read_lock()
    previous = lock["UPSTREAM_COMMIT"]
    ensure_mirror(lock.get("UPSTREAM_URL", "https://github.com/lxc/incus-os.git"))
    target = resolve_target(args)

    files = patch_files()
    if args.check:
        return check_target(previous, target, files)

    if target == previous:
        print(f"already pinned to upstream {previous[:8]} ({commit_date(previous)})")
        return 0

    if rebase_in_progress():
        report_conflict()
        return 2

    upstream_count = int(
        git(MIRROR, "rev-list", "--count", f"{previous}..{target}").stdout.strip()
    )
    print(
        f"== updating upstream {previous[:8]} ({commit_date(previous)}) -> "
        f"{target[:8]} ({commit_date(target)}), {upstream_count} commits"
    )

    was_clean = not git(ROOT, "status", "--porcelain").stdout.strip()
    create_stack(previous, files)
    save_state(
        {
            "previous": previous,
            "target": target,
            "target_date": commit_date(target),
            "patches": [p.name for p in files],
            "upstream_count": upstream_count,
            "phase": "rebasing",
            "clean": was_clean,
        }
    )
    rc = start_rebase(previous, target)
    if rc == 1:
        save_state(
            {
                **load_state(),
                "phase": "conflict",
            }
        )
        report_conflict()
        return 2

    return finish(args, load_state(), commit=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
