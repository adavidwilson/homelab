# Developer environment and command API

This document is the Phase 1 quickstart, host contract and environment
reference for the repository UX refactor. The canonical entry point is
`./bin/mise` (a committed, checksum-pinned mise wrapper); all repository
tooling runs inside an ephemeral Debian 13 dev container or builder VM, never
directly on the host OS.

## Design in one page

| Layer | What runs there | Where it is defined |
|---|---|---|
| Client (Hermes VM, desktop) | `mise` task runner, Python stdlib client scripts, SSH client, rootless Podman | `mise.toml`, `bin/mise`, `scripts/dev/` |
| Light tier | Debian 13 rootless OCI container: lint, format, host tests, secret checks, operator wrappers | `env/dev/Containerfile` + `env/toolchain/` (profile `light`) |
| Heavy tier | Ephemeral Debian 13 KVM builder VM (root allowed inside): builds, E2E, dist | `env/toolchain/` (profile `builder`) provisioned by `builder:create` |
| Operator tier | Light container with `~/.ssh` mounted read-only for management-guest commands | `mise.toml` / `scripts/dev/dispatch.py` |
| Live Atlas deployment | Untouched, read-only this effort (`mgmt/`, `scripts/reconcile.py`, `scripts/render_config.py`, `scripts/health_checks.py`, `config/homelab.yaml`, `tofu/`, `ansible/`) | frozen |

Both environments consume one pinned toolchain definition (`env/toolchain/`):
Debian package lists, checksummed upstream binaries (Go, OpenTofu,
shellcheck, shfmt, Node + markdownlint-cli2, mkosi source), a hashed Python
lockfile (`requirements.lock`), and exact Ansible collection versions. The
Debian 13 cloud image is pinned by URL and SHA-512 in
`env/toolchain/versions.env`.

## Host prerequisites

### Client prerequisites (Hermes VM or any Linux machine)

- Linux (x86_64) with `bash`, `ssh`/`ssh-keygen`, `tar`, `python3` (stdlib
  only; no pip packages needed on the host).
- Optional but recommended: rootless Podman for the light container tier.
- `./bin/mise` self-bootstraps the pinned mise version into the ignored
  `.mise/` directory. The wrapper sets the trusted config path, so no
  interactive `mise trust` prompt is needed.
- No root is required or requested by the client tasks.

The declared client packages live in `mise.toml` under
`[bootstrap.packages]` (apt and pacman names). Inspect and print the exact
privileged command without running it:

```bash
./bin/mise bootstrap packages status
./bin/mise bootstrap packages apply --dry-run
```

Then run the printed command yourself (or `./bin/mise bootstrap packages
apply` if your sudo setup allows it). mise never elevates privileges on its
own.

### Builder host prerequisites (for `builder:create --host ...`)

A builder host is any Linux x86_64 machine reachable over rootless SSH
(regular user, no sudo needed for QEMU) with:

- `qemu-system-x86_64` and `qemu-img`;
- access to `/dev/kvm` for the SSH user (usually membership in the `kvm`
  group, effective in a fresh login/SSH session);
- hardware virtualization exposed (`vmx` or `svm`) and nested virtualization
  enabled (`nested=Y` for `kvm_intel`/`kvm_amd`);
- enough resources for the requested VM (defaults: 8 vCPU, 24 GiB RAM,
  200 GiB sparse qcow2 disk); override with `--cpus`, `--memory-gb`,
  `--disk-gb`;
- `curl` or `wget`, `tar`, `sha512sum`, `bash` (coreutils) and preferably
  `ss` (iproute2) for loopback port selection.

No bridge, tap, root QEMU or extra host packages are required: QEMU runs as
the regular user with user-mode networking and an SSH hostfwd bound to
`127.0.0.1`. Access from another client goes through the host SSH server as a
ProxyJump (`ssh -J <host>`); the host's sshd must allow TCP forwarding
(the OpenSSH default).

`./bin/mise run doctor` checks all of this and prints the exact package
install, `usermod -aG kvm`, and nested-virtualization commands for the
detected package manager (`apt`, `pacman`, `dnf`, `zypper`).

## Fresh-clone quickstart

### On the Arch desktop (light tier + builder host)

```fish
git clone -b repo-ux-refactor https://github.com/adavidwilson/homelab.git ~/homelab-refactor
cd ~/homelab-refactor
./bin/mise run doctor
```

`doctor` prints exact fixes for anything missing. Typical Arch preparation:

```fish
sudo pacman -S --needed --noconfirm qemu-full openssh curl tar python podman
sudo systemctl enable --now sshd
sudo usermod -aG kvm $USER
```

Log out and back in (or reconnect SSH) after changing groups. Enable nested
virtualization if `doctor` reports `nested=N`:

```fish
# Intel CPU (use kvm_amd for AMD):
printf 'options kvm_intel nested=1\n' | sudo tee /etc/modprobe.d/kvm-nested.conf
sudo modprobe -r kvm_intel kvm
sudo modprobe kvm_intel
```

If module removal fails because KVM is in use, reboot. Confirm with:

```fish
ls -l /dev/kvm
cat /sys/module/kvm_intel/parameters/nested
```

Then build the light container and run the light-tier checks:

```fish
./bin/mise run env:build
./bin/mise run secrets:check   # expected to list missing files on a fresh clone
./bin/mise run lint
./bin/mise run test
```

A desktop-local builder is optional (`./bin/mise run builder:create --host
local`); the recommended flow is to create the builder from Hermes over
rootless SSH to the desktop so both users share one builder state.

### On the Hermes VM (client; cannot run KVM locally)

Hermes has no `/dev/kvm` and only ~4.7 GiB RAM, so it acts as a client. It
needs rootless SSH access to the desktop (a dedicated key is generated at
`~/.ssh/desktop_ed25519`; share only the `.pub` half):

```bash
# On Hermes: print the public key to authorize on the desktop.
cat ~/.ssh/desktop_ed25519.pub

# On the desktop (fish): append the printed key, then test from Hermes.
mkdir -p ~/.ssh
chmod 700 ~/.ssh
echo 'ssh-ed25519 AAAA... hermes@homelab-builder' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

Configure a `desktop` SSH alias on Hermes (replace the host/user values):

```bash
cat >> ~/.ssh/config <<'EOF'
Host desktop
  HostName <desktop-lan-ip-or-hostname>
  User <desktop-username>
  IdentityFile ~/.ssh/desktop_ed25519
  IdentitiesOnly yes
  StrictHostKeyChecking accept-new
EOF
chmod 600 ~/.ssh/config
ssh desktop true
```

Then check capabilities, create the builder, and verify:

```bash
cd ~/homelab   # repo checkout on branch repo-ux-refactor
./bin/mise run doctor --host desktop
./bin/mise run builder:create --host desktop --authorize-host-keys
./bin/mise run builder:status
```

`--authorize-host-keys` also adds the desktop user's default SSH public keys
(`~/.ssh/id_ed25519.pub`, `id_ecdsa.pub`, `id_rsa.pub`) to the builder so the
desktop can connect directly from its own key. `builder:create` generates a
per-builder client key under `~/.local/state/homelab/builder/` (0600), boots
the Debian 13 VM from `env/toolchain/versions.env`, waits for SSH, provisions
the pinned builder toolchain, and prints the direct SSH and shell commands.

Run tasks on the builder (auto-dispatched: builder-first when reachable):

```bash
./bin/mise run lint
./bin/mise run test
./bin/mise run build:test-image -- 202612241200
./bin/mise run test:e2e
./bin/mise run build:image -- 202612241200
./bin/mise run build:caddy
./bin/mise run dist:site -- 202612241200   # real secrets/site.env required
```

Without real secrets on Hermes, a secret-free `dist:site` smoke test is
possible with the base seed mode after a production image exists:

```bash
./bin/mise run dist:site -- 202612241200 --mode base
```

Durable outputs are pulled back automatically after every builder task;
`builder:sync` re-pulls on demand. Inspect and destroy safely:

```bash
./bin/mise run builder:status
./bin/mise run builder:sync
./bin/mise run builder:destroy          # refuses if out/ or keys/ is unsynced
```

### Desktop using the builder created from Hermes

After `builder:create --host desktop --authorize-host-keys`, run
`./bin/mise run builder:status` on Hermes to read the guest hostfwd port, then
from the desktop:

```fish
ssh -i ~/.ssh/id_ed25519 -p <port> builder@127.0.0.1
```

## Builder lifecycle

- State is client-local: `~/.local/state/homelab/builder/state.json` and
  `id_ed25519` (directory 0700, files 0600). Override the base with
  `HOMELAB_STATE_DIR`.
- Remote host files live under `~/.local/state/homelab/builder-vm/` (disk
  overlay, cloud-init seed, pid, serial log) with the Debian cloud image
  cached under `~/.cache/homelab/images/` (kept across destroy for fast
  recreation).
- Cloud-init uses a pure-Python FAT12/VFAT NoCloud seed image
  (`scripts/dev/fatseed.py`), so no mkisofs/xorriso/mtools is needed on the
  client or builder host. The guest runs as the unprivileged `builder` user
  with passwordless sudo for provisioning and builds (root inside the
  ephemeral VM only).
- Provisioning runs `env/toolchain/provision-debian.sh builder` as root in
  the guest: pinned Go, OpenTofu, shellcheck, shfmt, Node/markdownlint-cli2,
  Python venv tools (ruff, yamllint, ansible-core, ansible-lint), mkosi,
  pinned Ansible collections, Podman (with subuid/subgid), QEMU, OVMF, swtpm,
  mtools, efitools, sbsigntool, incus-client and build essentials.
- Task dispatch pushes the working tree (including local `keys/`, `secrets/`
  and `site.env` when present), runs the task in `/home/builder/homelab`, then
  streams durable outputs back. Durable manifest: `out/` (excluding
  regenerable `out/cache` and `out/src`) and `keys/`.
- `builder:destroy` computes a remote manifest digest of `out/` + `keys/` and
  refuses to destroy when it differs from the last synced digest. Run
  `builder:sync` first, or pass `--force` to discard unsynced state. Destroy
  stops the VM, removes the remote disk/seed/pid/log directory, and deletes
  the client key and connection state.

## Secrets and keys

`./bin/mise run secrets:check` validates (without ever printing values):

- `secrets/wifi-ssid`, `secrets/wifi-password`, `secrets/tailscale-authkey`,
  `secrets/desec-token`: presence, non-placeholder format, and mode `0600`
  inside a `0700` `secrets/` directory;
- `site.env`: required keys, placeholder domains, timezone, ACME mode, update
  URL and `ENABLE_HERMES` values;
- `keys/admin-client.key`/`.crt`, `keys/update-ca.crt`, `keys/mkosi.crt` and
  `keys/incusos/`: presence/PEM shape and permissions;
- `.gitignore` protects `secrets/`, `keys/`, `site.env`, `out/` and git
  tracks none of them.

Fix lines are printed for every failed item (create directories, write the
value, `chmod`, `bin/mise run secrets:admin-cert`, or run `build:image` once to
generate the signing chain). Secrets are never baked into the container image
(`.containerignore` excludes them), the builder cloud-init seed, or the repo.

## Capability dispatch

- `doctor` probes the client, rootless Podman, the selected builder host
  (`--host`, `$HOMELAB_BUILDER_HOST`, existing state host, or `local`), the
  builder VM (process, guest SSH, toolchain hash) and secrets completeness.
  Exit status is non-zero when no execution path (container, builder VM or
  ready builder host) is available; `--strict` requires everything.
- Light tasks use the builder when it is reachable (builder-first), otherwise
  a local rootless container. Heavy tasks require a builder and fail fast with
  `builder:create` guidance. Operator tasks always use the light container
  with `~/.ssh` mounted read-only, never the ephemeral builder.
- Override the target with `HOMELAB_TARGET=builder` or
  `HOMELAB_TARGET=container`. Invalid combinations (for example a heavy task
  with `HOMELAB_TARGET=container`) fail fast.
- The first light task automatically builds the pinned dev container image if
  it is absent (`env:build` does it explicitly and supports `--no-cache`).

## Host-side tooling layout

| Path | Purpose |
|---|---|
| `bin/mise` | Checksum-pinned mise wrapper (`generate install-script --localize`) |
| `mise.toml` | Canonical tasks, bootstrap package declarations |
| `env/toolchain/` | Shared pinned toolchain definition + Debian provisioning script |
| `env/dev/Containerfile` | Light tier Debian 13 rootless image |
| `scripts/dev/doctor.py` | Capability probing and remediation report |
| `scripts/dev/dispatch.py` | Environment selection and task execution |
| `scripts/dev/builder.py` | Builder VM lifecycle, sync and destroy gate |
| `scripts/dev/fatseed.py` | Pure-Python cloud-init NoCloud FAT12/VFAT seed builder |
| `scripts/dev/secrets_check.py` | Secret/key/`site.env` validator |
| `scripts/dev/env_build.py` | Dev container image build |
| `scripts/dev/task_defs.py` | Task tier + thin wrapper command definitions |
| `tests/test_dev_tooling.py` | Unit tests for the above |

## Known limitations (Phase 1)

- No CI workflows, git hooks, offline cache/bundle or secure secret manager
  integration yet (explicitly deferred). All network fetches are centralized
  in image provisioning and `builder:create` so an offline cache seam exists.
- The builder host has been validated on the Hermes VM only for introspection
  and fail-fast behaviour; a real KVM builder creation must be validated on
  David's Arch desktop. Default 8 vCPU / 24 GiB / 200 GiB sizing is not yet
  tuned by experiment.
- The light dev container has not been executed on Hermes (Hermes has no
  Podman installed and no root/KVM); its Containerfile and provisioning script
  are linted/checked but need a first run on a host with Podman.
- Builder state is client-local. A builder created with `--host local` on the
  desktop is used there; the shared flow is Hermes creating the builder over
  rootless SSH to the desktop (with `--authorize-host-keys` for desktop
  access). State export/import is not implemented; Incus is not a builder
  backend yet.
- `builder:destroy` tracks durable state under `out/` and `keys/` only.
  Provided inputs (`secrets/`, `site.env`) are read-only inputs and are not
  pulled back from the builder; edit them on the client.
- `secrets:check` is a light-tier task (dispatched into an environment) per
  the locked design; `doctor` includes a summary on clients without an
  environment.
- Operator-tier commands (`status`, `logs`, `snapshot`, `rollback`,
  `bootstrap`) require the light container and a configured `mgmt` SSH alias;
  they remain thin wrappers over the frozen scripts and were not run against
  the live Atlas deployment during Phase 1.
- `dist:site` renders real secrets by default; on a secret-free client use
  `--mode base` for a smoke test, or provide `secrets/`, `keys/` and
  `site.env` on the client that dispatches it.
- Phase 2 will finalize the canonical task names/help/usage specs, consolidate
  scripts behind the command API, remove the Makefile, and land the rebased
  linear series on `main`.
