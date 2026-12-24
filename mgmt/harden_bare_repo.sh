#!/bin/bash
set -euo pipefail

# Harden a bare repo so group deploy can push but cannot modify config/hooks.
# Root git commands on the repo ignore hooks via core.hooksPath=/dev/null.

BARE="${1:?usage: harden_bare_repo.sh BARE_REPO}"
OWNER="${HOMELAB_REPO_OWNER:-root}"
ROOT_GROUP="${HOMELAB_REPO_ROOT_GROUP:-root}"
DEPLOY_USER="${HOMELAB_REPO_DEPLOY_USER:-deploy}"
DEPLOY_GROUP="${HOMELAB_REPO_DEPLOY_GROUP:-deploy}"

[ -d "$BARE" ] || {
  echo "not a bare repo: $BARE" >&2; exit 1
}
[ -d "$BARE/objects" ] && [ -d "$BARE/refs/heads" ] || {
  echo "unexpected bare repo layout: $BARE" >&2
  exit 1
}

# Refuse a commondir (it would redirect config/hooks outside our protected
# files) or any other unexpected top-level entry before running anything.
if [ -e "$BARE/commondir" ] || [ -L "$BARE/commondir" ]; then
  echo "refusing: unexpected commondir in $BARE" >&2
  exit 1
fi
allowed=" HEAD config description hooks info objects refs packed-refs branches FETCH_HEAD "
for entry in "$BARE"/* "$BARE"/.[!.]* "$BARE"/..?*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  name="${entry##*/}"
  if [ -L "$entry" ]; then
    echo "refusing: unexpected symlink $entry" >&2
    exit 1
  fi
  case "$allowed" in
    *" $name "*) ;;
    *)
      echo "refusing: unexpected entry in bare repo: $name" >&2; exit 1
      ;;
  esac
done
for required in HEAD config hooks; do
  [ -e "$BARE/$required" ] || {
    echo "refusing: missing $BARE/$required" >&2; exit 1
  }
done

if [ -d "$BARE/hooks" ]; then
  active="$(find "$BARE/hooks" -maxdepth 1 -type f ! -name '*.sample' -print 2>/dev/null || true)"
  if [ -n "$active" ]; then
    echo "WARNING: active hook files present (disabled via core.hooksPath=/dev/null):" >&2
    printf '%s\n' "$active" >&2
  fi
fi

# Edit only the config file directly; never run git against the repo while it
# may still be deploy-writable (this also bypasses any commondir tricks).
git config --file "$BARE/config" core.sharedRepository group
git config --file "$BARE/config" core.hooksPath /dev/null
# Git 2.47 receive-pack runs auto-maintenance after push; as deploy that
# would try to lock packed-refs in the repo root. Keep pushes loose-ref only.
git config --file "$BARE/config" receive.autogc false
git config --file "$BARE/config" maintenance.auto false
git config --file "$BARE/config" gc.auto 0
# The loop uses main; avoid a stale default-branch HEAD (e.g. master).
# HEAD may be owned by deploy in a sticky group-writable repo root, where
# fs.protected_regular can block root opening it directly; replace via a
# root-owned temporary file and rename instead.
head_tmp="$(mktemp "$BARE/.HEAD.harden.XXXXXX")"
trap 'rm -f "$head_tmp"' EXIT
printf 'ref: refs/heads/main\n' >"$head_tmp"
chmod 0644 "$head_tmp"
mv -f "$head_tmp" "$BARE/HEAD"
trap - EXIT

mkdir -p "$BARE/refs/remotes"

# Start from root-owned read-only everywhere...
chown -R "$OWNER:$ROOT_GROUP" "$BARE"
find "$BARE" -type d -exec chmod 0755 {} +
find "$BARE" -type f -exec chmod 0644 {} +

# Repo root must be group-writable (push locks HEAD.lock/packed-refs.lock
# there), but sticky so deploy cannot remove/rename root-owned config/hooks.
chown "$OWNER:$DEPLOY_GROUP" "$BARE"
chmod 1775 "$BARE"

# ...then grant deploy group write only where push/fetch need it.
for path in "$BARE/objects" "$BARE/refs/heads" "$BARE/refs/remotes"; do
  [ -d "$path" ] || continue
  chgrp -R "$DEPLOY_GROUP" "$path"
  chmod -R g+rwX "$path"
  find "$path" -type d -exec chmod g+s {} +
done

# Push updates HEAD.lock/packed-refs.lock (and may replace HEAD/packed-refs).
for f in HEAD packed-refs; do
  [ -f "$BARE/$f" ] || continue
  chown "$DEPLOY_USER:$DEPLOY_GROUP" "$BARE/$f"
  chmod 0664 "$BARE/$f"
done

# Explicitly keep config and hooks root-owned and read-only to deploy.
chown -R "$OWNER:$ROOT_GROUP" "$BARE/hooks" "$BARE/config" 2>/dev/null || true
chmod 0755 "$BARE/hooks" 2>/dev/null || true
find "$BARE/hooks" -type f -exec chmod 0644 {} + 2>/dev/null || true
chmod 0644 "$BARE/config"

echo "hardened bare repo $BARE (owner=$OWNER root_group=$ROOT_GROUP deploy=$DEPLOY_USER:$DEPLOY_GROUP)"
