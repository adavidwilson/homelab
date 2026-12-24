# Agent instructions

Guidance for agents working in this repository.

## Read first

- `docs/dev-environment.md` — client/environment model, host prerequisites,
  fresh-clone quickstart, builder lifecycle, least-privilege host user,
  known limitations.
- `docs/commands.md` — canonical task API and environment variables.
- `docs/FINAL_REPORT.md`, `docs/testing.md`, `docs/build.md` — historical
  verification evidence and build/test details (do not rewrite history).

## Command API and execution rules

- Use `./bin/mise run <task>` for repo tasks. Do not run repo toolchains
  (linters, Go, OpenTofu, Ansible, mkosi, QEMU, scripts) directly on the host
  OS; light tasks run in the rootless Debian 13 dev container, heavy tasks in
  the ephemeral builder VM, operator tasks in the light container with `~/.ssh`
  mounted read-only.
- `./bin/mise` is a committed pinned wrapper (mise 2026.12.16, checksummed);
  it keeps mise state in the ignored `.mise/` directory and trusts the repo
  config automatically. No host-side mise tools are declared — the repository
  toolchain lives in `env/toolchain/` and is consumed by both
  `env/dev/Containerfile` (profile `light`) and `builder:create` (profile
  `builder`).
- Root is allowed only inside the ephemeral builder VM (provisioning and
  builds). Everything on the client or a builder host is rootless; never ask
  for or use sudo on the client/host, and never run `mgmt/install.sh`,
  approvals, reconcile, or bootstrap against the live Atlas deployment.
- Builder hosts must be reached as a dedicated least-privilege SSH user
  (for example `homelab-builder`), not the operator's normal desktop user.
  The builder host account needs only `bash`, `qemu`, `qemu-img`, `/dev/kvm`
  access via the `kvm` group, and `sshd` TCP forwarding to its loopback
  guest hostfwd port; it must have no sudo/wheel/docker/podman group access.
- Use `HOMELAB_TARGET=builder|container` only for explicit overrides; heavy
  tasks require a builder, operator tasks always require the light container.
- `builder:destroy` must not silently lose durable state. Durable manifest is
  `out/` (excluding `out/cache`, `out/src` and `out/test-e2e`) and `keys/`;
  tasks auto-sync after running on the builder, and destroy refuses when the
  remote digest differs from the last synced digest unless `--force` is
  explicit.
- Keep all network fetches behind the environment/toolchain provisioning and
  builder creation layers so a future offline cache (`mise run cache`) can be
  added without redesign. Do not add CI, git hooks, or a secrets manager in
  this effort.

## Repository safety

- **Frozen Atlas deployment surface (read-only this effort):** `mgmt/`,
  `scripts/reconcile.py`, `scripts/render_config.py`, `scripts/health_checks.py`,
  `config/homelab.yaml`, `tofu/`, `ansible/` (plus anything they execute or
  reference in ways that would change live reconcile behaviour). Do not modify
  them; do not run live deployment commands against Atlas.
- `secrets/`, `keys/`, `out/`, `site.env`, `.mise/` are gitignored. Never
  print, echo, commit, or bake secret values; `secrets:check` reports status
  only and gives fix commands. Do not add large binaries, images, caches or
  artifacts to git.
- The `repo-ux-refactor` branch landed on `main`; for future changes use
  short-lived topic branches and never push `main` without David's approval.
  Keep existing `main` history intact; landing is a rebased linear series
  with the branch ref deleted.
- Commit metadata convention: Author `David Wilson
  <66395161+adavidwilson@users.noreply.github.com>`, Committer `Hermes Agent
  <hermes@adavidwilson.com>`, and trailers
  `Co-authored-by: Hermes Agent <hermes@adavidwilson.com>` and
  `Assisted-by: Hermes Agent`. Commit messages are plain imperative sentences.

## Verification

Typical checks (all dispatched into environments):

```bash
./bin/mise run doctor
./bin/mise run lint
./bin/mise run test
./bin/mise run secrets:check
# with a builder:
./bin/mise run build:test-image -- <version>
./bin/mise run test:e2e
./bin/mise run build:image -- <version>
./bin/mise run builder:sync
```

Unit tests for the developer tooling are in `tests/test_dev_tooling.py` and
run as part of `./bin/mise run test` (`scripts/validate_project.sh` discovers
`tests/test_*.py`). When changing client scripts, run `ruff check .` and
`ruff format --check .` (frozen paths are already clean); when changing shell
scripts, run `shellcheck` and `shfmt -i 2 -ci -d`.

## Current phase

Phase 1 (bootstrap slice) and Phase 2 (full consolidation) are implemented,
validated, and landed on `main`: Makefile and legacy make targets removed,
canonical mise task API finalized with per-task `--help` and the generated
`docs/tasks.md` index, new wrappers/options (`build:caddy:clean`,
`publish:update`, `test:e2e:tailnet`, `dist:site --single-usb`), active docs
updated, and `lint`/`test` green on the builder and in the light dev
container. Later phases (offline cache, CI, update automation, secure secret
management) remain deferred.
