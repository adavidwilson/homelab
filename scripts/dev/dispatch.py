#!/usr/bin/env python3
"""Dispatch a canonical task to the best available execution environment.

Policy (DESIGN.md D4): builder-first when a builder VM is reachable; otherwise
light-tier tasks run in the rootless dev container; heavy tasks fail fast with
an actionable message. Operator tasks run in the container with credentials
mounted. Root never runs repo toolchains on the host OS.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from builder import (
    BuilderError,
    guest_ssh_argv,
    load_state,
    push_repo,
    sync_durable,
)
from capabilities import podman_usable
from common import (
    ROOT,
    detect_package_manager,
    eprint,
    install_command,
    packages_for,
)
from env_build import build_image, image_exists, image_tag
from task_defs import TASKS, command_for, task_help, task_overview


class DispatchError(RuntimeError):
    pass


def builder_reachable(state: dict | None) -> bool:
    if not state or not state.get("ready"):
        return False
    try:
        proc = subprocess.run(
            guest_ssh_argv(state, ["true"]),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, BuilderError, OSError):
        return False


def podman_hint() -> str:
    pm = detect_package_manager()
    return install_command(pm, packages_for(pm)["podman"])


def choose_environment(
    tier: str, task: str, *, local: bool = False
) -> tuple[str, dict | None]:
    override = os.environ.get("HOMELAB_TARGET", "").strip().lower()
    if override and override not in ("builder", "container"):
        raise DispatchError(
            f"HOMELAB_TARGET must be 'builder' or 'container' (got {override!r})"
        )
    try:
        state = load_state()
    except BuilderError as exc:
        raise DispatchError(str(exc)) from exc
    podman_ok = podman_usable()

    if local:
        if override == "builder":
            raise DispatchError(
                f"task '{task}' must run in the local dev container because it edits the checkout"
            )
        if not podman_ok:
            raise DispatchError(
                f"task '{task}' needs the rootless dev container, but Podman is not usable on this client.\n"
                f"Install/verify: {podman_hint()}\n"
                "Run `bin/mise run doctor` for the full capability report."
            )
        return "container", state

    if tier == "operator":
        if override == "builder":
            raise DispatchError(
                "operator tasks need credentials and must run in the light container, not the ephemeral builder"
            )
        if not podman_ok:
            raise DispatchError(
                f"operator task '{task}' needs the rootless dev container, but Podman is not usable on this client.\n"
                f"Install/verify: {podman_hint()}\n"
                "Run `bin/mise run doctor` for the full capability report."
            )
        return "container", state

    if tier == "heavy":
        if override == "container":
            raise DispatchError(
                f"heavy task '{task}' cannot run in the light container; unset HOMELAB_TARGET or use a builder."
            )
        if not state:
            raise DispatchError(
                f"heavy task '{task}' needs a builder VM, and none is registered on this client.\n"
                "Create one with: bin/mise run builder:create --host <user@kvm-host|local>\n"
                "Run `bin/mise run doctor --host <target>` to verify the builder host prerequisites first."
            )
        if not builder_reachable(state):
            raise DispatchError(
                f"builder '{state.get('host')}' is not reachable for heavy task '{task}'.\n"
                "Inspect with `bin/mise run builder:status`; rebuild with "
                "`bin/mise run builder:destroy --force` + `builder:create`."
            )
        return "builder", state

    # light tier
    if override == "builder":
        if not state:
            raise DispatchError(
                "HOMELAB_TARGET=builder requested, but no builder is registered; "
                "run `bin/mise run builder:create --host <user@kvm-host|local>`."
            )
        if not builder_reachable(state):
            raise DispatchError(
                "HOMELAB_TARGET=builder requested, but the builder is unreachable; "
                "check `bin/mise run builder:status`."
            )
        return "builder", state
    if override == "container":
        if not podman_ok:
            raise DispatchError(
                f"HOMELAB_TARGET=container requested, but Podman is not usable.\nInstall/verify: {podman_hint()}"
            )
        return "container", state

    # auto: builder-first
    if state:
        if builder_reachable(state):
            return "builder", state
        if podman_ok:
            eprint(
                f"WARN: builder '{state.get('host')}' is unreachable; falling back to the local dev container "
                "(set HOMELAB_TARGET=builder to fail instead)."
            )
            return "container", state
        raise DispatchError(
            f"builder '{state.get('host')}' is unreachable and no local rootless container is available.\n"
            "Inspect: bin/mise run builder:status\n"
            f"Or install Podman: {podman_hint()}"
        )
    if podman_ok:
        return "container", state

    raise DispatchError(
        f"no execution environment is available for task '{task}' (light tier).\n"
        "  - builder VM: not created (run: bin/mise run builder:create --host <user@kvm-host|local>)\n"
        f"  - rootless Podman: not usable (install: {podman_hint()})\n"
        "Run `bin/mise run doctor` for the full capability matrix and exact prerequisites."
    )


def ensure_container_image() -> str:
    tag = image_tag()
    if not image_exists():
        print(f"== dev container image not found; building {tag}")
        rc = build_image(quiet=False)
        if rc != 0:
            raise DispatchError("failed to build the dev container image")
    return tag


def run_container(command: str, *, operator: bool, interactive: bool) -> int:
    tag = ensure_container_image()
    argv = ["podman", "run", "--rm"]
    if interactive:
        argv.append("-it" if sys.stdin.isatty() else "-i")
    argv += ["-v", f"{ROOT}:/workspace", "-w", "/workspace"]
    if operator:
        ssh_dir = Path.home() / ".ssh"
        if ssh_dir.is_dir():
            argv += ["-v", f"{ssh_dir}:/root/.ssh:ro"]
        else:
            eprint(f"WARN: {ssh_dir} not found; operator task may lack SSH credentials")
    argv += ["--env", "HOMELAB_ENV=container", tag, "bash", "-lc", command]
    if interactive:
        return subprocess.run(argv, check=False).returncode
    return subprocess.run(argv, check=False).returncode


def run_builder(state: dict, command: str, *, interactive: bool) -> int:
    print(
        f"== dispatching to builder ({state.get('host')}, port {state.get('guest_port')})"
    )
    push_repo(state)
    full = f"cd /home/builder/homelab && {command}"
    argv = guest_ssh_argv(state, ["bash", "-lc", full], tty=interactive)
    if interactive:
        rc = subprocess.run(argv, check=False).returncode
    else:
        rc = subprocess.run(argv, check=False).returncode
    sync_error: str | None = None
    try:
        sync_durable(state)
    except Exception as exc:  # noqa: BLE001 - report sync failure clearly
        sync_error = str(exc)
        eprint(f"WARN: automatic durable sync failed: {exc}")
    if sync_error and rc == 0:
        eprint(
            "ERROR: task succeeded on the builder but durable outputs were not synced; run `bin/mise run builder:sync`."
        )
        return 1
    return rc


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(task_overview())
        return 2
    if argv[0] in ("-h", "--help", "help"):
        if len(argv) > 1:
            target = argv[1]
            if target not in TASKS:
                eprint(
                    f"ERROR: unknown task {target!r}; available: {', '.join(sorted(TASKS))}"
                )
                return 2
            print(task_help(target))
            return 0
        print(task_overview())
        return 0
    task = argv[0]
    args = argv[1:]
    if task not in TASKS:
        eprint(f"ERROR: unknown task {task!r}; available: {', '.join(sorted(TASKS))}")
        return 2
    if any(a in ("-h", "--help") for a in args):
        print(task_help(task))
        return 0
    definition = TASKS[task]
    command = command_for(task, args)
    try:
        env, state = choose_environment(definition.tier, task, local=definition.local)
        if env == "container":
            return run_container(
                command,
                operator=definition.tier == "operator",
                interactive=definition.interactive,
            )
        assert state is not None
        return run_builder(state, command, interactive=definition.interactive)
    except DispatchError as exc:
        eprint(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
