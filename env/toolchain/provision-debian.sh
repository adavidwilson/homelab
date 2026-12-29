#!/usr/bin/env bash
# Provision the pinned homelab toolchain on Debian 13 (trixie) amd64.
#
# Used by env/dev/Containerfile (PROFILE=light, rootless container) and by
# builder:create (PROFILE=builder, root inside the ephemeral builder VM).
# Every upstream download is pinned and checksum-verified in versions.env.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$SCRIPT_DIR/../../versions.lock"
# shellcheck disable=SC1091
. "$SCRIPT_DIR/versions.env"

PROFILE="${1:-builder}"
case "$PROFILE" in
  light | builder) ;;
  *)
    echo "usage: $0 [light|builder]" >&2
    exit 2
    ;;
esac

if [ "$(id -u)" -eq 0 ]; then
  :
else
  echo "ERROR: provision-debian.sh must run as root (inside the dev image build or the ephemeral builder VM)" >&2
  exit 1
fi

if [ "$(dpkg --print-architecture)" != "amd64" ]; then
  echo "ERROR: only Debian 13 amd64 is supported (found $(dpkg --print-architecture))" >&2
  exit 1
fi

TOOLCHAIN_HASH="${HOMELAB_TOOLCHAIN_HASH:-}"
if [ -z "$TOOLCHAIN_HASH" ]; then
  TOOLCHAIN_HASH="$(
    cd "$SCRIPT_DIR"
    find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
  )"
fi

export DEBIAN_FRONTEND=noninteractive
OPT=/opt/homelab
DOWNLOADS="/var/tmp/homelab-downloads"
mkdir -p "$OPT" "$DOWNLOADS" "$OPT/bin" "$OPT/src"

echo "== installing Debian packages (profile: $PROFILE)"
apt-get update -qq
mapfile -t PKGS < <(grep -hvE '^[[:space:]]*(#|$)' \
  "$SCRIPT_DIR/apt-packages.common.txt" "$SCRIPT_DIR/apt-packages.$PROFILE.txt")
apt-get install -y --no-install-recommends "${PKGS[@]}" >/dev/null
rm -rf /var/lib/apt/lists/*

fetch_verified() {
  local url="$1" sum="$2" dest="$3"
  if [ -f "$dest" ] && printf '%s  %s\n' "$sum" "$dest" | sha256sum -c - >/dev/null 2>&1; then
    return 0
  fi
  echo "   downloading $(basename "$dest")"
  rm -f "$dest.part"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "$dest.part" "$url"
  else
    wget -qO "$dest.part" "$url"
  fi
  printf '%s  %s\n' "$sum" "$dest.part" | sha256sum -c - >/dev/null
  mv "$dest.part" "$dest"
}

echo "== installing Go $GO_VERSION"
fetch_verified "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
  "$GO_SHA256" "$DOWNLOADS/go${GO_VERSION}.linux-amd64.tar.gz"
rm -rf /usr/local/go
tar -C /usr/local -xzf "$DOWNLOADS/go${GO_VERSION}.linux-amd64.tar.gz"
ln -sf /usr/local/go/bin/go /usr/local/bin/go
ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt

echo "== installing OpenTofu $TOFU_VERSION"
fetch_verified "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_amd64.zip" \
  "$TOFU_SHA256" "$DOWNLOADS/tofu_${TOFU_VERSION}_linux_amd64.zip"
unzip -o -q "$DOWNLOADS/tofu_${TOFU_VERSION}_linux_amd64.zip" tofu -d /usr/local/bin
chmod 0755 /usr/local/bin/tofu

echo "== installing Incus client $INCUS_VERSION"
fetch_verified "https://github.com/lxc/incus/releases/download/v${INCUS_VERSION}/bin.linux.incus.x86_64" \
  "$INCUS_CLIENT_SHA256" "$DOWNLOADS/bin.linux.incus.${INCUS_VERSION}"
install -m 0755 "$DOWNLOADS/bin.linux.incus.${INCUS_VERSION}" /usr/local/bin/incus

echo "== installing restic $RESTIC_VERSION"
fetch_verified "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_amd64.bz2" \
  "$RESTIC_SHA256" "$DOWNLOADS/restic_${RESTIC_VERSION}_linux_amd64.bz2"
bzip2 -dc "$DOWNLOADS/restic_${RESTIC_VERSION}_linux_amd64.bz2" >/usr/local/bin/restic
chmod 0755 /usr/local/bin/restic

echo "== installing shellcheck $SHELLCHECK_VERSION"
fetch_verified "https://github.com/koalaman/shellcheck/releases/download/v${SHELLCHECK_VERSION}/shellcheck-v${SHELLCHECK_VERSION}.linux.x86_64.tar.xz" \
  "$SHELLCHECK_SHA256" "$DOWNLOADS/shellcheck-v${SHELLCHECK_VERSION}.linux.x86_64.tar.xz"
rm -rf "$OPT/src/shellcheck"
mkdir -p "$OPT/src/shellcheck"
tar -C "$OPT/src/shellcheck" -xJf "$DOWNLOADS/shellcheck-v${SHELLCHECK_VERSION}.linux.x86_64.tar.xz"
install -m 0755 "$OPT/src/shellcheck/shellcheck-v${SHELLCHECK_VERSION}/shellcheck" /usr/local/bin/shellcheck

echo "== installing shfmt $SHFMT_VERSION"
fetch_verified "https://github.com/mvdan/sh/releases/download/v${SHFMT_VERSION}/shfmt_v${SHFMT_VERSION}_linux_amd64" \
  "$SHFMT_SHA256" "$DOWNLOADS/shfmt_v${SHFMT_VERSION}_linux_amd64"
install -m 0755 "$DOWNLOADS/shfmt_v${SHFMT_VERSION}_linux_amd64" /usr/local/bin/shfmt

echo "== installing Node $NODE_VERSION and markdownlint-cli2"
fetch_verified "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
  "$NODE_SHA256" "$DOWNLOADS/node-v${NODE_VERSION}-linux-x64.tar.xz"
rm -rf "$OPT/node"
mkdir -p "$OPT/node"
tar -C "$OPT/node" --strip-components=1 -xJf "$DOWNLOADS/node-v${NODE_VERSION}-linux-x64.tar.xz"
for b in node npm npx; do
  ln -sf "$OPT/node/bin/$b" "/usr/local/bin/$b"
done
rm -rf "$OPT/node-app"
mkdir -p "$OPT/node-app"
install -m 0644 "$SCRIPT_DIR/package.json" "$OPT/node-app/package.json"
install -m 0644 "$SCRIPT_DIR/package-lock.json" "$OPT/node-app/package-lock.json"
(cd "$OPT/node-app" && npm ci --ignore-scripts --no-audit --no-fund --loglevel=error)
ln -sf "$OPT/node-app/node_modules/.bin/markdownlint-cli2" /usr/local/bin/markdownlint-cli2

echo "== installing Python tools (ruff, yamllint, ansible-core, ansible-lint)"
if [ ! -x "$OPT/venv/bin/python" ]; then
  python3 -m venv "$OPT/venv"
fi
"$OPT/venv/bin/pip" install --disable-pip-version-check --no-cache-dir \
  --require-hashes -r "$SCRIPT_DIR/requirements.lock" >/dev/null
for b in ruff yamllint ansible ansible-playbook ansible-galaxy ansible-config ansible-inventory ansible-doc ansible-lint; do
  if [ -x "$OPT/venv/bin/$b" ]; then
    ln -sf "$OPT/venv/bin/$b" "/usr/local/bin/$b"
  fi
done

if [ "$PROFILE" = builder ]; then
  echo "== installing mkosi $MKOSI_VERSION"
  fetch_verified "https://github.com/systemd/mkosi/archive/${MKOSI_COMMIT}.tar.gz" \
    "$MKOSI_SHA256" "$DOWNLOADS/mkosi-${MKOSI_COMMIT}.tar.gz"
  "$OPT/venv/bin/pip" install --disable-pip-version-check --no-cache-dir \
    "$DOWNLOADS/mkosi-${MKOSI_COMMIT}.tar.gz" >/dev/null
  ln -sf "$OPT/venv/bin/mkosi" /usr/local/bin/mkosi
fi

echo "== installing pinned Ansible collections"
mkdir -p "$OPT/ansible/collections"
"$OPT/venv/bin/ansible-galaxy" collection install --no-deps \
  -r "$SCRIPT_DIR/ansible-collections.yml" -p "$OPT/ansible/collections" >/dev/null

cat >/etc/profile.d/homelab-toolchain.sh <<'PROFILE_SH'
export PATH="/usr/local/go/bin:/usr/local/bin:$PATH"
export ANSIBLE_COLLECTIONS_PATH="/opt/homelab/ansible/collections"
export GOPATH="${GOPATH:-$HOME/.local/gopath}"
export GOFLAGS="${GOFLAGS:--mod=mod}"
PROFILE_SH
chmod 0644 /etc/profile.d/homelab-toolchain.sh

if [ "$PROFILE" = builder ]; then
  # Rootless Podman inside the builder runs as the unprivileged builder user.
  if id builder >/dev/null 2>&1; then
    if ! grep -q '^builder:' /etc/subuid 2>/dev/null; then
      usermod --add-subuids 100000-165535 --add-subgids 100000-165535 builder ||
        {
          echo 'builder:100000:65536' >>/etc/subuid
          echo 'builder:100000:65536' >>/etc/subgid
        }
    fi
    if ! getent group kvm >/dev/null 2>&1; then
      groupadd --system kvm
    fi
    usermod -aG kvm builder
    # Rootless Podman/buildah in a non-interactive SSH session must not try to
    # use the systemd user cgroup manager (no session bus -> crun auth failure).
    install -d -m 700 -o builder -g builder /home/builder/.config
    install -d -m 700 -o builder -g builder /home/builder/.config/containers
    cat >/home/builder/.config/containers/containers.conf <<'CONTAINERS_CONF'
[engine]
cgroup_manager = "cgroupfs"
events_logger = "file"
CONTAINERS_CONF
    chown builder:builder /home/builder/.config/containers/containers.conf
    chmod 0644 /home/builder/.config/containers/containers.conf
    if command -v loginctl >/dev/null 2>&1; then
      loginctl enable-linger builder >/dev/null 2>&1 || true
    fi
  fi
fi

{
  echo "profile=$PROFILE"
  echo "hash=$TOOLCHAIN_HASH"
  echo "provisioned_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} >"$OPT/toolchain-profile"

echo "== toolchain ready ($PROFILE)"
go version
tofu version | head -n1
shellcheck --version | awk '/version:/ {print "shellcheck " $2}'
shfmt --version
"$OPT/venv/bin/python" --version
ruff --version
yamllint --version
ansible-lint --version | head -n1
markdownlint-cli2 --version
if [ "$PROFILE" = builder ]; then
  mkosi --version
fi
