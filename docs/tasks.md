# Generated task index

This file is generated from `mise.toml` by `./bin/mise run docs:tasks`
(`mise generate task-docs`). Do not edit it by hand; edit task descriptions in
`mise.toml` and regenerate. See [development.md](development.md) for detailed
arguments, tiers and examples.

<!-- mise-tasks -->
## `bootstrap`

- **Usage:** `bootstrap`

Operator bootstrap against atlas (pass --host &lt;tailnet-ip>)

## `build:caddy`

- **Usage:** `build:caddy`

Build the pinned deSEC-enabled Caddy native binary

## `build:caddy:clean`

- **Usage:** `build:caddy:clean`

Remove the local Caddy builder image inside the environment

## `build:image`

- **Usage:** `build:image`

Build the production Wi-Fi IncusOS image (version optional: [--] YYYYMMDDHHMM)

## `build:test-image`

- **Usage:** `build:test-image`

Build the test IncusOS image (probe + simulated AP; version optional)

## `builder:create`

- **Usage:** `builder:create`

Preflight host, boot and provision ephemeral Debian 13 builder VM

## `builder:destroy`

- **Usage:** `builder:destroy`

Destroy the builder VM (refuses unsynced durable state; --force overrides)

## `builder:host:setup`

- **Usage:** `builder:host:setup`

Generate/verify a dedicated least-privilege builder-host SSH user (prints root setup steps)

## `builder:ssh`

- **Usage:** `builder:ssh`

Open a shell in the builder VM or run a command (pass command after --)

## `builder:status`

- **Usage:** `builder:status`

Show builder VM state, reachability, toolchain and durable sync status

## `builder:sync`

- **Usage:** `builder:sync`

Pull durable outputs (out/, keys/) back from the builder

## `dist:site`

- **Usage:** `dist:site`

Build deployment ISO/IMG + SEED_DATA USB image (version optional)

## `docs:tasks`

- **Usage:** `docs:tasks`

Regenerate docs/tasks.md from the mise task definitions

## `doctor`

- **Usage:** `doctor`

Report local/remote capabilities and exact prerequisite fixes

## `env:build`

- **Usage:** `env:build`

Build the pinned rootless Debian 13 dev container image

## `env:shell`

- **Usage:** `env:shell`

Open a shell in the light dev environment (builder-first, or container)

## `format`

- **Usage:** `format`

Format shell + Python sources (frozen paths excluded)

## `lint`

- **Usage:** `lint`

Run all linters (shell, Python, YAML, Ansible, OpenTofu, Markdown)

## `lint:ansible`

- **Usage:** `lint:ansible`

ansible-lint

## `lint:markdown`

- **Usage:** `lint:markdown`

markdownlint-cli2

## `lint:python`

- **Usage:** `lint:python`

ruff check + format check

## `lint:shell`

- **Usage:** `lint:shell`

shellcheck + shfmt check

## `lint:tofu`

- **Usage:** `lint:tofu`

OpenTofu fmt check + validate

## `lint:yaml`

- **Usage:** `lint:yaml`

yamllint with the repository configuration

## `logs`

- **Usage:** `logs`

Show management logs (optional line count)

## `publish:update`

- **Usage:** `publish:update`

Publish a signed OS/app update into out/update-mirror/

## `rollback`

- **Usage:** `rollback`

Roll back a recorded change (pass change-id)

## `secrets:admin-cert`

- **Usage:** `secrets:admin-cert`

Generate the operator admin client certificate pair in keys/

## `secrets:check`

- **Usage:** `secrets:check`

Validate secrets/keys/site.env presence, format and permissions

## `setup`

- **Usage:** `setup`

Install Ansible collections inside the execution environment

## `snapshot`

- **Usage:** `snapshot`

Snapshot a candidate commit before applying (pass commit)

## `status`

- **Usage:** `status`

Show management guest status via deploy SSH

## `test`

- **Usage:** `test`

Host-side validation (syntax, unit tests, patches, Go tests, seeds)

## `test:e2e`

- **Usage:** `test:e2e`

QEMU install/Wi-Fi E2E (requires a built test image)

## `test:e2e:bootstrap`

- **Usage:** `test:e2e:bootstrap`

QEMU operator-bootstrap + A/B update/rollback E2E (pass script args)

## `test:e2e:tailnet`

- **Usage:** `test:e2e:tailnet`

QEMU real-tailnet join E2E (pass script args)
<!-- /mise-tasks -->
