#!/bin/bash
set -euo pipefail

# Install the root-owned management-guest change-loop setup from this repo.
# Run as root on mgmt by hand (or from bootstrap). Never run from reconcile.

BUNDLE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FILES="$BUNDLE/files"
PUBKEY=""
START_TIMERS=1

usage() {
  echo "usage: install.sh [--deploy-pubkey FILE] [--no-start]" >&2
  exit 2
}
while [ "$#" -gt 0 ]; do
  case "$1" in
    --deploy-pubkey)
      [ "$#" -ge 2 ] || usage
      PUBKEY="$2"
      shift 2
      ;;
    --no-start)
      START_TIMERS=0
      shift
      ;;
    -h | --help) usage ;;
    *) usage ;;
  esac
done

[ "$(id -u)" = 0 ] || {
  echo "must run as root" >&2; exit 1
}
for f in lib.py opslib.py homelab_snapshot.py homelab_rollback.py homelab_backup.py \
  restic_target.py github_sync.py git-upload-pack-deploy \
  homelab-status homelab-logs homelab-reconcile homelab-github-sync \
  homelab-snapshot homelab-rollback homelab-backup \
  homelab-reconcile.service homelab-reconcile.timer \
  homelab-github-sync.service homelab-github-sync.timer \
  homelab-backup.service homelab-backup.timer sudoers \
  00-homelab-deploy.conf deploy.gitconfig; do
  [ -f "$FILES/$f" ] || {
    echo "missing bundle file $f" >&2; exit 1
  }
done
[ -x "$BUNDLE/harden_bare_repo.sh" ] || {
  echo "missing harden_bare_repo.sh" >&2; exit 1
}

export DEBIAN_FRONTEND=noninteractive
if ! dpkg -s openssh-server sudo bzip2 >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends openssh-server sudo bzip2
fi

# Install pinned Incus client and restic matching versions.lock.
VERSIONS="$BUNDLE/../versions.lock"
if [ -f "$VERSIONS" ]; then
  INCUS_VERSION="$(sed -n 's/^INCUS_VERSION=//p' "$VERSIONS" | tail -n 1)"
  INCUS_SHA256="$(sed -n 's/^INCUS_CLIENT_SHA256=//p' "$VERSIONS" | tail -n 1)"
  if [ -n "$INCUS_VERSION" ] && [ -n "$INCUS_SHA256" ]; then
    cur="$(/usr/local/bin/incus --version 2>/dev/null || true)"
    if [ "$cur" != "$INCUS_VERSION" ] && [ "$cur" != "${INCUS_VERSION%.0}" ]; then
      tmp="$(mktemp -d)"
      trap 'rm -rf "$tmp"' EXIT
      curl -4 -fsSL --retry 6 --retry-delay 2 --retry-all-errors \
        --connect-timeout 15 --speed-limit 10240 --speed-time 30 \
        "https://github.com/lxc/incus/releases/download/v${INCUS_VERSION}/bin.linux.incus.x86_64" \
        -o "$tmp/incus"
      printf '%s  %s\n' "$INCUS_SHA256" "$tmp/incus" | sha256sum -c - >/dev/null
      install -m 0755 "$tmp/incus" /usr/local/bin/incus
      rm -rf "$tmp"
      trap - EXIT
    fi
    if dpkg -s incus-client >/dev/null 2>&1; then
      apt-get remove -y -qq incus-client >/dev/null
    fi
  fi
  RESTIC_VERSION="$(sed -n 's/^RESTIC_VERSION=//p' "$VERSIONS" | tail -n 1)"
  RESTIC_SHA256="$(sed -n 's/^RESTIC_SHA256=//p' "$VERSIONS" | tail -n 1)"
  if [ -n "$RESTIC_VERSION" ] && [ -n "$RESTIC_SHA256" ]; then
    cur="$(/usr/local/bin/restic version 2>/dev/null | awk '{print $2}' || true)"
    if [ "$cur" != "v$RESTIC_VERSION" ] && [ "$cur" != "$RESTIC_VERSION" ]; then
      tmp="$(mktemp -d)"
      trap 'rm -rf "$tmp"' EXIT
      curl -4 -fsSL --retry 6 --retry-delay 2 --retry-all-errors \
        --connect-timeout 15 --speed-limit 10240 --speed-time 30 \
        "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_amd64.bz2" \
        -o "$tmp/restic.bz2"
      printf '%s  %s\n' "$RESTIC_SHA256" "$tmp/restic.bz2" | sha256sum -c - >/dev/null
      bzip2 -dc "$tmp/restic.bz2" >"$tmp/restic"
      install -m 0755 "$tmp/restic" /usr/local/bin/restic
      rm -rf "$tmp"
      trap - EXIT
    fi
  fi
fi

# Deploy user + its own group
getent group deploy >/dev/null || groupadd deploy
if ! id -u deploy >/dev/null 2>&1; then
  useradd -m -s /bin/bash -g deploy deploy
else
  usermod -g deploy deploy
fi
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
chown deploy:deploy /home/deploy /home/deploy/.ssh
if [ -n "$PUBKEY" ]; then
  key="$(tr -d '\r\n' <"$PUBKEY")"
  case "$key" in
    ssh-* | ecdsa-* | sk-*) ;;
    *)
      echo "invalid SSH public key: $PUBKEY" >&2; exit 1
      ;;
  esac
  printf 'from="10.10.0.40",restrict %s\n' "$key" \
    >/home/deploy/.ssh/authorized_keys
  chown deploy:deploy /home/deploy/.ssh/authorized_keys
  chmod 600 /home/deploy/.ssh/authorized_keys
elif [ ! -s /home/deploy/.ssh/authorized_keys ]; then
  echo "no existing /home/deploy/.ssh/authorized_keys; pass --deploy-pubkey FILE" >&2
  exit 1
fi
install -m 0644 -o deploy -g deploy "$FILES/deploy.gitconfig" /home/deploy/.gitconfig

# Allow deploy to push to mgmt's local bare repo without writing config/hooks
if [ -d /srv/git/homelab.git ]; then
  "$BUNDLE/harden_bare_repo.sh" /srv/git/homelab.git
fi

# SSH server configuration: deploy-only, from Hermes only
install -d -m 755 /etc/ssh/sshd_config.d
install -m 0644 -o root -g root "$FILES/00-homelab-deploy.conf" \
  /etc/ssh/sshd_config.d/00-homelab-deploy.conf
systemctl enable ssh >/dev/null
if systemctl is-active --quiet ssh; then
  systemctl reload ssh
else
  systemctl start ssh
fi

# Firewall: admit only the Hermes VM (10.10.0.40) to sshd
if ! grep -qF '10.10.0.40 tcp dport 22' /etc/nftables.conf; then
  python3 - <<'PY'
from pathlib import Path
p = Path('/etc/nftables.conf')
s = p.read_text()
line = '        ip saddr 10.10.0.40 tcp dport 22 accept comment "hermes deploy ssh"\n'
marker = '    }\n\n    chain output'
if marker not in s:
    raise SystemExit('unexpected /etc/nftables.conf layout; refusing to edit')
p.write_text(s.replace(marker, line + marker, 1))
PY
fi
nft -f /etc/nftables.conf
systemctl enable nftables >/dev/null 2>&1 || true

# Root-owned helpers and wrappers
install -d -m 0755 -o root -g root /usr/local/lib/homelab-ops
install -m 0644 -o root -g root "$FILES/lib.py" /usr/local/lib/homelab-ops/lib.py
install -m 0644 -o root -g root "$FILES/opslib.py" /usr/local/lib/homelab-ops/opslib.py
install -m 0644 -o root -g root "$FILES/restic_target.py" /usr/local/lib/homelab-ops/restic_target.py
install -m 0755 -o root -g root "$FILES/git-upload-pack-deploy" \
  /usr/local/lib/homelab-ops/git-upload-pack-deploy
for py in homelab_snapshot.py homelab_rollback.py homelab_backup.py github_sync.py; do
  install -m 0755 -o root -g root "$FILES/$py" "/usr/local/lib/homelab-ops/$py"
done
for w in homelab-status homelab-logs homelab-reconcile homelab-github-sync homelab-snapshot homelab-rollback homelab-backup; do
  install -m 0755 -o root -g root "$FILES/$w" "/usr/local/sbin/$w"
done
install -m 0440 -o root -g root "$FILES/sudoers" /etc/sudoers.d/homelab-deploy
visudo -cf /etc/sudoers.d/homelab-deploy >/dev/null
for unit in homelab-reconcile.service homelab-reconcile.timer homelab-github-sync.service homelab-github-sync.timer homelab-backup.service homelab-backup.timer; do
  install -m 0644 -o root -g root "$FILES/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable homelab-reconcile.timer homelab-github-sync.timer homelab-backup.timer
if [ "$START_TIMERS" = 1 ]; then
  systemctl start homelab-reconcile.timer homelab-github-sync.timer homelab-backup.timer
fi

echo "mgmt setup installed from $BUNDLE"
