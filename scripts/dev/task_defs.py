"""Canonical task definitions (thin wrappers over existing repo scripts)."""

from __future__ import annotations

import shlex
from dataclasses import dataclass


@dataclass(frozen=True)
class TaskDef:
    tier: str  # light | heavy | operator
    command: str
    description: str
    interactive: bool = False


SHELL_GLOBS = (
    "scripts/*.sh test/overlay/usr/local/lib/incusos-test/*.sh env/toolchain/*.sh"
)

LINT_SHELL = f"shellcheck {SHELL_GLOBS} && shfmt -i 2 -ci -d {SHELL_GLOBS}"
LINT_PYTHON = "ruff check . && ruff format --check ."
LINT_YAML = "yamllint -c .yamllint ansible config env seed tofu test"
LINT_ANSIBLE = "(cd ansible && ansible-lint)"
LINT_TOFU = (
    "(cd tofu && tofu fmt -check -recursive && "
    "tofu init -backend=false -input=false && tofu validate)"
)
LINT_MARKDOWN = (
    'markdownlint-cli2 "docs/*.md" "README.md" "AGENTS.md" '
    '"mgmt/README.md" "patches/README.md"'
)
LINT_ALL = (
    f"{LINT_SHELL} && {LINT_PYTHON} && {LINT_YAML} && {LINT_ANSIBLE} "
    f"&& {LINT_TOFU} && {LINT_MARKDOWN}"
)

RUFF_FROZEN_EXCLUDES = (
    "--exclude mgmt --exclude scripts/reconcile.py "
    "--exclude scripts/render_config.py --exclude scripts/health_checks.py"
)
FORMAT = (
    "shfmt -i 2 -ci -w "
    "scripts/*.sh test/overlay/usr/local/lib/incusos-test/*.sh env/toolchain/*.sh"
    f" && ruff format {RUFF_FROZEN_EXCLUDES} ."
    f" && ruff check --fix {RUFF_FROZEN_EXCLUDES} ."
)

TASKS: dict[str, TaskDef] = {
    # light tier
    "lint": TaskDef("light", LINT_ALL, "Run all linters"),
    "lint:shell": TaskDef("light", LINT_SHELL, "shellcheck + shfmt check"),
    "lint:python": TaskDef("light", LINT_PYTHON, "ruff check + format check"),
    "lint:yaml": TaskDef("light", LINT_YAML, "yamllint with repo config"),
    "lint:ansible": TaskDef("light", LINT_ANSIBLE, "ansible-lint"),
    "lint:tofu": TaskDef("light", LINT_TOFU, "OpenTofu fmt + validate"),
    "lint:markdown": TaskDef("light", LINT_MARKDOWN, "markdownlint-cli2"),
    "format": TaskDef("light", FORMAT, "Format shell + Python (frozen paths excluded)"),
    "test": TaskDef(
        "light",
        "bash scripts/validate_project.sh",
        "Host-side validation (syntax, unit tests, patches, Go tests, seed hygiene)",
    ),
    "setup": TaskDef(
        "light",
        "ansible-galaxy collection install -r ansible/requirements.yml",
        "Install Ansible collections in the environment",
    ),
    "secrets:check": TaskDef(
        "light",
        "python3 scripts/dev/secrets_check.py",
        "Validate required secrets/keys/site.env (never prints values)",
    ),
    "secrets:admin-cert": TaskDef(
        "light",
        "bash scripts/gen_admin_cert.sh",
        "Generate the operator admin client certificate pair in keys/",
    ),
    "env:shell": TaskDef(
        "light",
        "bash",
        "Interactive shell inside the light dev container (or builder)",
        interactive=True,
    ),
    # heavy tier (builder only)
    "build:image": TaskDef(
        "heavy", "bash scripts/build.sh", "Build production Wi-Fi IncusOS image"
    ),
    "build:test-image": TaskDef(
        "heavy",
        "bash scripts/build.sh --test",
        "Build test IncusOS image (probe + simulated AP)",
    ),
    "build:caddy": TaskDef(
        "heavy",
        "bash scripts/build_caddy.sh",
        "Build pinned deSEC-enabled Caddy binary",
    ),
    "dist:site": TaskDef(
        "heavy",
        "python3 scripts/make_site.py --mode real --out-prefix out/deploy/atlas --separate-seed",
        "Build deployment site images + SEED_DATA USB image",
    ),
    "test:e2e": TaskDef(
        "heavy",
        "bash scripts/validate_project.sh --e2e",
        "QEMU install/Wi-Fi E2E (requires a built test image)",
    ),
    "test:e2e:bootstrap": TaskDef(
        "heavy",
        "python3 scripts/test_bootstrap_e2e.py",
        "QEMU operator-bootstrap + A/B update/rollback E2E",
    ),
    # operator tier (light container with credentials)
    "bootstrap": TaskDef(
        "operator",
        "bash scripts/bootstrap.sh",
        "Operator bootstrap against atlas (HOST=...; frozen scripts unchanged)",
    ),
    "status": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-status",
        "Show management guest status (via deploy SSH)",
    ),
    "logs": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-logs",
        "Show management logs (optional line count)",
    ),
    "snapshot": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-snapshot",
        "Snapshot a candidate commit before applying (change-id/commit required)",
    ),
    "rollback": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-rollback",
        "Roll back a recorded change (change-id required)",
    ),
}


def command_for(task: str, args: list[str]) -> str:
    definition = TASKS[task]
    base = definition.command
    if task in ("build:image", "build:test-image"):
        if not args:
            return base
        if args[0].startswith("-"):
            return base + " " + shlex.join(args)
        version = args[0]
        rest = args[1:]
        cmd = f"{base} --version {shlex.quote(version)}"
        if rest:
            cmd += " " + shlex.join(rest)
        return cmd
    if task == "dist:site":
        version = args[0] if args and not args[0].startswith("-") else ""
        rest = args[1:] if args and not args[0].startswith("-") else args
        discover = (
            f"version={shlex.quote(version)}; "
            'if [ -z "$version" ]; then version="$(ls -1t out/images/incusos-wifi-*.img 2>/dev/null '
            "| grep -v -- '-test.img$' | head -n1 | sed -e 's#.*/incusos-wifi-##' -e 's#\\.img$##')\"; fi; "
            '[ -n "$version" ] || { echo "ERROR: no built production image in out/images; '
            'run build:image first or pass a version" >&2; exit 1; }; '
            f'python3 scripts/make_site.py --mode real --base-version "$version" '
            "--out-prefix out/deploy/atlas --separate-seed"
        )
        if rest:
            discover += " " + shlex.join(rest)
        return discover
    if args:
        return base + " " + shlex.join(args)
    return base
