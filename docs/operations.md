# Operating the management and monitoring stack

Current operational status is not stored in this repository: query the live
deployment with `homelab-status`, `/var/lib/homelab/reconcile-status.json` and
`scripts/health_checks.py` on `mgmt`. This document explains how the change
loop and monitoring stack work and how to operate them.

## Management guest and reconciliation model

The management guest (`mgmt`, `10.10.0.2`) owns the live OpenTofu state and
reconciles service guests from its local bare repository
`/srv/git/homelab.git`. GitHub is a public mirror; `mgmt` pulls it on its own
timer anonymously.

- `homelab-reconcile.timer` runs every 15 minutes and invokes
  `/usr/local/sbin/homelab-reconcile`, which advances the working tree to
  `origin/main` before loading the repo script (so a commit changing
  `scripts/reconcile.py` runs under its own code) and executes
  `/srv/homelab/scripts/reconcile.py --once`.
- `homelab-github-sync.timer` runs every 15 minutes at minutes 7, 22, 37 and
  52 and fast-forwards `/srv/git/homelab.git` `main` from public GitHub `main`
  when that is a fast-forward; it never moves `main` backwards or through a
  divergence.
- `/var/lib/homelab/applied-commit` records the last commit for which both
  OpenTofu apply and the scoped Ansible play succeeded. Before any mutation,
  `/var/lib/homelab/reconcile-dirty` records the candidate commit. Tofu or
  Ansible failure leaves the marker in place: status cannot be healthy, the
  next run targets the union of `applied..dirty-commit` and `applied..HEAD`
  (including when `HEAD` equals `applied`), and the marker is cleared only
  after both apply and Ansible succeed. A commit is not considered applied just
  because the OpenTofu plan is empty; role- or catalog-only changes still run
  Ansible for affected guests.
- Ansible is limited to guests affected by the commit. Shared Ansible inputs
  (`ansible.cfg`, requirements, the `base` role, or unknown files) fall back to
  all service guests. `scripts/render_config.py` and
  `ansible/playbooks/site.yml` are scoped semantically: rendered firewall,
  inventory and service inputs are compared between the applied baseline and
  candidate, changed plays are mapped to their target role, and any
  global/ambiguous change falls back to all service guests. `site.yml`
  excludes the management group.
- Destructive OpenTofu plans (`delete`/replacement) stop at `needs_approval`
  and are never applied automatically.
- Management-role changes are reported as `needs_manual_mgmt`; they require
  the separate hand-run management step and are not applied by `site.yml`.
- Ansible runs for service guests, not `bootstrap-finalize.yml`; host-only
  settings (monitoring metrics/logging) are codified there for fresh
  provisioning and must be applied/undone manually for live changes.

### Per-commit approvals (root only)

After completing a manual management step, or after reviewing a destructive
plan, record an approval for that exact commit as root on `mgmt` (not through
`deploy`; the command is not in sudoers and the Hermes VM must not be able to
run it):

```fish
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py manual-mgmt <commit>
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py destructive <commit>
```

Approval files live under `/var/lib/homelab/approvals/<kind>/<commit>.approved`
(mode `0600`, root-owned). Reconciliation accepts only a record whose filename
and first line match the current candidate commit, consumes it after a
successful apply, and never grants blanket approval. Revoke an unused approval
with the same command plus `--revoke`.

### Change and rollback loop

1. Record a baseline (commit, authoritative Tofu state hash, guest list and
   Caddy certificate fingerprints are in `/var/lib/homelab/baseline.json`).
2. Before applying a candidate commit, push it to the bare repo's
   `homelab-candidate` branch and run
   `sudo /usr/local/sbin/homelab-snapshot <commit>`. This pauses both timers,
   computes an isolated OpenTofu plan, refuses protected guests (`mgmt`,
   `hermes`) and non-guest/unknown changes, snapshots modified guests, backs up
   the Tofu state, and archives Caddy's `/var/lib/caddy` with certificate
   fingerprints.
3. Push the candidate commit to `main` on the local bare repo and run
   `sudo /usr/local/sbin/homelab-reconcile` (or wait for the timer).
4. Verify affected services and health status.
5. Roll back with `sudo /usr/local/sbin/homelab-rollback <change-id>`: deletes
   only instances recorded as created by that change, restores the recorded
   Tofu state, resets local/bare `main` and the applied commit to the baseline,
   applies baseline config updates only for recorded modified guests, restores
   their snapshots, restores Caddy's `/var/lib/caddy` and verifies its
   certificate files are byte-identical, then runs health checks. It refuses
   names outside the recorded manifest and refuses `mgmt`/`hermes`.
6. After rollback is proven, push the same commit to GitHub `main` and run
   `sudo /usr/local/sbin/homelab-reconcile --resume --pull-github` to enable
   the timers, pull GitHub and reconcile immediately.

The root-owned helpers live under `/usr/local/lib/homelab-ops/` and
`/usr/local/sbin/`; they are installed by hand or by bootstrap and are not
updated by repo reconciliation. The unprivileged `deploy` SSH user may only
push to the bare repo (write access confined to `objects/` and `refs/heads/`;
`config` and `hooks/` stay root-owned/read-only with `core.hooksPath=/dev/null`)
and run those helpers through sudo. Root git commands in the helpers also pass
`-c core.hooksPath=/dev/null`; root operations on the bare repo run as
`deploy`.

The management setup bundle in `mgmt/` is the repo source for the deploy user,
SSH configuration, firewall rule, sudoers, wrappers, snapshot/rollback helpers
and GitHub-sync units. It is installed only by hand as root or by bootstrap
(`mgmt/install.sh`), never by reconciliation; commits touching `mgmt/` stop at
`needs_manual_mgmt` until a root-only per-commit approval is recorded. The
per-install deploy public key is not committed. Root fetches from the working
repo use `/usr/local/lib/homelab-ops/git-upload-pack-deploy` so `upload-pack`
also runs as `deploy`; the installer refuses a `commondir` or other unexpected
bare-repo entries before touching it.

## Monitoring stack

- The `monitoring` guest (`10.10.0.20`) runs Prometheus 3.17.0, Grafana 13.4.1
  and Loki 3.7.11 from pinned archives in `versions.lock`. Prometheus keeps 30
  days of metrics (`--storage.tsdb.retention.time=30d`); Loki keeps 14 days of
  logs (`retention_period: 336h`).
- Prometheus listens on `127.0.0.1:9090` and scrapes the IncusOS host at
  `https://10.10.0.1:8444/1.0/metrics` with a `metrics`-type client certificate
  generated and kept inside the guest (`/etc/prometheus/tls/metrics.{crt,key}`).
  The host certificate is verified against the pinned public host certificate
  (`/root/.config/incus/servercerts/<hostname>.crt` copied to
  `/etc/prometheus/tls/incus-host.crt`) with `server_name` set to
  `SITE_HOSTNAME`.
- Host-side settings remain outside the rollback helpers and must be applied
  and undone manually during day-2 operations: setting
  `core.metrics_address=10.10.0.1:8444`, trusting the monitoring guest's
  metrics certificate, and sending Incus server logs directly to Loki through
  Incus's native `logging.loki01.*` server configuration
  (`target.type=loki`, `target.address=http://10.10.0.20:3100`,
  `target.instance=incus`, `types=lifecycle,logging`). The same host settings
  are codified in `ansible/playbooks/bootstrap-finalize.yml` so fresh
  bootstrap reprovisions them. Before rolling back a change with host-side
  monitoring settings, undo those settings first; the rollback helper only
  manages repo/Tofu/guest state.
- Loki listens on `0.0.0.0:3100`; the guest firewall admits only the host
  (`10.10.0.1`). No Alloy or syslog collector is used.
- Grafana listens on `0.0.0.0:3000`, is exposed through Caddy at
  `grafana.<lab_domain>` on the wildcard certificate, and requires login.
  Prometheus and Loki are not exposed through Caddy (404). The Grafana admin
  password is generated inside the guest at `/etc/grafana/admin-password`
  (`0600`, root) and used through `/etc/grafana/grafana.env`; retrieve it over
  the management path, never commit it. The provisioned dashboard is the
  official Incus dashboard (ID 19727 revision 15, datasource-bound); its Loki
  panels use Incus's native `app="incus"` / `type` / `instance="$job"` labels.
- Health checks in `scripts/health_checks.py` cover the catalog guests and the
  monitoring services (Prometheus/Loki ready, Grafana health, datasources,
  dashboard, TLS files, retention config, listeners, host API blocked, metrics
  requiring a cert, Prometheus target up and Incus logs in Loki).

## Least privilege

- The Hermes VM has no Incus client certificate and no Wi-Fi, Tailscale,
  deSEC or signing secrets; it reaches management only over `homelab0` as the
  unprivileged `deploy` user and through the root-owned helpers.
- The host IncusOS API (`:8443`) remains blocked from the Hermes VM and from
  every guest except `mgmt` (`10.10.0.2`).
- `mgmt` keeps its own per-install Incus certificate, site secrets and host
  access. Its SSH daemon listens on `10.10.0.2`, allows only `deploy`, key-only
  authentication, no forwarding, and the guest firewall allows port 22 only
  from the Hermes VM.
