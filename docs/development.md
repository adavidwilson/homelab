# Development environment and command API

The canonical entry point for repository tooling is the committed,
checksum-pinned `./bin/mise` wrapper (mise 2026.12.16). Repository toolchains
run inside a rootless Debian 13 light container or an ephemeral Debian 13
builder VM — never directly on the host OS. The Makefile and direct-script
entry points were removed; `./bin/mise run <task>` is the single interface.

## Environment model

| Layer | What runs there | Where it is defined |
|---|---|---|
| Client (Hermes VM or desktop) | mise task runner, Python stdlib client scripts, SSH client, rootless Podman | `mise.toml`, `bin/mise`, `scripts/dev/` |
| Light tier | Debian 13 rootless OCI container: lint, format, host tests, secret checks, operator wrappers | `env/dev/Containerfile` + `env/toolchain/` (profile `light`) |
| Heavy tier | Ephemeral Debian 13 KVM builder VM (root allowed inside): builds, E2E, dist | `env/toolchain/` (profile `builder`), provisioned by `builder:create` |
| Operator tier | Light container with `~/.ssh` mounted read-only for management-guest commands | `mise.toml` / `scripts/dev/dispatch.py` |

Both environments consume one pinned toolchain definition in `env/toolchain/`:
Debian package lists, checksummed upstream binaries (Go 1.27.5, OpenTofu
1.13.12, shellcheck, shfmt, Node 26.15.1 + markdownlint-cli2, mkosi 27.1),
`requirements.lock` for the Python venv tools (ruff, yamllint, ansible-core,
ansible-lint) and pinned Ansible collections. The Debian 13 cloud image URL and
SHA-512 are pinned in `env/toolchain/versions.env`.

## Host prerequisites

### Client

Linux x86_64 with `bash`, `ssh`/`ssh-keygen`, `tar`, `python3` (stdlib only on
the host), optional rootless Podman for the light container, and `./bin/mise`
(which self-bootstraps mise into ignored `.mise/`; no interactive `mise trust`
is needed). No root is required.

Client packages are declared in `mise.toml` under `[bootstrap.packages]`. mise
never elevates privileges itself:

```bash
./bin/mise bootstrap packages status
./bin/mise bootstrap packages apply --dry-run
# then run the printed privileged command yourself, or:
./bin/mise bootstrap packages apply
```

### Builder host

A builder host is any Linux x86_64 machine reachable over rootless SSH (regular
user, no sudo required for QEMU) with:

- `qemu-system-x86_64`, `qemu-img` and access to `/dev/kvm` (usually membership
  in the `kvm` group, effective in a fresh login);
- hardware virtualization (`vmx`/`svm`) with nested virtualization enabled
  (`nested=1` for `kvm_intel`/`kvm_amd`);
- enough resources for the requested VM (defaults: 8 vCPU, 24 GiB RAM, 200 GiB
  sparse qcow2 disk; override with `--cpus`, `--memory-gb`, `--disk-gb`);
- `curl` or `wget`, `tar`, `sha512sum`, `bash` and preferably `ss` (iproute2).

No bridge, tap, root QEMU or extra host packages are required; QEMU uses
user-mode networking with an SSH hostfwd bound to `127.0.0.1`. Access from
another client goes through the host SSH server as a ProxyJump; the host's
sshd must allow TCP forwarding to the guest hostfwd port. Use a dedicated
least-privilege account rather than the operator's normal login.

`./bin/mise run doctor` probes this and prints exact apt/pacman/dnf/zypper
package, `usermod -aG kvm` and nested-virtualization commands.

### Dedicated least-privilege builder host user

`./bin/mise run builder:host:setup -- --host <alias>` generates or reuses the
client key (`~/.ssh/<alias>_ed25519`, 0600), audits an existing account, and
when privileged changes remain writes and prints a self-contained root setup
script with the public key, package installation, `homelab-builder` user/kvm
setup, key cleanup from other accounts and sshd `Match` restrictions. Run the
script with sudo on the host, then rerun the task to verify:

```bash
./bin/mise run builder:host:setup -- --host desktop --write-ssh-config
# copy/run the printed script on the host with sudo, then:
./bin/mise run builder:host:setup -- --host desktop
```

Options: `--user NAME`, `--key PATH`, `--permit-ports LIST` (default
`2322,2323,2324,2325`), `--alias NAME`, `--write-ssh-config`. The script is
stored at `~/.local/state/homelab/host-setup-<target>.sh` (0600). The account
needs only its own primary group plus `kvm`, has no sudo/wheel/container group
access, no password login, and sshd `PermitOpen` restricted to the loopback
guest hostfwd ports. Root exists only inside the ephemeral builder VM.

The equivalent manual setup (fish, Intel example — use `kvm_amd` on AMD) is:

```fish
sudo pacman -S --needed --noconfirm qemu-full openssh curl tar python
if not getent group kvm >/dev/null 2>&1
    sudo groupadd --system kvm
end
sudo useradd --create-home --user-group --shell /bin/bash --groups kvm homelab-builder
sudo chmod 700 /home/homelab-builder
sudo install -d -m 700 -o homelab-builder -g homelab-builder /home/homelab-builder/.ssh
echo 'ssh-ed25519 AAAA... hermes@homelab-builder' | sudo tee /home/homelab-builder/.ssh/authorized_keys >/dev/null
sudo chown homelab-builder:homelab-builder /home/homelab-builder/.ssh/authorized_keys
sudo chmod 600 /home/homelab-builder/.ssh/authorized_keys
```

Append a `Match User homelab-builder` block to `/etc/ssh/sshd_config`:
`AuthenticationMethods publickey`, `PubkeyAuthentication yes`,
`PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
`AllowAgentForwarding no`, `AllowTcpForwarding local`,
`PermitOpen 127.0.0.1:2322 127.0.0.1:2323 127.0.0.1:2324 127.0.0.1:2325`,
`PermitListen none`, `GatewayPorts no`, `X11Forwarding no`, `PermitTTY no`,
`PermitTunnel no`, `AllowStreamLocalForwarding no`; check with `sudo sshd -t`
and reload sshd. Verify with `id homelab-builder`, `sudo -l -U homelab-builder`
(must not be allowed), `sudo -u homelab-builder test -w /dev/kvm`, and
`sudo sshd -T -C user=homelab-builder`.

## Fresh-clone quickstart

```fish
git clone https://github.com/adavidwilson/homelab.git ~/homelab
cd ~/homelab
./bin/mise run doctor
```

On Arch, typical preparation is
`sudo pacman -S --needed --noconfirm qemu-full openssh curl tar python podman`,
`sudo systemctl enable --now sshd`, `sudo usermod -aG kvm $USER` (log out/in),
and if `doctor` reports nested virtualization disabled:
`printf 'options kvm_intel nested=1\n' | sudo tee /etc/modprobe.d/kvm-nested.conf`
then reload `kvm_intel`/`kvm` or reboot (use `kvm_amd` on AMD).

Build the light container and run the light-tier checks:

```fish
./bin/mise run env:build
./bin/mise run secrets:check   # lists missing files on a fresh clone
./bin/mise run lint
./bin/mise run test
```

A desktop-local builder is optional (`./bin/mise run builder:create --host local`);
the recommended flow is to create the builder from Hermes over rootless SSH to
the desktop's dedicated `homelab-builder` user so both share one builder state.

From Hermes (no `/dev/kvm`, ~4.7 GiB RAM; client only), print the public key to
authorize in `/home/homelab-builder/.ssh/authorized_keys` (not in the normal
user's authorized_keys), point the `desktop` SSH alias at the dedicated
account (`User homelab-builder`, `IdentityFile ~/.ssh/desktop_ed25519`,
`StrictHostKeyChecking accept-new`), then:

```bash
./bin/mise run doctor --host desktop
./bin/mise run builder:create --host desktop --ssh-port 2322
./bin/mise run builder:status
```

`builder:create` generates a per-builder client key under
`~/.local/state/homelab/builder/` (0600), boots the Debian 13 VM from the
pinned cloud image, waits for SSH, provisions the pinned toolchain and prints
connection commands. Pass `--authorize-key FILE` to authorize an additional
desktop public key (required if you want to SSH directly from the desktop to
the guest, since the dedicated account normally has no default keys).

Run tasks on the builder (auto-dispatched builder-first when reachable):

```bash
./bin/mise run lint
./bin/mise run test
./bin/mise run build:test-image -- 202612241200
./bin/mise run test:e2e
./bin/mise run build:image -- 202612241200
./bin/mise run build:caddy
./bin/mise run dist:site -- 202612241200
./bin/mise run builder:sync
./bin/mise run builder:destroy
```

Without real secrets on the client, `dist:site -- <ver> --mode base` is a
secret-free smoke test after a production image exists.

## Builder lifecycle

- State is client-local: `~/.local/state/homelab/builder/state.json` and
  `id_ed25519` (directory 0700, files 0600; override base with
  `HOMELAB_STATE_DIR`).
- Remote host files live under `~/.local/state/homelab/builder-vm/` (disk
  overlay, cloud-init seed, pid, serial log); the cloud image is cached at
  `~/.cache/homelab/images/` and kept across destroy.
- Cloud-init uses a pure-Python FAT12/VFAT NoCloud seed image
  (`scripts/dev/fatseed.py`), so no mkisofs/xorriso/mtools is needed on the
  client or host. The guest runs as user `builder` with passwordless sudo for
  provisioning/builds; provisioning runs `env/toolchain/provision-debian.sh
  builder` as root in the guest.
- Task dispatch pushes the working tree (including `keys/`, `secrets/` and
  `site.env` when present), runs the task in `/home/builder/homelab`, then
  streams durable outputs back. Durable manifest is `out/` excluding
  regenerable `out/cache`, `out/src`, `out/test-e2e`, plus `keys/`. Sync
  compares remote path/size/mtime manifests and transfers only missing or
  changed paths (zstd-compressed, sparse-aware). A fresh checkout transfers
  everything.
- QEMU uses `-m` as configured and exposes
  `virtio-balloon-pci,free-page-reporting=on`; durable sync and builder
  creation drop guest page caches so idle builders return memory to the host.
  Large builds can still briefly fill guest page cache (`buff/cache`); check
  `MemAvailable`, not only `free`.
- `builder:destroy` computes a remote manifest digest and refuses when it
  differs from the last synced digest unless `--force` is given. It stops the
  VM, removes the remote disk/seed/pid/log directory, and deletes the client
  key and connection state (cloud image cache stays on the host).

## Secrets and keys

`./bin/mise run secrets:check` validates without printing values:

- `secrets/wifi-ssid`, `secrets/wifi-password`, `secrets/tailscale-authkey`,
  `secrets/desec-token`: presence, non-placeholder format, mode `0600` inside a
  `0700` directory;
- `site.env`: required keys, placeholder domains, timezone, ACME mode, update
  URL and `ENABLE_HERMES`;
- `keys/admin-client.key`/`.crt`, `keys/update-ca.crt`, `keys/mkosi.crt`,
  `keys/incusos/`: presence/PEM shape and permissions;
- `.gitignore` protects `secrets/`, `keys/`, `site.env`, `out/` and none are
  tracked.

Fix lines are printed for each failed item. Secrets are never baked into the
container image (`.containerignore`), the builder cloud-init seed, or the repo;
the bootstrap and renderer read them from the client. See
`docs/provisioning.md` for how to create them and `docs/security.md` for the
credential model.

## Capability dispatch

- `doctor` probes the client, rootless Podman, the selected builder host
  (`--host`, `$HOMELAB_BUILDER_HOST`, existing state host, or `local`), the
  builder VM and secrets; `--json` emits data and `--strict` exits non-zero on
  any non-optional failure.
- Light tasks use the builder when reachable (builder-first), otherwise a local
  rootless container. Heavy tasks require a builder and fail fast with
  `builder:create` guidance. Operator tasks always use the light container with
  `~/.ssh` mounted read-only, never the ephemeral builder.
- Override with `HOMELAB_TARGET=builder` or `HOMELAB_TARGET=container`; invalid
  combinations fail fast. The first light task builds the pinned dev container
  image if absent (`env:build` supports `--no-cache`).

## Command reference

`./bin/mise run <task>` is canonical; extra arguments pass through unchanged
(`--` is accepted), `./bin/mise run <task> --help` prints usage/options, and
`./bin/mise run docs:tasks` regenerates the index in `docs/tasks.md`. Tier
means: `client` runs on the host, `light` in the dev container/builder,
`heavy` in the builder VM only, `operator` in the light container with
credentials mounted read-only.

### Client and environments

| Task | Description |
|---|---|
| `doctor` | Probe client, Podman, builder host/VM and secrets; print exact fixes. Options: `--host TARGET`, `--json`, `--strict`, `--cpus N`, `--memory-gb N`, `--disk-gb N`. |
| `env:build` | Build the pinned `localhost/homelab-dev:<hash>` image from `env/dev/Containerfile`. Options: `--no-cache`, `--quiet`. |
| `env:shell` | Interactive shell in the light environment (builder-first; `HOMELAB_TARGET=container` forces the container). |
| `docs:tasks` | Regenerate `docs/tasks.md` from task definitions. |

### Light tier

| Task | Description |
|---|---|
| `lint` | All linters: shellcheck + shfmt, ruff check/format, yamllint, ansible-lint, OpenTofu fmt/validate, markdownlint-cli2. |
| `lint:shell` | `shellcheck` and `shfmt -i 2 -ci -d` over repo scripts, test overlay and `env/toolchain`. |
| `lint:python` | `ruff check .` and `ruff format --check .`. |
| `lint:yaml` | `yamllint -c .yamllint ansible config env seed tofu test`. |
| `lint:ansible` | `cd ansible && ansible-lint`. |
| `lint:tofu` | `tofu fmt -check -recursive`, `tofu init -backend=false`, `tofu validate`. |
| `lint:markdown` | `markdownlint-cli2` over `docs/*.md`, `README.md`, `AGENTS.md`, `mgmt/README.md`, `patches/README.md`. |
| `format` | Format shell + Python sources; frozen Atlas paths excluded. |
| `test` | `bash scripts/validate_project.sh` (syntax, Python unit tests, patches, Go build/tests, seed hygiene, built-image checks when present). |
| `setup` | `ansible-galaxy collection install -r ansible/requirements.yml` inside the environment. |
| `secrets:check` | Validate `secrets/`, `keys/`, `site.env` presence/format/permissions without printing values (`--json` supported). |
| `secrets:admin-cert` | Generate `keys/admin-client.{key,crt}` inside the environment. |

### Heavy tier (builder VM only)

| Task | Description |
|---|---|
| `build:image [version]` | `bash scripts/build.sh` with optional `YYYYMMDDHHMM` and flags `--images`, `--skip-apps`, `--clean`. |
| `build:test-image [version]` | `bash scripts/build.sh --test` (test overlay + probe/AP simulator). |
| `build:caddy` | Build the pinned deSEC-enabled Caddy binary via rootless Podman inside the builder. |
| `build:caddy:clean` | Remove the local Caddy builder image inside the environment. |
| `dist:site [version]` | Build `out/deploy/atlas.{iso,img}` plus the separate `atlas-seed.img` `SEED_DATA` USB image by default; `--single-usb` embeds the seed instead. Options: `--mode base\|test-wired\|test-wifi\|real`, `--skip-iso`, `--skip-img`, `--allow-placeholder`. Requires `secrets/`, `keys/`, `site.env` for real mode. |
| `publish:update` | `python3 scripts/publish_update.py`; required `--version`, options `--mirror`, `--src`, `--channel`, `--origin`, `--no-os`, `--no-secureboot`, `--secureboot-keys-dir`. |
| `test:e2e` | `bash scripts/validate_project.sh --e2e` (wired + Wi-Fi QEMU tests against the latest test image). |
| `test:e2e:bootstrap` | `python3 scripts/test_bootstrap_e2e.py` with script arguments passed through (`--image PATH`, `--update-v1`, `--update-v2`, `--update-mirror`, `--full`, `--real-acme`, …). |
| `test:e2e:tailnet` | `python3 scripts/test_real_tailnet_e2e.py` with script arguments (`--image PATH`, optional `--workdir`, `--timeout`, `--mem`, `--smp`, `--target-size`). |

### Operator tier

| Task | Description |
|---|---|
| `bootstrap -- --host <tailnet-ip>` | `bash scripts/bootstrap.sh --host ...`; options `--site-env`, `--desec-token`, `--caddy-bin`, `--update-mirror`. Requires real secrets/keys/Caddy/update mirror. |
| `status` | SSH to `mgmt` and run `/usr/local/sbin/homelab-status`. |
| `logs [lines]` | SSH to `mgmt` and run `/usr/local/sbin/homelab-logs [lines]`. |
| `snapshot <commit>` | SSH to `mgmt` and run `/usr/local/sbin/homelab-snapshot <commit>`. |
| `rollback <change-id>` | SSH to `mgmt` and run `/usr/local/sbin/homelab-rollback <change-id>`. |

### Builder lifecycle (client tier)

| Task | Description |
|---|---|
| `builder:host:setup [--host local\|user@host]` | Generate/reuse the client SSH key, optionally write `~/.ssh/config`, audit a dedicated least-privilege builder-host account, and print/write the root setup script. Options: `--user`, `--key`, `--permit-ports`, `--alias`, `--write-ssh-config`. |
| `builder:create [--host local\|user@host]` | Preflight, generate per-builder key, boot Debian 13 VM (`--cpus 8 --memory-gb 24 --disk-gb 200`), wait for SSH, provision pinned toolchain. Options: `--ssh-port N` (0 = auto), `--wait-timeout S`, `--authorize-key FILE`, `--authorize-pubkey STRING`, `--authorize-host-keys`. |
| `builder:status` | Show host/port/resources, VM pid, guest SSH, toolchain profile/hash, durable file counts and sync state. |
| `builder:ssh [-- command...]` | Interactive shell in the builder, or run one command. |
| `builder:sync` | Pull durable outputs (`out/` excluding `out/cache`, `out/src`, `out/test-e2e`, plus `keys/`) back to the client and record the digest. |
| `builder:destroy [--force]` | Stop the VM, remove remote state and delete client state. Refuses when durable outputs are unsynced unless `--force`. |

## Environment variables

| Variable | Meaning |
|---|---|
| `HOMELAB_TARGET` | `builder` or `container`: explicit dispatch override (invalid combinations fail fast). |
| `HOMELAB_BUILDER_HOST` | Default builder host when `--host` is not passed to `doctor`/`builder:create`. |
| `HOMELAB_STATE_DIR` | Override client state base directory (default `~/.local/state/homelab`). |
| `HOMELAB_REPO_ROOT` | Override repo root used by host-side helpers (mainly tests). |
| `SWTPM_BIN` | Optional explicit swtpm binary path for QEMU E2E tests. |

## Tooling layout

| Path | Purpose |
|---|---|
| `bin/mise` | Checksum-pinned mise wrapper (`generate install-script --localize`) |
| `mise.toml` | Canonical tasks and bootstrap package declarations |
| `env/toolchain/` | Shared pinned toolchain definition and Debian provisioning script |
| `env/dev/Containerfile` | Light-tier Debian 13 rootless image |
| `scripts/dev/doctor.py` | Capability probing and remediation report |
| `scripts/dev/dispatch.py` | Environment selection and task execution |
| `scripts/dev/builder.py` | Builder VM lifecycle, sync and destroy gate |
| `scripts/dev/host_setup.py` | Least-privilege builder-host SSH user audit and setup script generator |
| `scripts/dev/fatseed.py` | Pure-Python cloud-init NoCloud FAT12/VFAT seed builder |
| `scripts/dev/secrets_check.py` | Secret/key/`site.env` validator |
| `scripts/dev/env_build.py` | Dev container image build |
| `scripts/dev/task_defs.py` | Task tier and thin wrapper command definitions |

## Known limitations

- No CI workflows, git hooks, offline cache/bundle or secure secret manager
  integration yet; network fetches are centralized in environment provisioning
  and `builder:create` so an offline cache seam exists.
- Builder state is client-local; state export/import is not implemented and
  Incus is not a builder backend. `builder:destroy` tracks durable state under
  `out/` and `keys/` only; `secrets/` and `site.env` are provided read-only
  inputs and are not pulled back from the builder.
- `secrets:check` is a light-tier task (dispatched into an environment);
  `doctor` includes a secrets summary on clients without an environment.
- Operator-tier commands require the light container, a configured `mgmt` SSH
  alias and credentials; they are thin wrappers over the frozen management
  scripts.
- `dist:site` renders real secrets by default; use `--mode base` for a
  secret-free smoke test when `secrets/`, `keys/` and `site.env` are absent.
- A client without KVM (such as the Hermes VM) cannot run the QEMU E2E tests;
  use a builder host with `/dev/kvm`.
