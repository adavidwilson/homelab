# Installation, seed provisioning and operator bootstrap

The appliance image is Wi-Fi-ready on first boot: it gets onto Wi-Fi, joins the
tailnet, and installs the signed `incus` and `gpu-support` applications baked
into the install image's seed-data partition. It creates no management guest
and contains no bootstrap service. The operator then runs `scripts/bootstrap.sh`
from a trusted machine on the tailnet; bootstrap drives the same OpenTofu root
and Ansible playbooks used by ongoing reconciliation.

## Install seed modes

`scripts/make_seed.py` renders install seed tar archives from templates in the
script plus (for real mode) `secrets/` and `site.env`:

| Mode | Files | Purpose |
|---|---|---|
| `base` | `install.yaml`, `applications.yaml`, `incus.yaml`, `update.yaml` | Credential-free seed (the public base image itself ships an empty seed tar area and the baked app header separately). |
| `test-wired` | above + `network.yaml` (virtio NIC MAC, DHCP), `kernel.yaml` (serial console), `probe.yaml`, `provider.yaml` | QEMU E2E wired baseline. |
| `test-wifi` | above + `wifi.yaml` (SSID `incusos-test`/PSK `incusos-test-psk`), Wi-Fi `network.yaml` with `hwaddr: auto` and LAN-drop rules | QEMU E2E Wi-Fi with the in-image mac80211_hwsim/hostapd AP simulator. |
| `test-tailnet` | `test-wifi` + real `services.yaml` Tailscale auth key + `real_tailnet_test: true` probe | QEMU real-tailnet join test (`scripts/test_real_tailnet_e2e.py`); uses the reusable operator auth key. |
| `real` | `network.yaml` (Wi-Fi auto + Tailscale UDP 41641 accept + drop), `wifi.yaml` (from secrets), `services.yaml` (Tailscale), `provider.yaml` (custom update URL + update CA), `install.yaml` (strict Secure Boot + NVMe target), `applications.yaml` (incus), `incus.yaml` (admin client cert preseed + defaults), `update.yaml` (custom channel, 6h checks, maintenance window, auto-reboot, `skip_startup_check: true`) | Deployment site seed rendered from `secrets/wifi-ssid`, `secrets/wifi-password`, `secrets/tailscale-authkey`, `keys/admin-client.crt`, `keys/update-ca.crt` and `site.env`. |

`real` mode refuses to render when Wi-Fi credentials or the Tailscale key look
like placeholders (override with `--allow-placeholder` only for a clearly
non-deployable demo image).

### `site.env` variables

Copy `site.env.example` to `site.env` (gitignored; keep it with the repo on the
operator machine):

| Variable | Meaning |
|---|---|
| `SITE_HOSTNAME` | IncusOS hostname (default `atlas`). |
| `SITE_TIMEZONE` | IANA timezone (default `America/New_York`). |
| `LAB_DOMAIN` | Delegated lab DNS zone for Caddy/tailnet services (placeholder `lab.example.com`). |
| `UPDATE_SERVER_URL` | Base URL of the signed custom update mirror (must serve `index.sjson` at its root; e.g. `http://10.10.0.3:8080/os`). |
| `UPDATE_CHANNEL` | Channel string published with `publish_update.py` (default `custom`). |
| `CADDY_ACME_MODE` | `staging` (default) or `production`; selects the Let's Encrypt directory. |
| `CADDY_ACME_EMAIL` | ACME account email (default `admin@<lab_domain>`). |
| `ENABLE_HERMES` | `false` skips deploying/using the Hermes VM for small test hosts (default `true`). |

`scripts/render_config.py` also accepts internal test/override keys
(`TEST_PROFILE`, `HERMES_ANSIBLE_CONNECTION`, and `CADDY_*`/`*_IPV4`/`*_NAME`
name/address overrides); production site configuration only needs the keys in
the table above.

### Credentials required by mode

- `real` seed: `secrets/wifi-ssid`, `secrets/wifi-password`,
  `secrets/tailscale-authkey`, `keys/admin-client.crt`, `keys/update-ca.crt`.
- Operator bootstrap additionally needs `keys/admin-client.key`,
  `secrets/desec-token`, `out/artifacts/caddy` (+ `.sha256`), an existing
  signed `out/update-mirror/index.json`, and `site.env`.

Create secret files yourself with mode `0600` in a `0700` `secrets/` directory
(see `docs/development.md` for `secrets:check`). Never commit or paste secret
values into chat or logs.

## Delivering the seed

### Option A — one-USB site image (simple, secret-bearing)

```bash
./bin/mise run dist:site -- <VER> --single-usb
```

This embeds the rendered seed in the base image and writes
`out/deploy/atlas.iso`, `out/deploy/atlas.img`, `atlas.seed.tar` and
`atlas.sha256`. The image contains the Wi-Fi PSK and Tailscale auth key in
plaintext on the seed partition. Treat it as a secret; after installation the
target disk's seed partition is scrubbed on first boot, but destroy/overwrite
the USB media when done and treat the stored image/seed tar accordingly. Use a
Tailscale auth key you can revoke/rotate after installation and rotate the
Wi-Fi PSK if media is lost.

### Option B — base image + separate SEED_DATA USB (default, recommended)

```bash
./bin/mise run dist:site -- <VER>
```

This creates:

- `out/deploy/atlas.iso` / `atlas.img` — public base image with an empty seed
  tar area (no credentials; contains only the baked signed `incus` and
  `gpu-support` artifacts/header).
- `out/deploy/atlas-seed.img` — a 16 MiB FAT filesystem labelled `SEED_DATA`
  containing the rendered seed files.
- `out/deploy/atlas.seed.tar` — the rendered seed tar (guard it); checksums in
  `atlas.sha256`.

Write the base image and seed image to two USB sticks. Boot the base image
with the seed USB attached. IncusOS's seed loader prefers
`/dev/disk/by-partlabel/SEED_DATA` or `/dev/disk/by-label/SEED_DATA` over the
media's own `seed-data` partition; the installer reads `install.yaml` from the
external seed, installs, then `CleanupPostInstall` copies the other seed files
(except `install.*`) to the target's seed partition. First boot merges Wi-Fi
settings, applies services, saves state and scrubs credentials from the target
seed partition. Remove the seed USB after install.

## Unattended boot and install flow

1. Write the image to a USB stick (`dd if=out/deploy/atlas.img of=/dev/sdX
   bs=4M status=progress conv=fsync`; the `.iso` is a GPT disk image with
   2048-byte logical sectors for virtual CD-ROM/ISO boot, not ISO9660).
2. Firmware: enable UEFI boot (CSM off), TPM 2.0 (Intel PTT), and Secure Boot
   **Setup Mode** if custom keys can be enrolled (clear/restore setup keys).
   Set USB as a boot device if needed.
3. Boot the USB. On first boot in Setup Mode, systemd-boot enrolls the image's
   embedded Secure Boot keys (`\loader\keys\auto`) and reboots automatically.
4. The installer finds `install.yaml`, selects the NVMe target (`bus: nvme`,
   ≥50 GiB), checks Secure Boot is enabled and TPM 2.0 works, wipes/partitions
   and encrypts the disk, copies ESP/seed/verity/usr partitions, records
   `IncusOSInstallComplete` in firmware variables and reboots
   (`force_reboot: true`). Remove the USB at reboot; if the media is left
   attached, IncusOS detects the completed flag and asks for removal instead
   of reinstalling.
5. First installed boot: TPM unseals the disk; `ApplyWifiSeed` merges
   `wifi.yaml` into `network.yaml`, writes the iwd profile in `/var/lib/iwd`,
   starts iwd; networkd DHCPs on `wlan0`; the configured firewall applies;
   credentials are scrubbed from the installed seed partition. `incus-osd`
   installs the baked signed `incus.raw` and `gpu-support.raw` sysexts from
   seed-data and starts Incus without an external update server; `apply_defaults`
   creates storage pool `local`, default network `incusbr0`, and trusts the
   admin client certificate from `incus.yaml`. If `services.yaml` enables
   Tailscale, `tailscaled` joins the tailnet with the configured auth key.
   The production `update.yaml` sets `skip_startup_check: true` because the
   update-server guest is started by the Incus application; scheduled
   maintenance-window checks and manual API checks run once it is reachable.
6. From a machine on the tailnet, run the operator bootstrap:
   `./bin/mise run bootstrap -- --host <tailnet-ip>` (or
   `scripts/bootstrap.sh --host <tailnet-ip>` in a suitable operator
   environment). It creates `homelab0` and the management guest, initializes
   it, deploys the service guests, and hands OpenTofu state to the management
   guest's reconciliation timer.

### Manual steps that cannot be assumed unattended

- Enabling TPM 2.0 (Intel PTT) and UEFI boot in firmware.
- Enrolling custom Secure Boot keys: automatic only if firmware exposes Setup
  Mode/`loader/keys/auto`. On firmware without custom-key enrollment, either
  keep the vendor Microsoft keys (our UKIs fail Secure Boot) or use
  `seed/templates/install-degraded.yaml` (`security.missing_secure_boot:
  true`), disable Secure Boot and rely on TPM-sealed encryption — a deliberate,
  documented security trade-off.
- Approving the Tailscale subnet route `10.10.0.0/24` in the tailnet console
  (and approving the device if your tailnet requires it).
- Running the operator bootstrap to deploy `mgmt`, `update-server`, `caddy`,
  `dns`, `monitoring`, `test-app` and `hermes` (see below and
  `docs/architecture.md`).
- Retrieving the auto-generated LUKS recovery key from the IncusOS console/API
  and storing it offline; a firmware/BIOS change that alters Secure Boot/TPM
  measurements will require it.

## Recovery key handling

On first boot IncusOS generates an encryption recovery key and binds LUKS to
TPM PCRs. Retrieve it once via the local console or the IncusOS security API
and store it offline (for example mode `0600` under an encrypted/offline
backup). The security API response also contains live LUKS and ZFS recovery
keys: do not dump or log its raw JSON or paste it into chat/tickets. Read only
the non-secret fields you need (for example certificate and
`encryption_recovery_keys_retrieved` booleans), mark the key retrieved after it
is stored offline, and rotate it if it was exposed. See `docs/security.md`.

## Seed reference templates

`seed/templates/` contains reference YAML files documenting every field;
rendered files are generated by `scripts/make_seed.py`:

`network.yaml`, `wifi.yaml`, `install.yaml`, `install-degraded.yaml`,
`incus.yaml`, `services.yaml`, `update.yaml`, `provider.yaml`,
`applications.yaml`, `kernel.yaml`.

## Operator bootstrap

### Prerequisites

On the operator machine:

- tailnet membership with access to the host Incus API on port 8443;
- the pinned tooling (`incus` client, OpenTofu, Ansible with
  `community.general`, OpenSSH client, OpenSSL, Python 3) — the mise operator
  tier provisions this, or use a host with them installed;
- a repo checkout with `keys/admin-client.crt` and protected
  `keys/admin-client.key`, `secrets/desec-token`, `site.env`;
- `out/artifacts/caddy` (+ `caddy.sha256`) from `./bin/mise run build:caddy`;
- `out/update-mirror/` signed update artifacts from `publish:update`.

The install seed carries only the credentials needed for first boot (Wi-Fi PSK
and Tailscale auth key), hostname/timezone, provider URL, update policy,
install target and the operator **public** admin certificate. The deSEC token,
repo checkout and management credentials are never in the image.

### Cold-start application handling

The image embeds our personal Secure Boot/update signing chain, so upstream
update artifacts cannot validate. The build therefore bakes the signed
`incus.raw` and `gpu-support.raw` sysexts into the `seed-data` partition
(behind the 16 MiB seed tar area, artifacts from 64 MiB with SHA-256 digests).
`incus-osd` installs and verifies both before the startup update check, so
first boot does not depend on a temporary update server. The install seed's
provider URL points at the internal update server (`http://10.10.0.3:8080/os`)
for later updates; production `update.yaml` skips the blocking startup check
until the update-server guest is up.

### What bootstrap does

1. Creates an isolated Incus client configuration from the operator
   certificate (`keys/admin-client.{crt,key}`), retrieves the host TLS
   certificate, and verifies the host API.
2. Generates or reuses per-install credentials: the management guest's client
   certificate (`out/bootstrap/mgmt-client.{crt,key}`, registered in the host
   trust store), the Hermes SSH key pair (`out/bootstrap/hermes_ed25519`) and
   the deploy SSH key pair (`out/bootstrap/deploy_ed25519`).
3. Packages a clean repository snapshot with `scripts/make_repo_bundle.py`
   (no secrets, keys, build outputs or `.git`; includes `mgmt/`) and renders
   `out/render/` from the catalog and `site.env`.
4. Runs the shared OpenTofu root with `-target=incus_network.homelab` and
   `-target=incus_instance.guest["mgmt"]` to create `homelab0` and the
   management container at `10.10.0.2`.
5. Runs `ansible/playbooks/bootstrap.yml`, which initializes `mgmt` (packages,
   pinned OpenTofu, repo snapshot, protected deSEC token, Hermes SSH key,
   per-install Incus client certificate, host remote config). Bootstrap then
   installs the management loop with
   `/srv/homelab/mgmt/install.sh --deploy-pubkey ... --no-start` and verifies
   `mgmt` can query the host Incus API over `homelab0`.
6. Runs the full OpenTofu root to create all service guests:
   `update-server`, `caddy`, `dns`, `monitoring`, `hermes` (unless
   `ENABLE_HERMES=false`) and `test-app`.
7. Runs `ansible/playbooks/site.yml` to configure all service guests,
   including installing the native Caddy binary into the `caddy` guest and
   staging the signed update mirror into `update-server`.
8. Runs `ansible/playbooks/bootstrap-finalize.yml`: copies OpenTofu state and
   provider lock file to `mgmt`, validates OpenTofu there, pins the Hermes SSH
   host key, configures host-only monitoring settings
   (`core.metrics_address=10.10.0.1:8444`, trusts the monitoring guest's
   metrics certificate, sets Incus native `logging.loki01.*` to
   `http://10.10.0.20:3100` with `type=loki`, `instance=incus`, types
   `lifecycle,logging`), starts the reconciliation and GitHub-sync timers, and
   writes `/srv/homelab/out/bootstrap-complete.json`. The operator wrapper
   removes its temporary Incus configuration on exit.

### Management guest access to the host

The Wi-Fi host firewall drops TCP 8443 on every interface except loopback and
`_tailscale0`. One minimal rule allows source `10.10.0.2` on `homelab0` to
TCP 8443, so the management guest talks to the host Incus API directly without
a Tailscale identity. All other guest bridges stay dropped. `mgmt` accepts SSH
from the Hermes VM (`10.10.0.40`) only for the unprivileged `deploy` user;
operator/Ansible management otherwise uses the host Incus API.

### Credential lifecycle

- Wi-Fi and Tailscale install-seed secrets follow seed scrub rules: Wi-Fi
  credentials are removed after the network apply; the Tailscale auth key is
  removed only after the services seed is applied and persisted.
- The operator admin key stays on the operator machine and is not copied into
  `mgmt`.
- `mgmt` gets its own per-install client certificate and key
  (`/root/.config/incus/client.{crt,key}`), plus the pinned host certificate
  `/root/.config/incus/servercerts/<hostname>.crt`.
- The deSEC token is stored root-owned mode `0600` at
  `/srv/homelab/secrets/desec-token` on `mgmt` (for Ansible reconciliation) and
  root-owned mode `0600` at `/etc/caddy/desec.env` on the `caddy` guest
  (`EnvironmentFile` read by systemd). It is never written to Git, build logs
  or the image.
- The Hermes SSH private key (`/root/.ssh/homelab_hermes_ed25519` on `mgmt`)
  is generated per install and its public half is used in cloud-init and guest
  authorization.
- The deploy SSH key is generated per install (`out/bootstrap/deploy_ed25519`);
  its public half is installed for user `deploy` on `mgmt`, and its private
  half is copied to `/home/hermes/.ssh/mgmt_deploy_ed25519` on the Hermes VM
  with `incus file push` when `ENABLE_HERMES` is not false. With
  `ENABLE_HERMES=false` that Hermes copy is skipped.

### Idempotency and recovery

- OpenTofu resources carry `prevent_destroy` guards; the bootstrap wrapper
  reuses existing state and per-install credentials and is re-runnable on a
  fresh or interrupted deployment. Do not use re-running bootstrap as the
  day-2 update mechanism — use the reconciliation loop (`docs/operations.md`).
- Ansible roles are idempotent; the management repository and local bare Git
  remote are initialized once.
- If `mgmt` is lost, the operator state copy and repository snapshot remain
  available locally; plan an explicit recreation workflow before deleting any
  guest. The host firewall exception stays limited to the documented
  management address.
- `mgmt` keeps OpenTofu state backups under `/var/lib/homelab/state-backups/`
  before reconciliation applies changes.

## Updating an existing installation

Host updates come from the custom channel (`docs/updates.md`). Wi-Fi config
survives updates because the state file and `/var/lib/iwd` live on the
persistent encrypted partition (cleanup allowlist includes `var/lib/iwd`);
`provider.yaml`/`update.yaml` live in state after first boot. A seed partition
is not consulted for network config on later boots once state is saved.
