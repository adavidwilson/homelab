# Operator-driven bootstrap

The appliance image is Wi-Fi-ready on first boot: it gets onto Wi-Fi, joins the
tailnet, and installs the signed Incus application baked into the install image
seed-data partition. It creates no management guest and contains no bootstrap
service.

The operator then runs the bootstrap from a trusted machine on the tailnet. The
bootstrap is a thin wrapper around the same OpenTofu root and Ansible playbooks
used for ongoing reconciliation; all provisioning logic remains in `tofu/` and
`ansible/`.

## Operator prerequisites

On the operator machine:

- tailnet membership with access to the host API on port 8443;
- `incus` client, OpenTofu, Ansible, OpenSSH client, OpenSSL, Python 3;
- a repo checkout with the operator client certificate (`keys/admin-client.crt`
  and protected `keys/admin-client.key`);
- protected `secrets/desec-token`;
- `out/artifacts/caddy` (+ `caddy.sha256`) from `./bin/mise run build:caddy`;
- `out/update-mirror/` signed update artifacts;
- `site.env` rendered for the deployment.

The install seed carries only Wi-Fi credentials, the Tailscale auth key,
hostname/timezone, provider URL, and the operator **public** certificate.
The deSEC token, repository, and management credentials are not in the image.

## Cold-start application handling

The custom image uses a personal Secure Boot/update signing chain, so upstream
update artifacts cannot validate. The build therefore bakes the signed
`incus.raw` and `gpu-support.raw` application sysexts into the seed-data partition (behind the seed tar
area). `incus-osd` installs it before the first update check. This avoids any
dependency on a temporary update server during install.

The install seed's provider URL points at the internal update server
(`http://10.10.0.3:8080/os`). Production `update.yaml` sets
`skip_startup_check: true` because the update server is part of the Incus
application, which starts after the blocking startup update check; the
scheduled maintenance-window check (and manual API checks) run once the
update-server guest is reachable.

## What bootstrap does

1. Creates an isolated Incus client configuration from the operator certificate
   and verifies the host API.
2. Generates or reuses the per-install management guest Incus client
   certificate, registers it with the host trust store, and generates the Hermes
   SSH key pair and the deploy SSH key pair (`out/bootstrap/deploy_ed25519`).
3. Packages a clean repository snapshot (no secrets, keys, build outputs, or
   `.git`; includes `mgmt/`) and renders `out/render/`.
4. Runs the shared OpenTofu root with `-target=incus_network.homelab` and
   `-target=incus_instance.guest["mgmt"]` to create `homelab0` and the
   management container at `10.10.0.2`.
5. Runs `ansible/playbooks/bootstrap.yml`, which initializes the management
   guest (packages, pinned OpenTofu, repo snapshot, protected deSEC token,
   Hermes SSH key, per-install Incus client certificate, host remote config),
   then bootstrap installs the management setup by running
   `/srv/homelab/mgmt/install.sh --deploy-pubkey ... --no-start` and verifies
   the management guest can query the host Incus API directly over `homelab0`.
6. Runs the full OpenTofu root to create service guests (update-server, Caddy,
   Hermes, test backend).
7. Runs `ansible/playbooks/site.yml` to configure all service guests, including
   loading the Caddy image and mirroring the signed update artifacts.
8. Runs `ansible/playbooks/bootstrap-finalize.yml`, which copies the OpenTofu
   state into the management guest, validates OpenTofu there, verifies the
   management certificate, configures the host-only monitoring settings
   (`core.metrics_address=10.10.0.1:8444`, trusts the monitoring guest's
   metrics certificate, and points Incus's native `logging.loki01.*` at
   `http://10.10.0.20:3100` with `instance=incus`), starts the reconciliation
   and GitHub-sync timers, and writes the completion marker.

The operator wrapper also removes its temporary Incus configuration on exit.

## Management guest access to the host

The existing Wi-Fi host firewall still drops TCP 8443 on all interfaces except
loopback and `_tailscale0`. One minimal rule allows source `10.10.0.2` on
`homelab0` to TCP 8443, so the management guest talks to the host Incus API
directly without a Tailscale identity. All other guest bridges remain dropped.

## Credential lifecycle

- Wi-Fi and Tailscale install-seed secrets follow the normal seed scrub rules;
  the Tailscale key is removed only after services apply is persisted.
- The operator admin key stays on the operator machine and is not copied into
  the management guest.
- The management guest gets its own per-install client certificate and key.
- The deSEC token is stored mode `0600` on the management guest for Ansible
  reconciliation and mode `0400` for the Caddy user; it is never written to Git,
  build logs, or the image.
- The Hermes SSH private key is generated per install, uploaded to the
  management guest, and its public half is used in cloud-init.
- The deploy SSH key is generated per install (`out/bootstrap/deploy_ed25519`);
  its public half is installed on `mgmt` for `deploy`, and its private half is
  copied to `/home/hermes/.ssh/mgmt_deploy_ed25519` with `incus file push`
  when `ENABLE_HERMES` is not false; with `ENABLE_HERMES=false` that Hermes
  copy is skipped.

## Idempotency and recovery

- OpenTofu resources carry `prevent_destroy` guards; the bootstrap wrapper is
  re-runnable and reuses existing state and per-install credentials.
- Ansible roles are idempotent; the management repository is initialized once
  and a local bare Git remote is created for reconciliation.
- If the management guest is lost, the operator state copy and repository
  snapshot remain available locally. Re-running bootstrap with an explicit
  recreation workflow is required before deleting any guest; the host firewall
  exception is limited to the documented management address.
- The management guest keeps OpenTofu state backups under
  `/var/lib/homelab/state-backups/` before reconciliation applies changes.
