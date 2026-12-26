# Disaster recovery

Atlas backups use **restic**: one static binary provides client-side
encryption, chunk deduplication, compression, stdin streaming, snapshot
retention, `restic check`, and repository-to-repository `restic copy` for SFTP,
S3-compatible and local targets. `mgmt` runs the scheduled backup from its own
guest; the operator checkout drives target setup, offsite copy, rotations and
restores.

## Recovery model

- **Scope:** every catalog guest as a full export (OS, packages and runtime
  data), custom storage volumes, the platform snapshot (site settings, Tofu
  state, bare git repository bundle, management client certificate/key, host
  info and the IncusOS host system backup), and the encrypted operator kit.
- **Granularity:** full fresh-host restore, one-guest restore to a point in
  time, and file/directory restore from container guest backups.
- **Schedule:** daily at 02:30 local time (`homelab-backup.timer`), with a
  randomized delay and a 20-minute post-boot check. Guests other than `mgmt`
  are stopped for their own export and started again; `mgmt` is exported live
  with reconcile and GitHub-sync timers paused (the shared homelab lock also
  excludes reconcile/snapshot overlap). Hermes is normally paused for a few
  minutes.
- **Retention:** 7 daily, 4 weekly, 12 monthly snapshots per guest group; prune
  runs after a successful backup and offsite copies. Space cost is incremental
  because restic deduplicates across snapshots. A small Backblaze B2 bill is
  expected for the offsite copy.
- **Scenarios:** disk or host replacement, operator error, ransomware or
  compromise, and site loss. A rotated drive is a no-Internet offsite option;
  the same restic password protects it.

Backups are encrypted in transit and at rest. The restic password is generated
in `secrets/backup/<target>.pass` (0600, gitignored) on the operator; it is
never copied in plaintext onto Atlas as a standalone kit. Do not put it in
`site.env`. Keep an offline copy of the recovery material: the restic password
and `keys/`, `secrets/` (including `secrets/backup/`), `site.env`, and the
IncusOS recovery/signing keys.

## Before enabling backups

1. Complete bootstrap, then pin the tooling on `mgmt` (the pinned Incus 7.8
   client and restic 0.20.0 are installed by `mgmt/install.sh` from
   `versions.lock`). Check with:

   ```fish
   incus exec -T atlas:mgmt -- incus version
   incus exec -T atlas:mgmt -- restic version
   ```

2. Keep the operator checkout usable on one machine with:
   `keys/admin-client.{crt,key}`, `site.env`, and a writable
   `secrets/backup/` directory. The operator tool is `scripts/dr.py`; all
   commands below have matching `./bin/mise run dr:*` tasks.

## Configure backup targets

### ODROID HC2 (Armbian) over SFTP

The Armbian target needs OpenSSH server, a user, a directory and one
authorized public key; it does not need restic, root access for restic, or
Internet access from Atlas. Run the setup block from the operator:

```bash
./bin/mise run dr:target:add -- \
  --name odroid --kind sftp --role primary \
  --host <atlas-tailnet-ip> \
  --target-host <odroid-ip> --target-user backup \
  --path /srv/atlas-backups
```

The command generates `secrets/backup/odroid.key` (ed25519) and
`secrets/backup/odroid.pass`, scans and pins the ODROID host key in
`secrets/backup/odroid.known_hosts`, saves the operator config, deploys the
runtime config and credentials to `mgmt`, and prints a copy-paste block for
Armbian (`adduser`, directory creation, `authorized_keys` install). Run that
block once, then rerun the same command (or
`./bin/mise run dr:target:test -- --name odroid --host <atlas-tailnet-ip>`) to
initialize the repository. Until the repository initializes, the command
reports `pending_target_setup` and asks you to rerun it; it does not print
secrets.

`--target-host` must resolve from the operator for the initial host-key scan
and repository initialization; `--known-hosts-file FILE` accepts a pinned
file instead. `--ssh-key-file FILE` reuses an existing key. The generated
SSH arguments use `IdentitiesOnly=yes`, `BatchMode=yes`,
`StrictHostKeyChecking=yes` and a dedicated known-hosts file, so they cannot
disable or alter the operator's normal SSH configuration.

### Backblaze B2 / S3-compatible mirror

Create a B2 bucket and an application key restricted to that bucket (keep the
delete capability off the key stored on Atlas if the provider supports
key-level application keys restrictions; use a separate operator-only key for
pruning). Write the key id and application key to temporary files, then:

```bash
./bin/mise run dr:target:add -- \
  --name offsite --kind s3 --role mirror \
  --host <atlas-tailnet-ip> \
  --endpoint s3.us-west-004.backblazeb2.com \
  --bucket <bucket> --prefix atlas --region us-west-004 \
  --access-key-file ~/b2-key-id --secret-key-file ~/b2-app-key
```

The credential files are copied to `secrets/backup/offsite.access` and
`secrets/backup/offsite.secret` (0600) and into the `mgmt` runtime config;
delete the temporary files afterwards. The S3 endpoint is a hostname; restic
uses the `s3:https://...` repository URL. After target setup, run a full backup
and verify the mirror with `dr:list -- --from offsite` and `restic check` via
`homelab-backup verify --target offsite` on `mgmt`. The first offsite copy is
a full upload; subsequent copies only transfer new chunks.

`dr:prune -- --name offsite` applies the retention policy to the mirror and
needs delete permission, so run it from an operator environment that holds the
delete-capable credential or temporarily deploy a delete-capable config. The
scheduled backup job prunes the primary repository only; it never prunes the
mirror.

### Local target and rotated drive

A local target (`--kind local --path DIR`) is useful for an attached drive or
a second local copy. A rotated removable drive is a separate encrypted restic
repository populated from the primary (or the offsite mirror):

```bash
./bin/mise run dr:rotate -- --path /run/media/david/atlas-drive
```

`dr:rotate` initializes the target repository with
`--from-repo ... --copy-chunker-params` (so future copies deduplicate across
repositories), copies all snapshots from the configured primary by default
(`--from offsite` copies from the mirror), and prints the snapshot count. The
drive uses the same restic password as the source target: rotating from the
default primary uses `secrets/backup/<primary>.pass`; rotating with
`--from offsite` uses `secrets/backup/offsite.pass`. Keep the drive
encoded/encrypted when it is not mounted on the operator.

To restore directly from a rotated drive without a configured target, use the
ad-hoc local options; the repository is self-contained and opens with the
source target's password (the primary password for the default rotation):

```bash
./bin/mise run dr:restore -- \
  --host <atlas-tailnet-ip> \
  --repo /run/media/david/atlas-drive \
  --password-file secrets/backup/odroid.pass --replace
```

### Other commands

```bash
./bin/mise run dr:target:list
./bin/mise run dr:target:test -- --name odroid --host <atlas-tailnet-ip>
./bin/mise run dr:list -- --from primary
./bin/mise run dr:list -- --from offsite
./bin/mise run dr:prune -- --name offsite --dry-run
./bin/mise run dr:kit:backup
```

`dr:kit:backup` stores an encrypted restic snapshot tagged `atlas-kit`
containing `keys/`, `secrets/` and `site.env` from the operator checkout and
copies it to configured mirror targets after the primary. Run it after creating
a target and after changing keys, secrets or site settings. It is not a
substitute for an offline copy of the restic password.

## How a backup runs

`homelab-backup create` (systemd `homelab-backup.service`, timer
`homelab-backup.timer`) pauses the other homelab timers, validates the catalog
and running guests, and then:

1. Exports each non-management guest uncompressed with
   `incus export --instance-only - --compression=none`, streaming directly into
   `restic backup --stdin-from-command --stdin-filename guests/<name>.tar`.
   The guest is stopped before export and started afterwards.
2. Exports `mgmt` live after `sync` and pauses the timers; its snapshot is
   tagged live.
3. Exports any custom storage volumes to `volumes/<name>.tar`.
4. Streams the platform snapshot `platform.tar`: manifest, `site.env`, catalog,
   `secrets.tar`, `tofu-state.tar`, `git.bundle`, management client cert/key,
   host info, and the IncusOS `/os/1.0/system/:backup` system backup.
5. Copies the run's snapshots to every `mirror` target with `restic copy`
   (preserving tags/run id) and prunes the primary with the retention policy.

The run id is UTC `YYYYMMDDTHHMMSSZ`; snapshots carry `atlas-dr`, `run:<id>`
and `guest:<name>`/`volume:<name>`/`platform` tags. Status is written to
`/var/lib/homelab/backup-status.json`; inspect it with `homelab-status` on
`mgmt` or `homelab-backup status`. Failures return non-zero from the unit and
surface the error in status; run the backup manually on `mgmt` with:

```fish
incus exec -T atlas:mgmt -- /usr/local/sbin/homelab-backup create
```

If `mgmt`'s root disk is tight during a run, note that no multi-gigabyte staging
file is written: each export is streamed from `incus` into restic and the
restic cache is disabled (`--no-cache`).

## Restore runbook

### Full system onto a fresh host

This is the disaster path after disk/host replacement or site loss. The
IncusOS host itself is reproducible from the image and seed; the backup restores
the platform state and every guest.

1. Boot the same IncusOS image/seed and complete the physical install and
   Tailscale join (see `docs/provisioning.md`). Do not run `bootstrap.sh` on the
   fresh host; restore creates the `homelab0` network, `homelab` profile and
   all instances from the backup.
2. Make sure the host Incus API is reachable on port 8443 from the operator
   machine and that the operator target config has the repository (for example
   `offsite`; restore the operator `secrets/backup/` from your offline copy if
   this is a different machine).
3. Run:

   ```bash
   ./bin/mise run dr:restore -- \
     --from offsite --host <fresh-host-tailnet-ip> --replace
   ```

   Add `--run <RUN_ID>` to choose a non-latest run. `--skip-verify` skips the
   full `restic check` before restore; only use it for a time-critical restore
   after the repository has already been verified.

The restore tool verifies the restic repository, extracts the platform
manifest and Tofu state, creates the host network/profile, imports custom
volumes and all guests in catalog start order, trusts the management client
certificate from the backup, starts `mgmt` with its timers stopped, repairs the
management host certificate from the fresh host TLS endpoint, starts the other
guests and waits for Hermes SSH. It then renders the backed-up commit with the
backed-up `site.env`, runs `bootstrap-finalize.yml` with the backed-up Tofu
state so `mgmt` owns authoritative state again, runs one reconcile, and waits
for `/var/lib/homelab/reconcile-status.json` to report `healthy`. The command
prints a JSON summary including the run id, guest list and work directory.

`--replace` deletes all existing instances, custom volumes and the
`homelab0` network/profile on the target host before importing. On a truly
fresh host there is nothing to delete; on a host with existing guests it is
destructive by design. Never use `--replace` against live Atlas unless you
intend to replace its state.

After restore:

- Verify guests and health from the operator or on `mgmt`:

  ```fish
  incus list
  incus exec -T atlas:mgmt -- /usr/local/sbin/homelab-status
  incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/health_checks.py
  ```

- Confirm an empty reconciliation plan and check the backup status/timer.
- Re-enable or reconfigure backup targets if the fresh host's platform snapshot
  references a repository path that changed (target configs are included in the
  platform snapshot).

### Single guest or point-in-time guest restore

Restore one guest from a chosen run while keeping the rest of the host:

```bash
./bin/mise run dr:restore -- \
  --from offsite --host <tailnet-ip> --guest caddy --replace --run <RUN_ID>
```

The guest is stopped, deleted, re-imported from the backup and started; its
volumes, certificates and data come from the selected run. Do not use
`--guest mgmt`: restore `mgmt` only through the full-system path because its
live configuration and host trust state are part of the platform restore.
Per-guest restore does not restore custom storage volumes or the host platform
snapshot; use full restore for those.

### Files and directories

`dr:restore --file` extracts a file or directory from a container guest's
backup archive without touching the running host:

```bash
./bin/mise run dr:restore -- \
  --from offsite --guest caddy --file /etc/caddy --out ./restore-caddy
./bin/mise run dr:restore -- \
  --from offsite --guest test-app --file /root/marker --out ./restore-marker
```

Paths are checked for traversal and extracted under `--out` preserving the
path relative to the guest root. Container backups support this directly.
Incus VM backups store a disk image; file-level restore from a VM backup (for
example Hermes) is not supported by `--file` in this version—restore the VM
with `--guest hermes --replace` or perform a full-system restore.

## Failure scenarios and limitations

| Scenario | Recovery |
| --- | --- |
| `mgmt` or guest config corruption / operator error | Per-guest restore or full restore to a fresh host; previous runs provide point-in-time copies. |
| Disk or host failure | Fresh install plus `dr:restore --from ... --host ... --replace`; platform snapshot restores Tofu state and host settings. |
| Ransomware or compromise | Restore onto a fresh host from a pre-compromise run; offline/B2 copy is in a separate trust domain. Re-key credentials after recovery. |
| Site loss | Restore from the offsite S3 copy or rotated drive; site settings, keys and secrets come from the platform/kit snapshots. |
| Primary repository lost | Restore from a configured mirror with `--from offsite`; a rotated drive works with `--repo` plus `--password-file`. |

Limitations:

- The physical appliance install, Secure Boot/TPM, Wi-Fi/seed and Tailscale
  enrollment are manual outside this repository; restore starts once the fresh
  host API is reachable.
- The IncusOS system backup archive is kept in the platform snapshot for
  offline host-key/recovery use; restore installs the fresh host from the same
  image/seed and does not replay TPM-bound host disk state onto new hardware.
- Hermes is a VM and therefore supports whole-guest/full restore, not
  `--file` extraction.
- `homelab-backup` runs as a oneshot unit; a crash between guest stop and start
  can leave a guest stopped until the next successful backup or manual start.
  Check `incus list` if the host was interrupted during a backup window.
- Do not edit backup target configs with secrets on Atlas in place except
  through `dr:target:add`; `secrets/backup/` and `keys/` are gitignored. The
  offline acceptance harness is the safety net for backup/restore changes.
