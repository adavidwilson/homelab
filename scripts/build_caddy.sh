#!/bin/bash
# Build the pinned deSEC-enabled Caddy native binary with rootless Podman.
# Outputs out/artifacts/caddy, caddy.sha256 and caddy.version.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
. "$ROOT/versions.lock"

OUT="$ROOT/out/artifacts"
mkdir -p "$OUT" "$ROOT/out/logs"
IMAGE="localhost/homelab-caddy-builder:${CADDY_VERSION}"
BIN="$OUT/caddy"
TMP_BIN="$OUT/caddy.tmp"

if ! command -v podman >/dev/null 2>&1; then
  echo "ERROR: podman not found in PATH" >&2
  exit 1
fi

echo "== building Caddy ${CADDY_VERSION} + caddy-dns/desec ${CADDY_DNS_DESEC_VERSION} binary"
podman build --format docker \
  --build-arg "CADDY_BUILDER_IMAGE=$CADDY_BUILDER_IMAGE" \
  --build-arg "CADDY_VERSION=$CADDY_VERSION" \
  --build-arg "CADDY_RUNTIME_IMAGE=$CADDY_RUNTIME_IMAGE" \
  --build-arg "CADDY_DNS_DESEC_VERSION=$CADDY_DNS_DESEC_VERSION" \
  -t "$IMAGE" \
  -f "$ROOT/applications/caddy/Containerfile" \
  "$ROOT/applications/caddy" \
  >"$ROOT/out/logs/caddy-build.log" 2>&1 || {
    echo "ERROR: Caddy build failed; last log lines:" >&2
    tail -40 "$ROOT/out/logs/caddy-build.log" >&2
    exit 1
  }

echo "== extracting native Caddy binary"
CID="$(podman create "$IMAGE" /bin/true)"
rm -f "$TMP_BIN"
podman cp "$CID:/usr/bin/caddy" "$TMP_BIN"
podman rm -f "$CID" >/dev/null

chmod 0755 "$TMP_BIN"
caddy_modules="$("$TMP_BIN" list-modules)"
if ! grep -qx 'dns.providers.desec' <<<"$caddy_modules"; then
  echo "ERROR: dns.providers.desec module missing from built Caddy binary" >&2
  rm -f "$TMP_BIN"
  exit 1
fi
"$TMP_BIN" version >"$OUT/caddy.version"
mv -f "$TMP_BIN" "$BIN"
chmod 0755 "$BIN"
(cd "$OUT" && sha256sum caddy >caddy.sha256)
ls -lh "$BIN"
cat "$OUT/caddy.version"
cat "$OUT/caddy.sha256"
