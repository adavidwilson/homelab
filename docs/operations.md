# Operating the management change loop

The management guest (`mgmt`, `10.10.0.2`) owns the live OpenTofu state and
reconciles the service guests from its local bare repository
`/srv/git/homelab.git`. The GitHub remote is a public mirror; `mgmt` pulls it
on its own timer.

## Reconciliation model

- `homelab-reconcile.timer` runs every 15 minutes and invokes
  `/usr/local/sbin/homelab-reconcile`, which executes
  `/srv/homelab/scripts/reconcile.py --once`.
- `homelab-github-sync.timer` runs every 15 minutes (offset) and
  fast-forwards `/srv/git/homelab.git` `main` from public GitHub `main` when
  that is a fast-forward; it never moves `main` backwards or through a
  divergence.
- `/var/lib/homelab/applied-commit` records the last commit for which both
  OpenTofu apply and the scoped Ansible play succeeded. A commit is not
  considered applied just because the OpenTofu plan is empty; role- or
  catalog-only changes still run Ansible for the affected guests.
- Ansible is limited to guests affected by the commit. Shared Ansible inputs
  (`site.yml`, `ansible.cfg`, requirements, `base` role, `render_config.py`,
  or unknown files) fall back to all service guests. `site.yml` excludes the
  management group.
- Destructive OpenTofu plans (`delete`/replacement) stop at
  `needs_approval` and are never applied automatically.
- Management-role changes are reported as `needs_manual_mgmt`; they need the
  separate hand-run management step and are not applied by `site.yml`.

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
repo and run those helpers through `sudo`.

## Least privilege

- The Hermes VM has no Incus client certificate and no Wi-Fi, Tailscale,
  deSEC or signing secrets; it reaches management only over `homelab0` as the
  unprivileged `deploy` user and through the root-owned helpers.
- The host IncusOS API (`:8443`) remains blocked from the Hermes VM.
- `mgmt` keeps its own Incus certificate, site secrets and host access.
- The GitHub fine-grained token lives only on the Hermes VM (mode `0600`) with
  repository `Contents: read/write` and an expiry; `mgmt` reads public GitHub
  without a token.
