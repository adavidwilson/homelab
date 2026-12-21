SHELL := /bin/bash
include versions.lock
VERSION ?= $(shell date -u +%Y%m%d%H%M)

.PHONY: help validate build build-test site caddy-binary tofu-validate ansible-lint bootstrap clean-caddy

help:
	@echo "Targets:"
	@echo "  validate       Static checks, Go unit tests, seed hygiene"
	@echo "  build          Production Wi-Fi IncusOS image"
	@echo "  build-test     Test IncusOS image (adds QEMU probe + simulated AP)"
	@echo "  caddy-binary   Build the pinned deSEC-enabled Caddy native binary"
	@echo "  site           Build deployment ISO + seed USB image (secret-bearing)"
	@echo "  tofu-validate  Validate OpenTofu configuration (needs tofu on PATH)"
	@echo "  ansible-lint   Syntax-check Ansible playbooks (needs ansible-playbook)"
	@echo "  bootstrap      Operator bootstrap: HOST=<tailnet-ip> make bootstrap"
	@echo "  clean-caddy    Remove the locally built Caddy builder image"

validate:
	bash scripts/validate_project.sh

caddy-binary:
	bash scripts/build_caddy.sh

build:
	bash scripts/build.sh --version $(VERSION)

build-test:
	bash scripts/build.sh --version $(VERSION) --test

site:
	python3 scripts/make_site.py --mode real --base-version $(VERSION) \
	  --out-prefix out/deploy/atlas --separate-seed

tofu-validate:
	cd tofu && tofu fmt -check -recursive && tofu init -backend=false -input=false && tofu validate

ansible-lint:
	cd ansible && ansible-playbook --syntax-check -i ../out/render/inventory/hosts.yml playbooks/site.yml

bootstrap:
	@[ -n "$(HOST)" ] || { echo "usage: make bootstrap HOST=<tailnet-ip-or-hostname>" >&2; exit 2; }
	bash scripts/bootstrap.sh --host "$(HOST)"

clean-caddy:
	-podman rmi -f localhost/homelab-caddy-builder:$(CADDY_VERSION) 2>/dev/null || true
