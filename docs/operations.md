# Operations, reconciliation and monitoring

Live status is not stored in this repository: run `homelab-status`, read
`/var/lib/homelab/reconcile-status.json`, or run `scripts/health_checks.py` on
`mgmt`.

## Management and reconciliation

`mgmt` (`10.10.0.2`) owns the live OpenTofu state and reconciles guests from
`/srv/git/homelab.git`; GitHub is a public mirror that `mgmt` pulls
anonymously. `homelab-reconcile.timer` runs every 15 minutes via
`/usr/local/sbin/homelab-reconcile`, which advances the working tree to
`origin/main` before loading the repo script. `homelab-github-sync.timer` runs
at minutes 7, 22, 37 and 52 and fast-forwards the bare repo's `main` from
GitHub only when that is a fast-forward.

`/var/lib/homelab/applied-commit` records the last commit whose OpenTofu apply
and scoped Ansible both succeeded. Before mutation,
`/var/lib/homelab/reconcile-dirty` records the candidate; on failure it stays,
status cannot be healthy, and the next run targets the union of
`applied..dirty` and `applied..HEAD`. Empty plans still run Ansible for
affected guests. Ansible is scoped to changed guests and roles; shared or
ambiguous changes fall back to all service guests; `site.yml` excludes `mgmt`.
Destructive plans stop at `needs_approval`; changes under `mgmt/` stop at
`needs_manual_mgmt` until a root-only approval is recorded. Host-only
monitoring settings are outside rollback and must be applied and undone
manually.

Approvals (root on `mgmt`, not through `deploy`):

```fish
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py manual-mgmt <commit>
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py destructive <commit>
```

Approval files live under `/var/lib/homelab/approvals/<kind>/<commit>.approved`
(0600, root), are bound to the exact commit, consumed after success, and
revoked with `--revoke`.

Change and rollback loop: push the candidate to `homelab-candidate`, run
`sudo /usr/local/sbin/homelab-snapshot <commit>` (pauses timers, records the
baseline, refuses `mgmt`/`hermes`, snapshots guests, Tofu state and Caddy data),
push to bare `main` and reconcile, verify, then roll back with
`sudo /usr/local/sbin/homelab-rollback <change-id>` (deletes only created
instances, restores Tofu state, guest snapshots and Caddy certs, resets `main`
and the applied commit, verifies health; refuses `mgmt`/`hermes`). After a
proven rollback, push the same commit to GitHub `main` and run
`sudo /usr/local/sbin/homelab-reconcile --resume --pull-github`.

The root-owned helpers in `/usr/local/lib/homelab-ops/` and `/usr/local/sbin/`
are installed by hand or bootstrap, not by reconciliation. `deploy` may only
push to the bare repo (objects/refs only; config and hooks root-owned with
hooks disabled) and run the wrappers through sudo.

## Jellyfin

`jellyfin` (`10.10.0.30`) runs pinned `jellyfin-server`/`jellyfin-web` and
`jellyfin-ffmpeg8` from the official Debian repository. The Incus `gpu` device
passes `/dev/dri/renderD128` with gid 991 (`render`); the role configures
Quick Sync, H.264/HEVC/VP9/AV1 decode and HEVC/H.264 encode (Low-Power on) and
smoke-tests a QSV encode. If `/dev/dri` is absent the role leaves Jellyfin on
software transcoding instead of failing. Libraries are `Movies` at
`/mnt/media/movies` and
`TV Shows` at `/mnt/media/tv`. The admin user is `david`; its generated
password is `/etc/jellyfin-admin-password` in the guest (0600 root):

```fish
incus exec -T atlas:jellyfin -- cat /etc/jellyfin-admin-password
```

Tailnet clients use `https://jellyfin.<lab_domain>` through Caddy. LAN Rokus use
the same HTTPS name through the `lan-jellyfin-tls` proxy device on `caddy`
(host TCP 443 to Caddy's Jellyfin-only TCP 9443 listener); the host `wlan0`
firewall accepts TCP 443 from the LAN. Plain HTTP 8096 stays on `homelab0` and
is reachable only from Caddy. The router must resolve `jellyfin.<lab_domain>` to
Atlas's LAN IP; casting from an HTTPS server also needs the JellyRock Companion
plugin. Streaming files go under `/mnt/media`; the lossless archive stays
off Atlas. `/usr/local/sbin/jellyfin-admin refresh` triggers a library scan.

## Monitoring

`monitoring` (`10.10.0.20`) runs pinned Prometheus, Grafana and Loki from
`versions.lock`. Prometheus listens on `127.0.0.1:9090` and scrapes
`https://10.10.0.1:8444/1.0/metrics` with a client certificate generated inside
the guest (30-day retention). Loki listens on `0.0.0.0:3100` (14-day
retention), receives Incus server logs directly via host `logging.loki01.*`
(`http://10.10.0.20:3100`, `instance=incus`, types `lifecycle,logging`), and
admits only the host; no Alloy or syslog collector is used. Grafana listens on
3000, is exposed through Caddy at `grafana.<lab_domain>`, and its admin password
is generated at `/etc/grafana/admin-password` (0600 root; env file
`/etc/grafana/grafana.env`). Prometheus and Loki are not exposed through Caddy.
Host settings (`core.metrics_address=10.10.0.1:8444`, trusting the metrics
certificate, Loki logging) are codified in
`ansible/playbooks/bootstrap-finalize.yml`; for live changes apply and undo them
manually and undo them before any rollback.

`scripts/health_checks.py` checks catalog guests, monitoring readiness,
datasources, dashboard, TLS files, retention, listeners, host API blocking,
metrics authentication and Incus logs in Loki, plus Jellyfin and torq health,
GPU device access and their Caddy routes.

## torq

`torq` (`10.10.0.31`) runs the pinned static binary extracted from the torq
container image; SQLite, attachments and daily backup archives (7 kept) live in
`/var/lib/torq`. It is reachable only at `https://torq.<lab_domain>` through
Caddy with local password sign-in; create the administrator account on the
first visit and configure reminders through the ntfy webhook.

## Wired LAN recovery (Wi-Fi down)

The real seed also configures the single wired Ethernet port as `ethernet`
(`hwaddr: auto`, DHCP, `route_metric: 100`, `required_for_online: no`), while
Wi-Fi uses `route_metric: 600`: plugging in a cable makes Ethernet the
preferred default route automatically and unplugging it returns to Wi-Fi. Its
firewall rules accept TCP 8443 from RFC1918 sources, so on a small offline LAN
with a DHCP server (a travel router or laptop connection sharing) the IncusOS
API is reachable there with the operator client certificate. The seed is only
merged on first installed boot; an existing host keeps its stored network
configuration across OS updates and needs the complete config `PUT` once to add
the wired interface and metrics. Apply it with
`./bin/mise run network:apply -- --host atlas` (idempotent; `--dry-run` shows
the planned interfaces). To do it by hand:

1. Plug the host into the recovery LAN and find its DHCP lease.
2. Talk to the API with `keys/admin-client.{crt,key}` and the host's pinned
   certificate, resolving the certificate name to the LAN address:

   ```bash
   curl --cert keys/admin-client.crt --key keys/admin-client.key \
     --cacert <pinned-atlas-cert> --resolve atlas:8443:<lan-ip> \
     https://atlas:8443/os/1.0/system/network
   ```

3. `PUT` the complete `{"config": ...}` document with the updated Wi-Fi
   `wireless` SSID/passphrase; if a `confirmation_timeout` is set, confirm with
   `POST /os/1.0/system/network/:confirm` before it expires.
4. Verify the Wi-Fi interface reconnects and the cable can be removed.

## Backups and disaster recovery

`homelab-backup.timer` runs the versioned restic backup from `mgmt` daily at
02:30 (pausing reconciliation/GitHub sync and stopping each guest for its
export), copies snapshots to configured mirrors, and keeps 7 daily, 4 weekly
and 12 monthly snapshots. Target setup, offsite copy, rotated drives and the
full restore runbooks are in
[disaster-recovery.md](disaster-recovery.md). `homelab-status` on
`mgmt` reports the last backup state from
`/var/lib/homelab/backup-status.json`; each guest export logs progress and an
average transfer rate every 30 seconds plus completion totals to
`/var/lib/homelab/backup.log` (follow with
`incus exec -T atlas:mgmt -- tail -f /var/lib/homelab/backup.log`). The backup
is independent of the existing snapshot/rollback helpers used for ordinary
change approvals.
