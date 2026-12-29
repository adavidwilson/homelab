"""Canonical task definitions (thin wrappers over existing repo scripts)."""

from __future__ import annotations

import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path


def _mise_tasks() -> dict:
    data = tomllib.loads(
        (Path(__file__).resolve().parents[2] / "mise.toml").read_text()
    )
    return data.get("tasks") or {}


MISE_TASKS = _mise_tasks()
MISE_DESCRIPTIONS = {
    name: str((cfg or {}).get("description", "")) for name, cfg in MISE_TASKS.items()
}


@dataclass(frozen=True)
class TaskDef:
    tier: str  # light | heavy | operator
    command: str
    description: str
    interactive: bool = False
    usage: str = ""
    options: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    local: bool = False  # always run in the local dev container (edits the checkout)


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
        MISE_DESCRIPTIONS["lint"],
    ),
    "lint:shell": TaskDef(
        "light",
        LINT_SHELL,
        MISE_DESCRIPTIONS["lint:shell"],
    ),
    "lint:python": TaskDef(
        "light",
        LINT_PYTHON,
        MISE_DESCRIPTIONS["lint:python"],
    ),
    "lint:yaml": TaskDef(
        "light",
        LINT_YAML,
        MISE_DESCRIPTIONS["lint:yaml"],
    ),
    "lint:ansible": TaskDef(
        "light",
        LINT_ANSIBLE,
        MISE_DESCRIPTIONS["lint:ansible"],
    ),
    "lint:tofu": TaskDef(
        "light",
        LINT_TOFU,
        MISE_DESCRIPTIONS["lint:tofu"],
    ),
    "lint:markdown": TaskDef(
        "light",
        LINT_MARKDOWN,
        MISE_DESCRIPTIONS["lint:markdown"],
    ),
    "format": TaskDef(
        "light",
        FORMAT,
        MISE_DESCRIPTIONS["format"],
    ),
    "test": TaskDef(
        "light",
        "bash scripts/validate_project.sh",
        MISE_DESCRIPTIONS["test"],
    ),
    "setup": TaskDef(
        "light",
        "ansible-galaxy collection install --no-deps -r ansible/requirements.yml",
        MISE_DESCRIPTIONS["setup"],
    ),
    "secrets:check": TaskDef(
        "light",
        "python3 scripts/dev/secrets_check.py",
        MISE_DESCRIPTIONS["secrets:check"],
        options=("--json  emit JSON results",),
        examples=("bin/mise run secrets:check",),
    ),
    "secrets:admin-cert": TaskDef(
        "light",
        "bash scripts/gen_admin_cert.sh",
        MISE_DESCRIPTIONS["secrets:admin-cert"],
    ),
    "env:shell": TaskDef(
        "light",
        "bash",
        MISE_DESCRIPTIONS["env:shell"],
        interactive=True,
        examples=("bin/mise run env:shell",),
    ),
    "upstream:update": TaskDef(
        "light",
        "python3 scripts/upstream_update.py",
        MISE_DESCRIPTIONS["upstream:update"],
        usage="[OPTIONS]",
        options=(
            "--check                  report upstream drift and patch applicability only",
            "--commit SHA             target upstream commit (default: origin/main)",
            "--ref REF                target upstream ref (default: origin/main)",
            "--resume                 finish after resolving conflicts in the stack worktree",
            "--export                 regenerate patches/ from the current stack worktree",
            "--no-verify              skip scripts/validate_project.sh",
            "--no-commit              leave the patch and lock changes uncommitted",
        ),
        examples=(
            "bin/mise run upstream:update",
            "bin/mise run upstream:update -- --check",
            "bin/mise run upstream:update -- --resume",
        ),
        local=True,
    ),
    # heavy tier (builder only)
    "build:image": TaskDef(
        "heavy",
        "bash scripts/build.sh",
        MISE_DESCRIPTIONS["build:image"],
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
        MISE_DESCRIPTIONS["build:test-image"],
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
        MISE_DESCRIPTIONS["build:caddy"],
        examples=("bin/mise run build:caddy",),
    ),
    "build:caddy:clean": TaskDef(
        "heavy",
        "bash -c 'set -a; . versions.lock; podman rmi -f "
        '"localhost/homelab-caddy-builder:${CADDY_VERSION}" || true\'',
        MISE_DESCRIPTIONS["build:caddy:clean"],
        examples=("bin/mise run build:caddy:clean",),
    ),
    "dist:site": TaskDef(
        "heavy",
        "python3 scripts/make_site.py --mode real --out-prefix out/deploy/atlas --separate-seed",
        MISE_DESCRIPTIONS["dist:site"],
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
        MISE_DESCRIPTIONS["publish:update"],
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
        MISE_DESCRIPTIONS["test:e2e"],
    ),
    "test:e2e:bootstrap": TaskDef(
        "heavy",
        "python3 scripts/test_bootstrap_e2e.py",
        MISE_DESCRIPTIONS["test:e2e:bootstrap"],
        usage="[SCRIPT_ARGS...]",
        options=("--image PATH             test image (required by script)",),
        examples=(
            "bin/mise run test:e2e:bootstrap -- --image out/images/incusos-wifi-<ver>-test.img",
        ),
    ),
    "test:e2e:tailnet": TaskDef(
        "heavy",
        "python3 scripts/test_real_tailnet_e2e.py",
        MISE_DESCRIPTIONS["test:e2e:tailnet"],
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
    "test:e2e:dr": TaskDef(
        "heavy",
        "python3 scripts/test_dr_e2e.py",
        MISE_DESCRIPTIONS["test:e2e:dr"],
        usage="--image PATH [SCRIPT_FLAGS...]",
        options=(
            "--image PATH             test image (required)",
            "--full                   include the full Hermes VM",
            "--prepare-fixture        build the installed offline fixture (needs network)",
            "--force                  rebuild an existing fixture",
            "--fixture-dir DIR        fixture directory (default: out/test-e2e/dr-fixture-*)",
            "--workdir DIR            test workdir (default: out/test-e2e/dr-*)",
            "--restore-timeout SEC    full restore timeout (default: overall timeout)",
            "--backup-timeout SEC     backup timeout (default: overall timeout)",
            "--timeout SECONDS        overall timeout (default: 14400)",
        ),
        examples=(
            "bin/mise run test:e2e:dr -- --image out/images/incusos-wifi-<ver>-test.img --prepare-fixture --full",
            "bin/mise run test:e2e:dr -- --image out/images/incusos-wifi-<ver>-test.img --full",
        ),
    ),
    # operator tier (light container with credentials mounted)
    "bootstrap": TaskDef(
        "operator",
        "bash scripts/bootstrap.sh",
        MISE_DESCRIPTIONS["bootstrap"],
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
        MISE_DESCRIPTIONS["status"],
    ),
    "logs": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-logs",
        MISE_DESCRIPTIONS["logs"],
        usage="[LINES]",
        examples=("bin/mise run logs -- 200",),
    ),
    "snapshot": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-snapshot",
        MISE_DESCRIPTIONS["snapshot"],
        usage="COMMIT",
        examples=("bin/mise run snapshot -- <commit>",),
    ),
    "rollback": TaskDef(
        "operator",
        "ssh mgmt sudo /usr/local/sbin/homelab-rollback",
        MISE_DESCRIPTIONS["rollback"],
        usage="CHANGE_ID",
        examples=("bin/mise run rollback -- <change-id>",),
    ),
    "dr:target:add": TaskDef(
        "operator",
        "python3 scripts/dr.py target add",
        MISE_DESCRIPTIONS["dr:target:add"],
        usage="--name NAME --kind sftp|s3|local [OPTIONS]",
        options=(
            "--host HOST              Atlas Incus API host",
            "--kind sftp|s3|local      target type",
            "--role primary|mirror     target role (default primary)",
            "--target-host HOST        SFTP server host",
            "--target-user USER        SFTP user (default backup)",
            "--path DIR                SFTP/local repository directory",
            "--ssh-key-file FILE       reuse an SSH private key",
            "--known-hosts-file FILE   pinned SSH host keys",
            "--endpoint URL            S3 endpoint hostname",
            "--bucket BUCKET           S3 bucket",
        ),
        examples=(
            "bin/mise run dr:target:add -- --name odroid --kind sftp --role primary --host atlas --target-host 192.168.1.50 --path /srv/atlas-backups",
        ),
    ),
    "dr:target:test": TaskDef(
        "operator",
        "python3 scripts/dr.py target test",
        MISE_DESCRIPTIONS["dr:target:test"],
        usage="--name NAME [--host HOST]",
        examples=("bin/mise run dr:target:test -- --name odroid --host atlas",),
    ),
    "dr:target:list": TaskDef(
        "operator",
        "python3 scripts/dr.py target list",
        MISE_DESCRIPTIONS["dr:target:list"],
    ),
    "dr:kit:backup": TaskDef(
        "operator",
        "python3 scripts/dr.py kit backup",
        MISE_DESCRIPTIONS["dr:kit:backup"],
        usage="[--name primary]",
        examples=("bin/mise run dr:kit:backup",),
    ),
    "dr:rotate": TaskDef(
        "operator",
        "python3 scripts/dr.py rotate",
        MISE_DESCRIPTIONS["dr:rotate"],
        usage="--path DIR [--from primary]",
        examples=("bin/mise run dr:rotate -- --path /run/media/david/atlas-drive",),
    ),
    "dr:prune": TaskDef(
        "operator",
        "python3 scripts/dr.py prune",
        MISE_DESCRIPTIONS["dr:prune"],
        usage="--name NAME [--dry-run]",
        examples=("bin/mise run dr:prune -- --name offsite --dry-run",),
    ),
    "dr:list": TaskDef(
        "operator",
        "python3 scripts/dr.py list",
        MISE_DESCRIPTIONS["dr:list"],
        usage="[--from primary]",
    ),
    "dr:restore": TaskDef(
        "operator",
        "python3 scripts/dr.py restore",
        MISE_DESCRIPTIONS["dr:restore"],
        usage="--host HOST [--guest NAME | --file PATH --guest NAME --out DIR]",
        options=(
            "--host HOST              Atlas Incus API host (required for full/guest restore)",
            "--from NAME              target config name (default: primary)",
            "--repo DIR --password-file FILE  restore directly from a local repository",
            "--run latest|RUN_ID      backup run to restore (default latest)",
            "--replace                wipe existing instances/volumes first",
            "--guest NAME             restore one guest (with --replace to replace it)",
            "--file PATH --out DIR    extract a file/directory from a guest backup",
        ),
        examples=(
            "bin/mise run dr:restore -- --host <tailnet-ip> --from offsite --replace",
            "bin/mise run dr:restore -- --host atlas --guest caddy --replace --run latest",
            "bin/mise run dr:restore -- --host <tailnet-ip> --repo /run/media/david/atlas-drive --password-file secrets/backup/odroid.pass",
        ),
    ),
    "update:stage": TaskDef(
        "operator",
        "python3 scripts/atlas_update.py stage",
        MISE_DESCRIPTIONS["update:stage"],
        usage="--host HOST [--version VER] [OPTIONS]",
        options=(
            "--host HOST              Atlas Incus API host (default: $ATLAS_HOST)",
            "--version VER            release version (default: newest local mirror)",
            "--mirror DIR             local update mirror (default: out/update-mirror)",
            "--no-hash                skip local sha256 verification",
        ),
        examples=("bin/mise run update:stage -- --host atlas",),
    ),
    "update:apply": TaskDef(
        "operator",
        "python3 scripts/atlas_update.py apply",
        MISE_DESCRIPTIONS["update:apply"],
        usage="--host HOST [--version VER] [OPTIONS]",
        options=(
            "--host HOST              Atlas Incus API host (default: $ATLAS_HOST)",
            "--version VER            expected release (default: newest on server)",
            "--timeout SECONDS        wait timeout (default: 900)",
            "--interval SECONDS       poll interval (default: 10)",
            "--settle SECONDS         health-check settle time (default: 240)",
            "--no-verify              skip post-update verification",
        ),
        examples=("bin/mise run update:apply -- --host atlas",),
    ),
    "update:verify": TaskDef(
        "operator",
        "python3 scripts/atlas_update.py verify",
        MISE_DESCRIPTIONS["update:verify"],
        usage="--host HOST [--version VER] [OPTIONS]",
        options=(
            "--host HOST              Atlas Incus API host (default: $ATLAS_HOST)",
            "--version VER            expected os_version",
            "--wait SECONDS           retry health checks up to this long",
        ),
        examples=("bin/mise run update:verify -- --host atlas",),
    ),
    "update:rollout": TaskDef(
        "operator",
        "python3 scripts/atlas_update.py rollout",
        MISE_DESCRIPTIONS["update:rollout"],
        usage="--host HOST [--version VER] [OPTIONS]",
        options=(
            "--host HOST              Atlas Incus API host (default: $ATLAS_HOST)",
            "--version VER            release version (default: newest local mirror)",
            "--mirror DIR             local update mirror (default: out/update-mirror)",
            "--no-hash                skip local sha256 verification",
            "--timeout SECONDS        wait timeout (default: 900)",
            "--interval SECONDS       poll interval (default: 10)",
            "--settle SECONDS         health-check settle time (default: 240)",
            "--no-verify              skip post-update verification",
        ),
        examples=("bin/mise run update:rollout -- --host atlas",),
    ),
    "network:apply": TaskDef(
        "operator",
        "python3 scripts/atlas_update.py network",
        MISE_DESCRIPTIONS["network:apply"],
        usage="--host HOST [--dry-run]",
        options=(
            "--host HOST              Atlas Incus API host (default: $ATLAS_HOST)",
            "--dry-run                show the planned interfaces without applying",
        ),
        examples=(
            "bin/mise run network:apply -- --host atlas --dry-run",
            "bin/mise run network:apply -- --host atlas",
        ),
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
        "Other tasks defined in mise.toml: "
        + ", ".join(sorted(name for name in MISE_TASKS if name not in TASKS)),
        "See also: ./bin/mise tasks",
    ]
    return "\n".join(lines)
