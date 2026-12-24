# Management-guest setup

This directory is the source of truth for the root-owned change-loop setup on
`mgmt` (`10.10.0.2`). It is installed by hand as root or by bootstrap
(`mgmt/install.sh`), never by reconciliation; commits changing `mgmt/` stop at
`needs_manual_mgmt` until an approval is recorded.

It installs the `deploy` user/group and restricted key-only SSH (`AllowUsers
deploy`, no forwarding/X11/root, source `10.10.0.40`), the deploy sudoers entry
for the root-owned wrappers, `/usr/local/lib/homelab-ops/` helpers,
`/usr/local/sbin/` wrappers, and the `homelab-reconcile`/`homelab-github-sync`
units and timers. `harden_bare_repo.sh` lets `deploy` push to
`/srv/git/homelab.git` (objects/refs only), keeps `config` and `hooks/`
root-owned and non-writable, sets `core.hooksPath=/dev/null`, and refuses
unexpected entries such as `commondir`. Root git commands on the bare repo run
as `deploy`; root fetches use `git-upload-pack-deploy`.

Install as root on `mgmt`:

```fish
incus exec -T atlas:mgmt -- /srv/homelab/mgmt/install.sh
```

Pass `--deploy-pubkey FILE` on a fresh guest if
`/home/deploy/.ssh/authorized_keys` is absent; existing keys are preserved.
Bootstrap passes `--no-start` so timers are enabled but started later by
`bootstrap-finalize.yml`.
