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
    usage: str = ""
    options: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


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
    "lint": TaskDef(
        "light",
        LINT_ALL,
        "Run all linters (shell, Python, YAML, Ansible, OpenTofu, Markdown)",
    ),
    "lint:shell": TaskDef(
        "light",
        LINT_SHELL,
        "shellcheck + shfmt check",
    ),
    "lint:python": TaskDef(
        "light",
        LINT_PYTHON,
        "ruff check + format check",
    ),
    "lint:yaml": TaskDef(
        "light",
        LINT_YAML,
        "yamllint with repo config",
    ),
    "lint:ansible": TaskDef(
        "light",
        LINT_ANSIBLE,
        "ansible-lint",
    ),
    "lint:tofu": TaskDef(
        "light",
        LINT_TOFU,
        "OpenTofu fmt + validate",
    ),
    "lint:markdown": TaskDef(
        "light",
        LINT_MARKDOWN,
        "markdownlint-cli2",
    ),
    "format": TaskDef(
        "light",
        FORMAT,
        "Format shell + Python (frozen Atlas paths excluded)",
    ),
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
        options=("--json  emit JSON results",),
        examples=("bin/mise run secrets:check",),
    ),
    "secrets:admin-cert": TaskDef(
        "light",
        "bash scripts/gen_admin_cert.sh",
        "Generate the operator admin client certificate pair in keys/",
    ),
    "env:shell": TaskDef(
        "light",
        "bash",
        "Interactive shell in the light dev environment (builder-first, or container)",
        interactive=True,
        examples=("bin/mise run env:shell",),
    ),
    # heavy tier (builder only)
    "build:image": TaskDef(
        "heavy",
        "bash scripts/build.sh",
        "Build production Wi-Fi IncusOS image",
        usage="[--] [VERSION] [SCRIPT_FLAGS...]",
        options=(
            "VERSION                  optional YYYYMMDDHHMM (default: UTC now)",
            "--images LIST            mkosi subimages (default: base incus debug gpu-support)",
            "--skip-apps              skip application artifact rebuild",
            "--clean                  remove and re-clone out/src/incus-os",
        ),
        examples=(
            "bin/mise run build:image -- 202612241200",
            "bin/mise run build:image -- --skip-apps",
        ),
    ),
    "build:test-image": TaskDef(
        "heavy",
        "bash scripts/build.sh --test",
        "Build test IncusOS image (probe + simulated AP)",
        usage="[--] [VERSION] [SCRIPT_FLAGS...]",
        options=(
            "VERSION                  optional YYYYMMDDHHMM (default: UTC now)",
            "--images LIST            mkosi subimages (default: base incus debug gpu-support)",
            "--skip-apps              skip application artifact rebuild",
            "--clean                  remove and re-clone out/src/incus-os",
        ),
        examples=("bin/mise run build:test-image -- 202612241200",),
    ),
    "build:caddy": TaskDef(
        "heavy",
        "bash scripts/build_caddy.sh",
        "Build pinned deSEC-enabled Caddy binary",
        examples=("bin/mise run build:caddy",),
    ),
    "build:caddy:clean": TaskDef(
        "heavy",
        "bash -c 'set -a; . versions.lock; podman rmi -f "
        '"localhost/homelab-caddy-builder:${CADDY_VERSION}" || true\'',
        "Remove the local Caddy builder image inside the environment",
        examples=("bin/mise run build:caddy:clean",),
    ),
    "dist:site": TaskDef(
        "heavy",
        "python3 scripts/make_site.py --mode real --out-prefix out/deploy/atlas --separate-seed",
        "Build deployment ISO/IMG + separate SEED_DATA USB image",
        usage="[--] [VERSION] [--mode base|test-wired|test-wifi|real] [--single-usb] [FLAGS...]",
        options=(
            "VERSION                  optional YYYYMMDDHHMM (default: latest production image)",
            "--mode NAME              seed mode: base, test-wired, test-wifi or real",
            "--single-usb             embed the seed in the base image instead of separate SEED_DATA",
            "--skip-iso / --skip-img  skip one output medium",
            "--allow-placeholder      allow placeholder seed values (tests)",
        ),
        examples=(
            "bin/mise run dist:site -- 202612241200",
            "bin/mise run dist:site -- 202612241200 --mode base",
            "bin/mise run dist:site -- 202612241200 --single-usb",
        ),
    ),
    "publish:update": TaskDef(
        "heavy",
        "python3 scripts/publish_update.py",
        "Publish a signed OS/app update into out/update-mirror/",
        usage="--version VERSION [OPTIONS]",
        options=(
            "--version VERSION        update version to publish (required)",
            "--mirror DIR             output mirror dir (default: out/update-mirror)",
            "--src DIR                build tree (default: out/src/incus-os)",
            "--channel NAME           update channel (default: custom)",
            "--origin NAME            update channel origin",
            "--no-os                  publish only application artifacts",
            "--no-secureboot          omit SecureBootKeys_<version>.tar.gz",
            "--secureboot-keys-dir DIR  signed KEK_/db_/dbx_*.auth source dir",
        ),
        examples=("bin/mise run publish:update -- --version 202612241200",),
    ),
    "test:e2e": TaskDef(
        "heavy",
        "bash scripts/validate_project.sh --e2e",
        "QEMU install/Wi-Fi E2E (requires a built test image)",
    ),
    "test:e2e:bootstrap": TaskDef(
        "heavy",
        "python3 scripts/test_bootstrap_e2e.py",
        "QEMU operator-bootstrap + A/B update/rollback E2E (pass script args)",
        usage="[SCRIPT_ARGS...]",
        options=("--image PATH             test image (required by script)",),
        examples=(
            "bin/mise run test:e2e:bootstrap -- --image out/images/incusos-wifi-<ver>-test.img",
        ),
    ),
    "test:e2e:tailnet": TaskDef(
        "heavy",
        "python3 scripts/test_real_tailnet_e2e.py",
        "QEMU real-tailnet join E2E (pass script args)",
        usage="--image PATH [SCRIPT_FLAGS...]",
        options=(
            "--image PATH             test image (required)",
            "--workdir DIR            test workdir (default: out/test-e2e/tailnet-*)",
            "--timeout SECONDS        overall timeout (default: 1800)",
            "--mem SIZE / --smp N     QEMU resources",
            "--target-size SIZE       target disk size (default: 70G)",
        ),
        examples=(
            "bin/mise run test:e2e:tailnet -- --image out/images/incusos-wifi-<ver>-test.img",
        ),
    ),
    # operator tier (light container with credentials mounted)
    "bootstrap": TaskDef(
        "operator",
        "bash scripts/bootstrap.sh",
        "Operator bootstrap against atlas (frozen scripts unchanged)",
        usage="--host HOST [OPTIONS]",
        options=(
            "--host HOST              reachable host Incus API address (required)",
            "--site-env FILE          site.env path (default: ./site.env)",
            "--desec-token FILE       protected deSEC token file",
            "--caddy-bin FILE         built Caddy binary (default: out/artifacts/caddy)",
            "--update-mirror DIR      signed update mirror (default: out/update-mirror)",
        ),
        examples=("bin/mise run bootstrap -- --host <tailnet-ip>",),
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
        usage="[LINES]",
        examples=("bin/mise run logs -- 200",),
    ),
    "snapshot": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-snapshot",
        "Snapshot a candidate commit before applying",
        usage="COMMIT",
        examples=("bin/mise run snapshot -- <commit>",),
    ),
    "rollback": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-rollback",
        "Roll back a recorded change",
        usage="CHANGE_ID",
        examples=("bin/mise run rollback -- <change-id>",),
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
        rest = args[1:] if args and not args[0].startswith("-") else list(args)
        single_usb = "--single-usb" in rest
        if single_usb:
            rest = [a for a in rest if a != "--single-usb"]
        discover = (
            f"version={shlex.quote(version)}; "
            'if [ -z "$version" ]; then version="$(ls -1t out/images/incusos-wifi-*.img 2>/dev/null '
            "| grep -v -- '-test.img$' | head -n1 | sed -e 's#.*/incusos-wifi-##' -e 's#\\\\.img$##')\\\"; fi; "
            '[ -n "$version" ] || { echo "ERROR: no built production image in out/images; '
            'run build:image first or pass a version" >&2; exit 1; }; '
            f'python3 scripts/make_site.py --mode real --base-version "$version" '
            "--out-prefix out/deploy/atlas" + ("" if single_usb else " --separate-seed")
        )
        if rest:
            discover += " " + shlex.join(rest)
        return discover
    if args:
        return base + " " + shlex.join(args)
    return base


def task_help(task: str) -> str:
    definition = TASKS[task]
    usage = task + (" " + definition.usage if definition.usage else "")
    lines = [f"Usage: ./bin/mise run {usage}", "", definition.description]
    if definition.options:
        lines += ["", "Options:"]
        lines += [f"  {opt}" for opt in definition.options]
    if definition.examples:
        lines += ["", "Examples:"]
        lines += [f"  {ex}" for ex in definition.examples]
    lines += ["", f"Tier: {definition.tier}"]
    return "\n".join(lines)


def task_overview() -> str:
    lines = [
        "usage: ./bin/mise run <task> [args...]",
        "       ./bin/mise run <task> --help",
        "",
        "Tasks (tier: light=container/builder, heavy=builder only, operator=container+credentials):",
    ]
    tiers = {"light": "light", "heavy": "heavy", "operator": "operator"}
    for tier in ("light", "heavy", "operator"):
        names = sorted(name for name, t in TASKS.items() if t.tier == tier)
        lines.append("")
        lines.append(f"  {tiers[tier]}:")
        for name in names:
            lines.append(f"    {name:<22} {TASKS[name].description}")
    lines += [
        "",
        "Other tasks defined in mise.toml: doctor, env:build, builder:*, docs:tasks",
        "See also: ./bin/mise tasks  •  docs/tasks.md (generated index)",
    ]
    return "\n".join(lines)
