# Development, tooling and image build

`./bin/mise` is a committed, checksum-pinned mise wrapper; `./bin/mise run
<task>` is the only task interface. Repository toolchains run inside a rootless
Debian 13 light container or an ephemeral Debian 13 builder VM, never directly
on the host OS. Root is allowed only inside the builder VM.

## Host and builder setup

The client needs Linux x86_64 with `bash`, `ssh`, `tar`, `python3` (stdlib) and
optional rootless Podman; `./bin/mise` self-bootstraps into ignored `.mise/`.
Client packages are declared in `mise.toml` under `[bootstrap.packages]`:
inspect with `./bin/mise bootstrap packages status`, dry-run, then run any
printed privileged command yourself.

A builder host is any Linux x86_64 machine with `qemu-system-x86_64`,
`qemu-img`, `/dev/kvm`, nested virtualization, enough RAM/disk (defaults 8
vCPU, 24 GiB RAM, 200 GiB sparse disk; override with `--cpus`, `--memory-gb`,
`--disk-gb`), `curl`/`wget`, `tar`, `sha512sum` and preferably `ss`. QEMU uses
user-mode networking with hostfwd on `127.0.0.1`; remote clients use SSH
ProxyJump, so sshd must allow TCP forwarding to the guest port. Use a dedicated
least-privilege account (for example `homelab-builder`) with only its primary
group plus `kvm`; no sudo/wheel/container groups.
`./bin/mise run builder:host:setup -- --host <alias>` generates or reuses the
key and prints a root setup script for that account; `doctor` reports missing
prerequisites and exact fixes.

## Commands and dispatch

`./bin/mise run doctor` probes capabilities; `env:build` builds the pinned light
container; `lint` runs all linters; `format` formats shell/Python; `test` runs
`scripts/validate_project.sh`; `secrets:check` validates secrets without
printing values. `./bin/mise run <task> --help` prints options. Light tasks use
the builder when reachable, otherwise the container; heavy tasks require a
builder; operator tasks always use the light container with `~/.ssh` read-only.
Disaster-recovery operator tasks are `dr:target:add`, `dr:target:test`,
`dr:target:list`, `dr:kit:backup`, `dr:rotate`, `dr:prune`, `dr:list` and
`dr:restore`; they run `scripts/dr.py` on the operator checkout and are
documented in `docs/disaster-recovery.md`.
Override only with `HOMELAB_TARGET=builder|container`.

Builder state is client-local (`~/.local/state/homelab/builder/state.json` and
keys; override the base with `HOMELAB_STATE_DIR`). `builder:create` boots the
pinned cloud image, waits for SSH, provisions `env/toolchain/` and stores remote
files under `~/.local/state/homelab/builder-vm/`; task dispatch pushes the tree,
runs the task and syncs durable outputs back. The durable manifest is `out/`
excluding `out/cache`, `out/src` and `out/test-e2e`, plus `keys/`.
`builder:destroy` refuses when the remote digest differs from the last synced
digest unless `--force`.

## Building the image

```bash
./bin/mise run build:image
./bin/mise run build:test-image
```

`scripts/build.sh` clones upstream into `out/src/incus-os` at `upstream.lock`,
applies all patches in filename order, builds rootless with mkosi/Go (default
subimages `base incus debug gpu-support`), bakes signed `incus.raw` and
`gpu-support.raw` into seed-data, and writes
`out/images/incusos-wifi-<ver>.{img,iso}` plus sums and `out/artifacts/`.
`--skip-apps` reuses previous app artifacts; `--clean` re-clones; `--test`
copies `test/overlay/` and test-only packages into the build. Production builds
never include the overlay.

The first build generates the personal signing chain in `keys/incusos/`; later
builds reuse it, and only public certificates are embedded (see
`docs/security.md`). Signed helper `.debs`, Secure Boot and
random-seed injection, and GPT raw-to-ISO conversion are rootless (pure Python
`scripts/gpt.py`, mtools, `scripts/build_debs.py`). Never edit
`out/src/incus-os` expecting persistence: regenerate patches from a build tree
with `git diff --binary` into `patches/`, then rebuild.

Pinned tool and upstream versions live in `versions.lock`, `upstream.lock` and
`env/toolchain/`. Network fetches stay behind environment provisioning and
`builder:create`.

## Updating upstream IncusOS

```bash
./bin/mise run upstream:update -- --check   # upstream drift + patch applicability
./bin/mise run upstream:update              # rebase, export, validate, commit
```

`scripts/upstream_update.py` fetches upstream into `out/cache/upstream.git`,
replays `patches/*.patch` as a commit stack onto the target revision
(`origin/main` by default, or `--commit SHA`/`--ref REF`) in
`out/cache/upstream-update/repo`, exports the replayed stack back to
`patches/`, bumps `upstream.lock` and runs `scripts/validate_project.sh`. On a
clean checkout it commits the result to a local `upstream/incusos-<sha>`
branch; merge that into `main` when ready (GitHub carries only `main`). The
task runs in the local dev container because it edits the checkout.

On conflicts the rebase stops and lists the patch and files. Resolve them in
`out/cache/upstream-update/repo`, `git add` each file,
`GIT_EDITOR=true git rebase --continue` until the rebase completes, then run
`./bin/mise run upstream:update -- --resume`. To change an existing patch,
amend its commit in that worktree and run `--export`; commit a new patch on
the `atlas` branch with a `NNNN-name` subject and `--export` adds
`patches/NNNN-*.patch`.

A new upstream revision only reaches Atlas after the normal release flow:
`build:image`, `publish:update`, stage the mirror on `update-server`, then
run an update check from `mgmt` (see [updates.md](updates.md)).
