# Command reference

All commands are run through the pinned wrapper as `./bin/mise run <task>`
(extra arguments are passed through after the task name, optionally after
`--`). Each task is a thin wrapper over the existing scripts; environments
and dispatch are described in [dev-environment.md](dev-environment.md).
Use `./bin/mise run <task> --help` for task-specific arguments and examples,
`./bin/mise tasks` for the task list, and the generated index in
[tasks.md](tasks.md) (regenerate with `./bin/mise run docs:tasks`).

## Client / diagnostics

| Task | Tier | Description |
|---|---|---|
| `doctor` | client | Probe client, Podman, builder host (`--host`, `$HOMELAB_BUILDER_HOST`, state host or `local`), builder VM and secrets; print exact fixes. Options: `--host TARGET`, `--json`, `--strict`, `--cpus N`, `--memory-gb N`, `--disk-gb N`. |
| `env:build` | client | Build the pinned `localhost/homelab-dev:<hash>` image from `env/dev/Containerfile`. Options: `--no-cache`, `--quiet`. |
| `env:shell` | light | Interactive shell in the light environment (builder-first; use `HOMELAB_TARGET=container` to force the dev container). |

## Light tier (lint, format, test, setup, secrets)

| Task | Description |
|---|---|
| `lint` | Run all linters: shellcheck + shfmt, ruff check/format, yamllint, ansible-lint, OpenTofu fmt/validate, markdownlint-cli2. |
| `lint:shell` | `shellcheck` and `shfmt -i 2 -ci -d` over repo scripts, test overlay and `env/toolchain`. |
| `lint:python` | `ruff check .` and `ruff format --check .`. |
| `lint:yaml` | `yamllint -c .yamllint ansible config env seed tofu test`. |
| `lint:ansible` | `cd ansible && ansible-lint`. |
| `lint:tofu` | `tofu fmt -check -recursive`, `tofu init -backend=false`, `tofu validate`. |
| `lint:markdown` | `markdownlint-cli2` over docs, README, AGENTS, mgmt/patches READMEs. |
| `format` | Format shell + Python sources; frozen Atlas paths are excluded. |
| `test` | `bash scripts/validate_project.sh` (syntax, Python unit tests, patches, Go build/tests, seed hygiene, image checks when present). |
| `setup` | `ansible-galaxy collection install -r ansible/requirements.yml` inside the environment. |
| `secrets:check` | Validate `secrets/`, `keys/`, `site.env` presence/format/permissions without printing values. |
| `secrets:admin-cert` | Generate `keys/admin-client.{key,crt}` inside the environment (auto-synced from a builder). |

## Heavy tier (builder VM only)

| Task | Description |
|---|---|
| `build:image [version]` | `bash scripts/build.sh` (optional `YYYYMMDDHHMM`; otherwise UTC timestamp). Extra flags such as `--skip-apps` pass through. |
| `build:test-image [version]` | `bash scripts/build.sh --test` (test overlay + probe/AP simulator). |
| `build:caddy` | `bash scripts/build_caddy.sh` (pinned deSEC-enabled Caddy via rootless Podman inside the builder). |
| `build:caddy:clean` | Remove the local Caddy builder image inside the environment. |
| `publish:update` | `python3 scripts/publish_update.py` (signed OS/app update mirror; pass `--version`, optional `--no-os`, `--no-secureboot`, `--mirror`, `--channel`). |
| `dist:site [version]` | Build deployment images (`out/deploy/atlas.{iso,img,seed.img}`). Requires `secrets/`, `keys/`, `site.env` by default; pass `--mode base` for a secret-free smoke test and `--single-usb` to embed the seed instead of a separate `SEED_DATA` image. |
| `test:e2e` | `bash scripts/validate_project.sh --e2e` (wired + Wi-Fi QEMU tests against the latest test image). |
| `test:e2e:bootstrap` | `python3 scripts/test_bootstrap_e2e.py` with script arguments passed through (for example `--image out/images/incusos-wifi-<ver>-test.img`). |
| `test:e2e:tailnet` | `python3 scripts/test_real_tailnet_e2e.py` with script arguments (`--image <test-image>`, optional `--workdir`, `--timeout`). |

## Operator tier (light container with `~/.ssh` read-only)

| Task | Description |
|---|---|
| `bootstrap -- --host <tailnet-ip>` | `bash scripts/bootstrap.sh --host ...` (existing operator wrapper; requires real secrets/keys/Caddy/update mirror). |
| `status` | `ssh mgmt sudo /usr/local/sbin/homelab-status`. |
| `logs [lines]` | `ssh mgmt sudo /usr/local/sbin/homelab-logs [lines]`. |
| `snapshot <commit>` | `ssh mgmt sudo /usr/local/sbin/homelab-snapshot <commit>`. |
| `rollback <change-id>` | `ssh mgmt sudo /usr/local/sbin/homelab-rollback <change-id>`. |

## Builder lifecycle (client tier)

| Task | Description |
|---|---|
| `builder:host:setup [--host local\|user@host] [options]` | Generate/reuse the client SSH key, optionally write `~/.ssh/config`, audit a dedicated least-privilege builder-host account, and print/write the root setup script for the privileged host steps. Options: `--user NAME`, `--key PATH`, `--permit-ports LIST`, `--alias NAME`, `--write-ssh-config`. |
| `builder:create [--host local\|user@host] [options]` | Preflight, generate per-builder SSH key, boot Debian 13 cloud VM (`--cpus 8 --memory-gb 24 --disk-gb 200`), wait for SSH, provision pinned builder toolchain. Options: `--ssh-port N` (0 = auto), `--wait-timeout S`, `--authorize-key FILE` (repeatable), `--authorize-pubkey STRING` (repeatable), `--authorize-host-keys`. |
| `builder:status` | Show host/port/resources, VM pid, guest SSH, toolchain profile/hash, durable file counts and sync state. |
| `builder:ssh [-- command...]` | Interactive shell in the builder, or run one command. |
| `builder:sync` | Pull durable outputs (`out/` excluding `out/cache`, `out/src` and `out/test-e2e`, plus `keys/`) back to the client and record the digest (zstd-compressed, sparse-aware, changed files only). |
| `builder:destroy [--force]` | Stop the VM, remove remote disk/seed/pid/logs and client state. Refuses when durable outputs are unsynced unless `--force`. |

## Environment variables

| Variable | Meaning |
|---|---|
| `HOMELAB_TARGET` | `builder` or `container`: explicit dispatch override (invalid combinations fail fast). |
| `HOMELAB_BUILDER_HOST` | Default builder host target when `--host` is not passed to `doctor`/`builder:create`. |
| `HOMELAB_STATE_DIR` | Override the client state base directory (default `~/.local/state/homelab`). |
| `HOMELAB_REPO_ROOT` | Override repo root used by host-side helpers (mainly for tests). |
| `SWTPM_BIN` | Optional explicit swtpm binary path for QEMU E2E tests. |

## Task summary

The Makefile and legacy direct-script entry points have been removed; the
mise tasks above (and the generated [tasks.md](tasks.md)) are the canonical
interface. Underlying scripts remain implementation details behind the task
API and the frozen Atlas scripts (`scripts/reconcile.py`,
`scripts/render_config.py`, `scripts/health_checks.py`) stay untouched.
