#!/bin/bash
# Generate the admin client certificate used to talk to the Incus/IncusOS API.
# The private key stays in keys/ (mode 0600) and is never embedded in images;
# only keys/admin-client.crt goes into the install seed.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEYS="$ROOT/keys"
mkdir -p "$KEYS"
chmod 700 "$KEYS"
if [ -f "$KEYS/admin-client.key" ] && [ -f "$KEYS/admin-client.crt" ]; then
  echo "admin client certificate already exists: $KEYS/admin-client.crt"
  exit 0
fi
openssl ecparam -genkey -name prime256v1 -out "$KEYS/admin-client.key" 2>/dev/null
chmod 600 "$KEYS/admin-client.key"
openssl req -new -x509 -key "$KEYS/admin-client.key" -out "$KEYS/admin-client.crt" \
  -days 3650 -subj "/CN=incusos-wifi-admin" -sha256
chmod 644 "$KEYS/admin-client.crt"
echo "generated $KEYS/admin-client.crt"
