# Agent instructions

Atlas is a Wi-Fi-enabled IncusOS appliance image plus its OpenTofu/Ansible
service stack (defined in `config/homelab.yaml`).

## Commands

```bash
./bin/mise run doctor
./bin/mise run env:build
./bin/mise run secrets:check
./bin/mise run lint
./bin/mise run format
./bin/mise run test
```

Task options: `./bin/mise run <task> --help`. Builder tasks: `builder:create`,
`build:test-image`, `test:e2e`, `build:image`, `dist:site`, `builder:sync`,
`builder:destroy`.

## Hard rules

- Never run repo toolchains (linters, Go, OpenTofu, Ansible, mkosi, QEMU,
  scripts) directly on the host OS; tasks dispatch into the light container or
  ephemeral builder VM. Root is allowed only inside the builder VM; never ask
  for or use sudo on the client or builder host.
- Live Atlas deployment surface is read-only unless the task explicitly targets
  it: `mgmt/`, `scripts/reconcile.py`, `scripts/render_config.py`,
  `scripts/health_checks.py`, `config/homelab.yaml`, `tofu/`, `ansible/`.
  Never run `mgmt/install.sh`, approvals, reconcile or bootstrap against live
  Atlas.
- Never print, echo, commit or bake secret values; `secrets/`, `keys/`,
  `out/`, `site.env`, `.mise/` are gitignored. Do not add large binaries,
  images, caches or artifacts to git.
- Work on short-lived local topic branches; GitHub carries only `main`. Never
  push `main` without David's approval, and keep `main` linear and intact.
- Commit metadata: Author `David Wilson
  <66395161+adavidwilson@users.noreply.github.com>`, Committer `Hermes Agent
  <hermes@adavidwilson.com>`, trailers `Co-authored-by: Hermes Agent
  <hermes@adavidwilson.com>` and `Assisted-by: Hermes Agent`. Keep trailers in
  one contiguous block with no blank lines and verify with
  `git interpret-trailers --parse`. Messages are plain imperative sentences.

## When changing

- Deployment or operational behaviour: read `docs/architecture.md`,
  `docs/operations.md`.
- Build, tooling or provisioning: read `docs/development.md`,
  `docs/provisioning.md`.
- Tests or verification: read `docs/testing.md`.
