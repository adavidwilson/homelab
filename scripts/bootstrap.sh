#!/usr/bin/env bash
# Operator-driven bootstrap for the homelab appliance.
#
# Thin operator wrapper: prepares an isolated Incus client config and a clean
# repo snapshot, then drives the shared OpenTofu root and Ansible playbooks.
# All provisioning logic lives in tofu/ and ansible/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${ATLAS_HOST:-}"
SITE_ENV="${SITE_ENV:-$ROOT/site.env}"
DESEC_TOKEN="${DESEC_TOKEN_FILE:-$ROOT/secrets/desec-token}"
CADDY_BIN="${CADDY_BIN_PATH:-$ROOT/out/artifacts/caddy}"
UPDATE_MIRROR="${UPDATE_MIRROR_DIR:-$ROOT/out/update-mirror}"

usage() {
  cat <<'USAGE'
Usage: scripts/bootstrap.sh --host <tailnet-ip-or-hostname> [options]

Options:
  --host HOST             Reachable host Incus API address on the tailnet (required)
  --site-env FILE         site.env path (default: ./site.env)
  --desec-token FILE      protected deSEC token file (default: secrets/desec-token)
  --caddy-bin FILE        built Caddy native binary (default: out/artifacts/caddy)
  --update-mirror DIR     signed update mirror directory (default: out/update-mirror)
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --host)
      HOST="$2"
      shift 2
      ;;
    --site-env)
      SITE_ENV="$2"
      shift 2
      ;;
    --desec-token)
      DESEC_TOKEN="$2"
      shift 2
      ;;
    --caddy-bin)
      CADDY_BIN="$2"
      shift 2
      ;;
    --update-mirror)
      UPDATE_MIRROR="$2"
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

[ -n "$HOST" ] || {
  echo "ERROR: --host is required" >&2
  usage >&2
  exit 2
}

for bin in tofu ansible-playbook ansible-galaxy incus openssl ssh-keygen python3 tar; do
  command -v "$bin" >/dev/null 2>&1 || {
    echo "ERROR: required operator tool missing: $bin" >&2
    exit 1
  }
done
ansible-galaxy collection list community.general >/dev/null 2>&1 || {
  echo "ERROR: Ansible collection community.general missing; run: ansible-galaxy collection install --no-deps -r ansible/requirements.yml" >&2
  exit 1
}

if [ ! -f "$SITE_ENV" ]; then
  echo "ERROR: missing site env: $SITE_ENV" >&2
  exit 1
fi
if [ ! -s "$DESEC_TOKEN" ]; then
  echo "ERROR: missing deSEC token file: $DESEC_TOKEN" >&2
  exit 1
fi
if [ ! -f "$ROOT/keys/admin-client.crt" ] || [ ! -f "$ROOT/keys/admin-client.key" ]; then
  echo "ERROR: missing operator client certificate in keys/ (run scripts/gen_admin_cert.sh)" >&2
  exit 1
fi
if [ ! -x "$CADDY_BIN" ]; then
  echo "ERROR: missing Caddy binary: $CADDY_BIN (run ./bin/mise run build:caddy)" >&2
  exit 1
fi
if [ ! -s "$CADDY_BIN.sha256" ]; then
  echo "ERROR: missing Caddy binary checksum: $CADDY_BIN.sha256" >&2
  exit 1
fi
if [ ! -f "$UPDATE_MIRROR/index.json" ]; then
  echo "ERROR: missing signed update mirror: $UPDATE_MIRROR" >&2
  exit 1
fi

SITE_ENV="$(realpath "$SITE_ENV")"
DESEC_TOKEN="$(realpath "$DESEC_TOKEN")"
CADDY_BIN="$(realpath "$CADDY_BIN")"
CADDY_BIN_SHA256="$(awk '{print $1}' "$CADDY_BIN.sha256")"
UPDATE_MIRROR="$(realpath "$UPDATE_MIRROR")"

umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
CONF="$TMP/incus"
mkdir -p "$CONF/servercerts" "$ROOT/out/bootstrap"
BOOT="$ROOT/out/bootstrap"

install -m 0600 "$ROOT/keys/admin-client.key" "$CONF/client.key"
install -m 0644 "$ROOT/keys/admin-client.crt" "$CONF/client.crt"
openssl s_client -connect "$HOST:8443" -servername "$HOST" </dev/null 2>/dev/null |
  openssl x509 -outform PEM >"$CONF/servercerts/atlas.crt"
[ -s "$CONF/servercerts/atlas.crt" ] || {
  echo "ERROR: could not retrieve host TLS certificate from $HOST:8443" >&2
  exit 1
}
cat >"$CONF/config.yml" <<YAML
default-remote: atlas
remotes:
  atlas:
    addr: https://$HOST:8443
    auth_type: tls
    protocol: incus
    public: false
  images:
    addr: https://images.linuxcontainers.org
    protocol: simplestreams
    public: true
YAML

echo "== checking host Incus API at $HOST:8443"
INCUS_CONF="$CONF" incus list --format csv >/dev/null

# Per-install management guest client certificate (kept protected for reruns).
if [ ! -s "$BOOT/mgmt-client.key" ] || [ ! -s "$BOOT/mgmt-client.crt" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -keyout "$BOOT/mgmt-client.key" -out "$BOOT/mgmt-client.crt" \
    -days 3650 -subj "/CN=homelab-management" >/dev/null 2>&1
  chmod 0600 "$BOOT/mgmt-client.key"
  chmod 0644 "$BOOT/mgmt-client.crt"
fi
trust_csv="$(INCUS_CONF="$CONF" incus config trust list --format csv 2>/dev/null || true)"
if ! grep -q 'homelab-management' <<<"$trust_csv"; then
  INCUS_CONF="$CONF" incus config trust add-certificate "$BOOT/mgmt-client.crt" --name homelab-management >/dev/null
fi

if [ ! -s "$BOOT/hermes_ed25519" ]; then
  ssh-keygen -q -t ed25519 -N '' -C homelab-management -f "$BOOT/hermes_ed25519"
  chmod 0600 "$BOOT/hermes_ed25519"
fi
if [ ! -s "$BOOT/deploy_ed25519" ]; then
  ssh-keygen -q -t ed25519 -N '' -C hermes-homelab-deploy -f "$BOOT/deploy_ed25519"
  chmod 0600 "$BOOT/deploy_ed25519"
fi

echo "== packaging repository snapshot and rendering configuration"
python3 "$ROOT/scripts/make_repo_bundle.py" --root "$ROOT" --out "$BOOT/repo.tar.gz" >/dev/null
python3 "$ROOT/scripts/render_config.py" \
  --homelab "$ROOT/config/homelab.yaml" \
  --site-env "$SITE_ENV" \
  --hermes-pubkey "$BOOT/hermes_ed25519.pub" \
  --out "$ROOT/out/render" >/dev/null

export INCUS_CONF="$CONF"
export ANSIBLE_CONFIG="$ROOT/ansible/ansible.cfg"
TFVARS="$ROOT/out/render/tofu.tfvars.json"
INVENTORY="$ROOT/out/render/inventory/hosts.yml"

echo "== initial OpenTofu apply: homelab0 network and management guest"
tofu -chdir="$ROOT/tofu" init -input=false -no-color >/dev/null
tofu -chdir="$ROOT/tofu" apply -input=false -auto-approve -no-color \
  -var-file="$TFVARS" -var "incus_config_dir=$CONF" \
  -target=incus_network.homelab -target='incus_instance.guest["mgmt"]'

echo "== initializing management guest via Ansible"
(
  cd "$ROOT/ansible"
  ansible-playbook -i "$INVENTORY" playbooks/bootstrap.yml \
    -e "repo_bundle_path=$BOOT/repo.tar.gz" \
    -e "site_env_path=$SITE_ENV" \
    -e "desec_token_path=$DESEC_TOKEN" \
    -e "hermes_key_path=$BOOT/hermes_ed25519" \
    -e "hermes_pub_path=$BOOT/hermes_ed25519.pub" \
    -e "mgmt_client_cert_path=$BOOT/mgmt-client.crt" \
    -e "mgmt_client_key_path=$BOOT/mgmt-client.key" \
    -e "incus_server_cert_path=$CONF/servercerts/atlas.crt"
)

echo "== installing management loop setup and deploy key"
INCUS_CONF="$CONF" incus file push "$BOOT/deploy_ed25519.pub" mgmt/root/deploy_ed25519.pub
INCUS_CONF="$CONF" incus exec -T mgmt -- \
  /srv/homelab/mgmt/install.sh --deploy-pubkey /root/deploy_ed25519.pub --no-start
INCUS_CONF="$CONF" incus exec -T mgmt -- rm -f /root/deploy_ed25519.pub

echo "== deploying service guests with OpenTofu"
tofu -chdir="$ROOT/tofu" apply -input=false -auto-approve -no-color \
  -var-file="$TFVARS" -var "incus_config_dir=$CONF"

echo "== waiting for guest agents"
for name in $(INCUS_CONF="$CONF" incus list --format csv -c n); do
  for i in $(seq 1 90); do
    if INCUS_CONF="$CONF" incus exec -T "$name" -- true >/dev/null 2>&1; then
      break
    fi
    if [ "$i" = 90 ]; then
      echo "ERROR: guest $name did not become reachable via Incus agent" >&2
      exit 1
    fi
    sleep 2
  done
done

echo "== configuring service guests via Ansible"
(
  cd "$ROOT/ansible"
  ansible-playbook -i "$INVENTORY" playbooks/site.yml \
    -e "desec_token_file=$DESEC_TOKEN" \
    -e "caddy_bin_path=$CADDY_BIN" \
    -e "caddy_bin_sha256=$CADDY_BIN_SHA256" \
    -e "update_mirror_dir=$UPDATE_MIRROR" \
    -e "incus_server_cert_path=$CONF/servercerts/atlas.crt" \
    -e "ansible_ssh_private_key_file=$BOOT/hermes_ed25519"
)

hermes_enabled=1
if grep -q '^ENABLE_HERMES=' "$SITE_ENV"; then
  hermes_enabled="$(sed -n 's/^ENABLE_HERMES=//p' "$SITE_ENV" | tail -n 1 | tr -d '"\r' | tr '[:upper:]' '[:lower:]')"
fi
case "$hermes_enabled" in
  false | 0 | no | off) hermes_enabled=0 ;;
esac
echo "== installing deploy SSH key on Hermes VM"
if [ "$hermes_enabled" = 1 ]; then
  INCUS_CONF="$CONF" incus file push "$BOOT/deploy_ed25519" \
    hermes/tmp/mgmt-deploy-ed25519
  INCUS_CONF="$CONF" incus exec -T hermes -- \
    sh -c 'install -d -m 700 -o hermes -g hermes /home/hermes/.ssh && install -m 600 -o hermes -g hermes /tmp/mgmt-deploy-ed25519 /home/hermes/.ssh/mgmt_deploy_ed25519 && rm -f /tmp/mgmt-deploy-ed25519'
else
  echo "ENABLE_HERMES=false; skipping Hermes deploy key copy"
fi

echo "== handing OpenTofu state to management guest"
(
  cd "$ROOT/ansible"
  ansible-playbook -i "$INVENTORY" playbooks/bootstrap-finalize.yml \
    -e "tofu_state_path=$ROOT/tofu/terraform.tfstate" \
    -e "tofu_lock_path=$ROOT/tofu/.terraform.lock.hcl"
)

echo "bootstrap complete: management guest is ready at 10.10.0.2"
