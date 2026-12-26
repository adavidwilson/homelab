# Security model

Upstream IncusOS guarantees are preserved: Secure Boot for UKIs/systemd-boot
with our personal key chain (public certificates embedded, private keys only in
`keys/incusos/`, gitignored 0700/0600; systemd-boot auto-enrolls from
`\loader\keys\auto` in Setup Mode), TPM 2.0 measured boot with PCR-sealed LUKS
root, encrypted root/state (`/var/lib/incus-os/state.txt`, `/var/lib/iwd`,
Tailscale state), dm-verity signed usr images and A/B updates, and mTLS-only API
management with no host SSH.

What differs or is weaker:

- Custom update trust root: images embed our personal root/update CA and UKI
  keys, so upstream update servers cannot be trusted. The appliance uses the
  custom signed mirror (`provider.yaml` `server_url`/`update_ca`); signed
  `incus`/`gpu-support` apps are baked into seed-data so first boot does not
  need that mirror.
- Secure Boot on restrictive N100 firmware: if firmware cannot enroll our keys,
  upstream's degraded mode (`security.missing_secure_boot: true`, Secure Boot
  disabled, physical TPM still required) is the only path;
  `seed/templates/install-degraded.yaml` is provided.
- Test overlay: QEMU test images add hostapd/dnsmasq/mac80211_hwsim and a root
  probe; production images do not contain them — do not deploy test images.

Credentials and secrets:

- Install seed secrets (`wifi.yaml` PSK, `services.yaml` Tailscale auth key) are
  scrubbed from the installed seed partition on first boot: Wi-Fi credentials
  after the network apply; the Tailscale key only after services are applied and
  persisted. A single-USB site image and its `atlas.seed.tar` retain plaintext
  credentials until overwritten — treat them as secrets and rotate the
  Tailscale key/Wi-Fi PSK if exposed. The default two-USB flow keeps the base
  image credential-free.
- Secrets are never logged; code logs SSIDs and state, not passphrases or auth
  keys, and seed tests/probes assert credentials are absent from journal and
  seed.
- The deSEC token exists only in the operator's gitignored `secrets/` checkout
  and root-owned 0600 on `mgmt` (`/srv/homelab/secrets/desec-token`) and `caddy`
  (`/etc/caddy/desec.env`), never in images or seeds. The admin client
  certificate is the least-privilege management credential (public half in
  `incus.yaml`; private key stays in `keys/`). The monitoring metrics key stays
  in the monitoring guest; Grafana's admin password is generated in-guest at
  `/etc/grafana/admin-password` (0600 root). Hermes has no Incus client
  certificate and no Wi-Fi/Tailscale/deSEC/signing secrets; it reaches
  management only as `deploy`.
- Signing keys in `keys/incusos/` (Secure Boot PK/KEK/DB, root/update CA,
  SSL/verity certs) must be backed up offline; losing them prevents signing
  updates existing appliances trust. Private keys are never embedded; public
  certificates are validation inputs. Signed Secure Boot key updates ship as
  gzip tarballs (`docs/updates.md`).
- Backup repositories are restic-encrypted; passwords, SFTP keys, known_hosts
  and S3 credentials live only in operator `secrets/backup/` (0600) and root
  runtime files on `mgmt` (`/etc/homelab/backup`, mode 0600). The
  `dr:kit:backup` snapshot stores the operator kit encrypted in the repository;
  keep the restic password and an offline copy of the kit outside Atlas. The
  runtime backup code streams guest exports and never prints passwords or
  keys. `dr:restore` pins the fresh host's TLS certificate from its API
  endpoint before using it; do not use a shared or public target repository
  password.

Recovery-key handling: the IncusOS security API returns live LUKS, ZFS and
drive keys alongside non-secret fields. Never dump, log or paste its raw JSON.
Retrieve keys to protected offline storage (0600), read only allow-listed
non-secret fields for verification, mark retrieved only after the offline copy
exists, and rotate exposed keys (LUKS via the security API, ZFS via the
signed-script `change-key` path), then verify after reboot.
