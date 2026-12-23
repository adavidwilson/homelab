# Operating the management change loop

The management guest (`mgmt`, `10.10.0.2`) owns the live OpenTofu state and
reconciles the service guests from its local bare repository
`/srv/git/homelab.git`. The GitHub remote is a public mirror; `mgmt` pulls it
on its own timer.

## Reconciliation model

- `homelab-reconcile.timer` runs every 15 minutes and invokes
  `/usr/local/sbin/homelab-reconcile`, which executes
  `/srv/homelab/scripts/reconcile.py --once`. The root-owned wrapper advances
  the working tree to `origin/main` before loading the repo script, so a
  commit that changes `scripts/reconcile.py` is interpreted by its own code.
- `homelab-github-sync.timer` runs every 15 minutes (offset) and
  fast-forwards `/srv/git/homelab.git` `main` from public GitHub `main` when
  that is a fast-forward; it never moves `main` backwards or through a
  divergence.
- `/var/lib/homelab/applied-commit` records the last commit for which both
  OpenTofu apply and the scoped Ansible play succeeded. It is left at the last
  good commit while a change is applied; before any mutation a separate
  `/var/lib/homelab/reconcile-dirty` marker records the candidate commit.
  Tofu or Ansible failure leaves the marker in place: status cannot be healthy,
  the next run computes targets as the union of `applied..dirty-commit` and
  `applied..HEAD` (including when `HEAD` equals `applied`), keeping the
  affected guest set and any manual-mgmt approval gate, and the marker is
  cleared only after both apply and Ansible succeed. A successful rollback
  clears the marker; a failed or partial rollback leaves it in place. A commit
  is not considered applied just because the OpenTofu plan is empty; role- or
  catalog-only changes still run Ansible for the affected guests.
- Ansible is limited to guests affected by the commit. Shared Ansible inputs
  (`ansible.cfg`, requirements, the `base` role, or unknown files) fall back
  to all service guests. `scripts/render_config.py` and
  `ansible/playbooks/site.yml` are scoped semantically: rendered firewall,
  inventory, and service inputs are compared between the applied baseline
  and candidate, and changed plays are mapped to their target role; any
  global/ambiguous change still falls back to all service guests. `site.yml`
  excludes the management group.
- Destructive OpenTofu plans (`delete`/replacement) stop at
  `needs_approval` and are never applied automatically.
- Management-role changes are reported as `needs_manual_mgmt`; they need the
  separate hand-run management step and are not applied by `site.yml`.

## Per-commit approvals (root only)

After completing a manual management step, or after reviewing a destructive
plan, the operator records an approval for that exact commit by running as
root on `mgmt` (not through `deploy`; the command is not in sudoers and the
Hermes VM must not be able to run it):

```fish
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py manual-mgmt <commit>
incus exec -T atlas:mgmt -- python3 /srv/homelab/scripts/homelab_approve.py destructive <commit>
```

Approval files live under `/var/lib/homelab/approvals/<kind>/<commit>.approved`
(mode `0600`, root-owned). Reconciliation accepts only a record whose filename
and first line match the current candidate commit, consumes it after a
successful apply, and never grants a blanket approval. Revoke an unused
approval with the same command plus `--revoke`.

## Change and rollback loop

1. Record a baseline (commit, authoritative Tofu state hash, guest list and
   Caddy certificate fingerprints are in `/var/lib/homelab/baseline.json`).
2. Before applying a candidate commit, push it to the bare repo's
   `homelab-candidate` branch and run
   `sudo /usr/local/sbin/homelab-snapshot <commit>`. This pauses both timers,
   computes an isolated OpenTofu plan, refuses protected guests
   (`mgmt`, `hermes`) and non-guest/unknown changes, snapshots modified
   guests, backs up the Tofu state, and archives Caddy's `/var/lib/caddy`
   with certificate fingerprints.
3. Push the candidate commit to `main` on the local bare repo and run
   `sudo /usr/local/sbin/homelab-reconcile` (or wait for the timer).
4. Verify the affected services and health status.
5. Roll back with `sudo /usr/local/sbin/homelab-rollback <change-id>`:
   deletes only instances recorded as created by that change, restores the
   recorded Tofu state, resets local/bare `main` and the applied commit to
   the baseline, applies baseline config updates only for recorded modified
   guests, restores their snapshots, restores Caddy's `/var/lib/caddy` and
   verifies its certificate files are byte-identical, then runs health checks.
   It refuses names outside the recorded manifest and refuses `mgmt`/`hermes`.
6. After the rollback is proven, push the same commit to GitHub `main` and
   run `sudo /usr/local/sbin/homelab-reconcile --resume --pull-github` to
   enable the timers, pull GitHub, and reconcile immediately.

The root-owned helpers live under `/usr/local/lib/homelab-ops/` and
`/usr/local/sbin/`; they are installed by hand and are not updated by repo
reconciliation. The unprivileged `deploy` SSH user may only push to the bare
repo (write access confined to `objects/` and `refs/heads/`; `config` and
`hooks/` stay root-owned/read-only with `core.hooksPath=/dev/null`) and run
those helpers through `sudo`. Root git commands in the helpers also pass
`-c core.hooksPath=/dev/null`.

The management setup bundle in `mgmt/` is the repo source for the deploy user,
SSH configuration, firewall rule, sudoers, wrappers, snapshot/rollback helpers
and GitHub sync units. It is installed only by hand as root or by bootstrap
(`mgmt/install.sh`), never by reconciliation; commits touching `mgmt/` stop at
`needs_manual_mgmt` until a root-only per-commit approval is recorded. The
per-install deploy public key is not committed. Root-owned git operations on
the bare repo run as the unprivileged `deploy` user, and root fetches from the
working repo use `/usr/local/lib/homelab-ops/git-upload-pack-deploy` so
`upload-pack` also runs as `deploy`; the installer refuses a `commondir` or
other unexpected bare-repo entries before touching it.

## Monitoring stack

- The `monitoring` guest (`10.10.0.20`) runs Prometheus, Grafana, and Loki
  from pinned archives in `versions.lock`. Prometheus keeps 30 days of
  metrics; Loki keeps 14 days of logs.
- Prometheus scrapes the IncusOS host at `https://10.10.0.1:8444/1.0/metrics`
  with a `metrics`-type certificate whose private key is generated and kept
  inside the guest. The host certificate is verified with the pinned public
  host certificate and `server_name: atlas`.
- Host-side settings remain outside the rollback helpers and must be applied
  and undone manually during day-2 operations: setting
  `core.metrics_address=10.10.0.1:8444`, trusting the guest's metrics
  certificate, and sending Incus server logs directly to Loki through Incus's
  native `logging.loki01.*` server configuration (`http://10.10.0.20:3100`,
  `target.instance=incus`, types `lifecycle,logging`). These same host settings
  are codified in `ansible/playbooks/bootstrap-finalize.yml` so a fresh
  `bootstrap.sh` reprovision configures them automatically. Loki listens on
  `10.10.0.20:3100` but the guest firewall admits only the host
  (`10.10.0.1`); no Alloy or syslog collector is used.
- Before rolling back a change that had host-side monitoring settings
  applied, undo those host settings first; the rollback helper only manages
  repo/Tofu/guest state.
- Grafana is exposed through Caddy at `grafana.<lab_domain>` on the existing
  wildcard certificate; Prometheus and Loki are not exposed through Caddy.
  The Grafana admin password is generated inside the guest at
  `/etc/grafana/admin-password` (root-only). The provisioned dashboard is the
  official Incus dashboard (ID 19727 revision 15, datasource-bound); its Loki
  panels use Incus's native `app="incus"` / `type` / `instance="$job"` labels.

## Least privilege

- The Hermes VM has no Incus client certificate and no Wi-Fi, Tailscale,
  deSEC or signing secrets; it reaches management only over `homelab0` as the
  unprivileged `deploy` user and through the root-owned helpers.
- The host IncusOS API (`:8443`) remains blocked from the Hermes VM.
- `mgmt` keeps its own Incus certificate, site secrets and host access.
- The GitHub fine-grained token lives only on the Hermes VM (mode `0600`) with
  repository `Contents: read/write` and an expiry; `mgmt` reads public GitHub
  without a token.
