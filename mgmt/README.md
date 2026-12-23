# Management-guest change-loop setup

This directory is the source of truth for the root-owned setup on `mgmt`
(`10.10.0.2`) that runs the Git reconciliation loop. It is intentionally
outside `site.yml`: it is installed by hand as root or by bootstrap, and
reconciliation never installs or updates these files itself.

## What is installed

- `deploy` group/user, restricted `authorized_keys` (`from="10.10.0.40",restrict`),
  and `/home/deploy/.gitconfig` for the local bare repo.
- `/etc/ssh/sshd_config.d/00-homelab-deploy.conf`: listen on `10.10.0.2`,
  key-only auth, `AllowUsers deploy`, no forwarding/X11, no root login.
- Management-guest firewall rule in `scripts/render_config.py`
  (`role: management`): TCP 22 from `10.10.0.40` only (`hermes deploy ssh`).
- `/etc/sudoers.d/homelab-deploy`: only the root-owned wrappers may be run by
  `deploy` without a password.
- `/usr/local/lib/homelab-ops/`: `lib.py`, `homelab_snapshot.py`,
  `homelab_rollback.py`, `github_sync.py`.
- `/usr/local/sbin/`: `homelab-status`, `homelab-logs`, `homelab-reconcile`,
  `homelab-github-sync`, `homelab-snapshot`, `homelab-rollback`.
- `/etc/systemd/system/`: `homelab-reconcile.{service,timer}` and
  `homelab-github-sync.{service,timer}`.

The per-install deploy SSH public key is not committed (no per-install
material in this public repo). Pass `--deploy-pubkey FILE` on a fresh install;
if `/home/deploy/.ssh/authorized_keys` already exists it is preserved.
`bootstrap.sh` generates `out/bootstrap/deploy_ed25519`, installs the public
key here, and places the private key at
`/home/hermes/.ssh/mgmt_deploy_ed25519` on the Hermes VM.

`harden_bare_repo.sh` lets the `deploy` group push to `/srv/git/homelab.git`
(write access only to `objects/`, `refs/heads/`, and `refs/remotes/`) while
keeping `config` and `hooks/` root-owned, non-group-writable, and setting
`core.hooksPath=/dev/null`. It refuses a `commondir` or other unexpected
top-level entries before changing anything, and edits `config` directly with
`git config --file` so root never runs git against the deploy-writable repo.
Root git commands on the bare repo run as `deploy`; root fetches from the
working repo use the `git-upload-pack-deploy` wrapper so `upload-pack` also
runs as `deploy`.

## Install

Run as root on `mgmt` (by hand, or from a bootstrap step). Never from
reconciliation:

```fish
incus exec -T atlas:mgmt -- /srv/homelab/mgmt/install.sh
```

On a fresh management guest where the deploy key is not yet installed:

```fish
incus exec -T atlas:mgmt -- /srv/homelab/mgmt/install.sh --deploy-pubkey /path/to/mgmt_deploy_ed25519.pub
```

Bootstrap passes `--no-start` so timers are enabled but not started until
`bootstrap-finalize.yml` starts both reconcile and GitHub-sync timers.

Changes under `mgmt/` are classified as manual-management changes by
`scripts/reconcile.py`: reconciliation stops at `needs_manual_mgmt` until the
operator records a root-only `manual-mgmt` approval for that commit.
