#!/usr/bin/env python3
"""Real tailnet client test: split-DNS resolution + HTTPS through Caddy.

Runs a disposable Tailscale client inside an unprivileged user/network/mount
namespace (real TUN interface, no host root needed), joins the tailnet with the
reusable operator auth key, resolves the private `*.lab.<domain>` names through Tailscale
split DNS, and verifies Caddy's Let's Encrypt staging certificate chain for each
name (no `-k`).  The auth key is passed to `tailscale up` as a file: reference.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TS_DIR = Path.home() / ".hermes/cache/scratch/tailscale"

INNER_SCRIPT = r"""
set -uo pipefail
res() { echo "RESULT $1 $2 ${3:-}"; }

RESOLV="$WORKDIR/resolv.conf"
printf 'nameserver 10.0.2.3\noptions ndots:5\n' > "$RESOLV"
if ! mount --bind "$RESOLV" /etc/resolv.conf; then
  res resolv_mount FAIL "could not bind-mount resolv.conf"
  exit 1
fi
if ! mount -t sysfs sysfs /sys; then
  res sysfs_mount FAIL "could not mount fresh sysfs"
  exit 1
fi
ip link set lo up
echo $$ > "$WORKDIR/ns.pid"

for _ in $(seq 1 120); do
  if ip -4 addr show tap0 2>/dev/null | grep -q 'inet 10\.0\.2\.100/'; then
    break
  fi
  sleep 0.5
done
if ip -4 addr show tap0 2>/dev/null | grep -q 'inet 10\.0\.2\.100/'; then
  res network_tap PASS "addr=10.0.2.100"
else
  res network_tap FAIL "tap0 not configured by slirp4netns"
  exit 1
fi
if timeout 15 curl -fsS -o /dev/null http://deb.debian.org/debian/dists/trixie/Release; then
  res network_http PASS
else
  res network_http FAIL "no outbound HTTP through slirp4netns"
fi

"$TS_DIR/tailscaled" --tun=tailscale0 --state="$WORKDIR/tailscaled.state" \
  --socket="$WORKDIR/tailscaled.sock" --port=41641 --no-logs-no-support \
  > "$WORKDIR/tailscaled.log" 2>&1 &
TSPID=$!
cleanup() {
  timeout 20 "$TS_DIR/tailscale" --socket="$WORKDIR/tailscaled.sock" logout >/dev/null 2>&1 || true
  kill "$TSPID" 2>/dev/null || true
  wait "$TSPID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 60); do
  [ -S "$WORKDIR/tailscaled.sock" ] && break
  sleep 1
done
if [ ! -S "$WORKDIR/tailscaled.sock" ]; then
  res tailscaled_socket FAIL "socket not created"
  tail -20 "$WORKDIR/tailscaled.log" 2>/dev/null || true
  exit 1
fi
res tailscaled_socket PASS
TS="$TS_DIR/tailscale --socket=$WORKDIR/tailscaled.sock"

if timeout 240 $TS up --auth-key="file:$AUTH_KEY_FILE" --hostname="$CLIENT_HOSTNAME" \
    --accept-routes=true --accept-dns=true --reset > "$WORKDIR/tailscale-up.log" 2>&1; then
  res tailscale_up PASS
else
  res tailscale_up FAIL "see tailscale-up.log"
  tail -20 "$WORKDIR/tailscale-up.log" 2>/dev/null || true
fi

state=""
for _ in $(seq 1 90); do
  state=$($TS status --json 2>/dev/null | jq -r '.BackendState // empty' 2>/dev/null)
  [ "$state" = "Running" ] && break
  sleep 2
done
if [ "$state" = "Running" ]; then
  res tailscale_backend PASS "state=$state"
else
  res tailscale_backend FAIL "state=${state:-none}"
  tail -20 "$WORKDIR/tailscaled.log" 2>/dev/null || true
fi
self_ips=$($TS status --json 2>/dev/null | jq -r '.Self.TailscaleIPs[]? // empty' 2>/dev/null | paste -sd, -)
res tailscale_self_ip "$([ -n "$self_ips" ] && echo PASS || echo FAIL)" "ips=${self_ips:-none}"

peer=""
for _ in $(seq 1 90); do
  peer=$($TS status --json 2>/dev/null | jq -r '.Peer // {} | to_entries[] | select(.value.Online == true) | select((.value.HostName // "") == "atlas") | .value.DNSName // empty' | head -n1)
  [ -n "$peer" ] && break
  sleep 2
done
res tailnet_peer_atlas "$([ -n "$peer" ] && echo PASS || echo FAIL)" "peer=${peer:-none}"

$TS dns status --json > "$WORKDIR/dns-status.json" 2>&1 || true
if grep -Fq "$LAB_DOMAIN" "$WORKDIR/dns-status.json"; then
  res dns_split_config PASS "domain=$LAB_DOMAIN"
else
  res dns_split_config FAIL "domain $LAB_DOMAIN missing from dns status"
fi

# Ensure the netns resolver points at Tailscale's local DNS forwarder (tailscaled
# may decline to edit resolv.conf inside a network namespace).
if ! grep -q '100.100.100.100' /etc/resolv.conf 2>/dev/null; then
  printf 'nameserver 100.100.100.100\noptions ndots:5\n' > /etc/resolv.conf
fi

for label in caddy test wildcard-probe hermes; do
  fqdn="$label.$LAB_DOMAIN"
  ip=""
  for _ in $(seq 1 60); do
    ip=$(getent ahostsv4 "$fqdn" 2>/dev/null | awk 'NR==1{print $1}')
    [ "$ip" = "$CADDY_IP" ] && break
    sleep 2
  done
  if [ "$ip" = "$CADDY_IP" ]; then
    res "dns_${label}" PASS "fqdn=$fqdn ip=$ip"
  else
    res "dns_${label}" FAIL "fqdn=$fqdn ip=${ip:-none}"
  fi
done

if [ "${MODALITIES:-0}" = "1" ]; then
  for label in hermes-ssh hermes-vnc; do
    fqdn="$label.$LAB_DOMAIN"
    ip=""
    for _ in $(seq 1 60); do
      ip=$(getent ahostsv4 "$fqdn" 2>/dev/null | awk 'NR==1{print $1}')
      [ "$ip" = "$HERMES_IP" ] && break
      sleep 2
    done
    if [ "$ip" = "$HERMES_IP" ]; then
      res "dns_${label}" PASS "fqdn=$fqdn ip=$ip"
    else
      res "dns_${label}" FAIL "fqdn=$fqdn ip=${ip:-none}"
    fi
  done
fi

$TS dns query "caddy.$LAB_DOMAIN" A > "$WORKDIR/dns-query.txt" 2>&1 || true

# Wait for Caddy HTTPS to answer (guest containers may still be starting after boot).
for _ in $(seq 1 36); do
  code=$(curl -sS --max-time 10 --cacert "$CA_FILE" -o /dev/null -w '%{http_code}' \
    "https://caddy.$LAB_DOMAIN/" 2>/dev/null || true)
  [ "$code" = "200" ] && break
  sleep 5
done

certinfo=$(printf '' | timeout 20 openssl s_client -connect "caddy.$LAB_DOMAIN:443" \
  -servername "caddy.$LAB_DOMAIN" -CAfile "$CA_FILE" -verify_return_error \
  -verify_hostname "caddy.$LAB_DOMAIN" 2>"$WORKDIR/openssl.err" \
  | openssl x509 -noout -subject -issuer 2>/dev/null | tr '\n' ' ')
if printf '%s' "$certinfo" | grep -q 'STAGING'; then
  res tls_cert_staging PASS "$certinfo"
else
  res tls_cert_staging FAIL "${certinfo:-no certificate}"
fi

http_check() {
  local label="$1" code_expect="$2" body_expect="$3"
  local fqdn="$label.$LAB_DOMAIN"
  local bodyfile="$WORKDIR/http-${label}.body"
  local errfile="$WORKDIR/http-${label}.err"
  local code
  code=$(curl -sS --max-time 25 --cacert "$CA_FILE" \
    --write-out '%{http_code}' --output "$bodyfile" "https://$fqdn/" 2>"$errfile" || true)
  local body
  body=$(cat "$bodyfile" 2>/dev/null || true)
  if [ "$code" = "$code_expect" ] && printf '%s' "$body" | grep -Fq "$body_expect"; then
    res "http_${label}" PASS "fqdn=$fqdn code=$code"
  else
    res "http_${label}" FAIL "fqdn=$fqdn code=${code:-none} body=$(printf '%s' "$body" | head -c 120 | tr '\n' ' ')"
  fi
}

http_check caddy 200 "Homelab Caddy HTTPS ingress: OK"
http_check test 200 "Homelab HTTPS ingress test: OK"
http_check wildcard-probe 404 "Not found"

hermes_code=$(curl -sS --max-time 25 --cacert "$CA_FILE" -o /dev/null \
  --write-out '%{http_code}' "https://hermes.$LAB_DOMAIN/" 2>"$WORKDIR/http-hermes.err" || true)
if [ -n "$hermes_code" ]; then
  res tls_hermes PASS "code=$hermes_code"
else
  res tls_hermes FAIL "no verified HTTPS response"
fi
res http_hermes_status INFO "code=${hermes_code:-none}"

if [ "${MODALITIES:-0}" = "1" ]; then
  # --- Webapp: HTTPS + sign-in through Caddy with the private DNS name ---
  # The Hermes VM boots inside the host after incus starts, so wait for its
  # webapp to come up (up to ~6 min).
  login_code=""
  for _ in $(seq 1 36); do
    login_code=$(curl -sS -L --max-time 20 --cacert "$CA_FILE" \
      -o "$WORKDIR/webapp-login-page.html" -w '%{http_code}' \
      "https://hermes.$LAB_DOMAIN/" 2>"$WORKDIR/webapp-login.err" || true)
    if [ "$login_code" = "200" ] && grep -Fq "Sign in" "$WORKDIR/webapp-login-page.html" \
        && grep -Fq "Hermes" "$WORKDIR/webapp-login-page.html"; then
      break
    fi
    sleep 10
  done
  if [ "$login_code" = "200" ] && grep -Fq "Sign in" "$WORKDIR/webapp-login-page.html" \
      && grep -Fq "Hermes" "$WORKDIR/webapp-login-page.html"; then
    res webapp_https_login PASS "fqdn=hermes.$LAB_DOMAIN code=$login_code"
  else
    res webapp_https_login FAIL "code=${login_code:-none}"
  fi
  prov_code=$(curl -sS --max-time 25 --cacert "$CA_FILE" \
    -o "$WORKDIR/auth-providers.json" -w '%{http_code}' \
    "https://hermes.$LAB_DOMAIN/api/auth/providers" || true)
  if [ "$prov_code" = "200" ] && python3 - "$WORKDIR/auth-providers.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
providers = data.get("providers") or []
sys.exit(0 if any(p.get("name") == "basic" and p.get("supports_password") for p in providers) else 1)
PY
  then
    res webapp_auth_providers PASS "basic provider offered"
  else
    res webapp_auth_providers FAIL "code=${prov_code:-none}"
  fi

  # --- SSH as root and as hermes (operator key) + fetch the webapp password ---
  : > "$WORKDIR/ssh_config"
  SSH_OPTS="-F $WORKDIR/ssh_config -i $SSH_KEY -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=15"
  for _ in $(seq 1 30); do
    if timeout 5 bash -c "exec 3<>/dev/tcp/hermes-ssh.$LAB_DOMAIN/22" 2>/dev/null; then
      break
    fi
    sleep 5
  done
  hn=$(timeout 30 ssh $SSH_OPTS "root@hermes-ssh.$LAB_DOMAIN" hostname 2>"$WORKDIR/ssh-root.err" || true)
  if [ "$hn" = "hermes" ]; then
    res ssh_root_hostname PASS "fqdn=hermes-ssh.$LAB_DOMAIN host=$hn"
  else
    res ssh_root_hostname FAIL "host=${hn:-none} $(tail -1 "$WORKDIR/ssh-root.err" 2>/dev/null)"
  fi
  who=$(timeout 30 ssh $SSH_OPTS "hermes@hermes-ssh.$LAB_DOMAIN" whoami 2>"$WORKDIR/ssh-hermes.err" || true)
  if [ "$who" = "hermes" ]; then
    res ssh_hermes_whoami PASS "fqdn=hermes-ssh.$LAB_DOMAIN user=$who"
  else
    res ssh_hermes_whoami FAIL "user=${who:-none} $(tail -1 "$WORKDIR/ssh-hermes.err" 2>/dev/null)"
  fi
  pw=$(timeout 30 ssh $SSH_OPTS "root@hermes-ssh.$LAB_DOMAIN" \
    "cat /home/hermes/.hermes/webapp-password.txt" 2>"$WORKDIR/ssh-pw.err" || true)
  if [ -n "$pw" ]; then
    printf '{"provider":"basic","username":"hermes","password":"%s"}' "$pw" \
      > "$WORKDIR/login-request.json"
    chmod 600 "$WORKDIR/login-request.json"
    pw_code=$(curl -sS --max-time 25 --cacert "$CA_FILE" -c "$WORKDIR/cookies.txt" \
      -H 'Content-Type: application/json' --data-binary @"$WORKDIR/login-request.json" \
      -o "$WORKDIR/login-response.json" -w '%{http_code}' \
      "https://hermes.$LAB_DOMAIN/auth/password-login" || true)
    rm -f "$WORKDIR/login-request.json"
    if [ "$pw_code" = "200" ] && grep -Fq '"ok":true' "$WORKDIR/login-response.json"; then
      res webapp_password_login PASS "user=hermes"
    else
      res webapp_password_login FAIL "code=${pw_code:-none}"
    fi
    me_code=$(curl -sS --max-time 25 --cacert "$CA_FILE" -b "$WORKDIR/cookies.txt" \
      -o "$WORKDIR/auth-me.json" -w '%{http_code}' \
      "https://hermes.$LAB_DOMAIN/api/auth/me" || true)
    if [ "$me_code" = "200" ] && python3 - "$WORKDIR/auth-me.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
sys.exit(0 if data.get("provider") == "basic" else 1)
PY
    then
      res webapp_auth_me PASS "provider=basic"
    else
      res webapp_auth_me FAIL "code=${me_code:-none}"
    fi
    st_code=$(curl -sS --max-time 25 --cacert "$CA_FILE" -b "$WORKDIR/cookies.txt" \
      -o "$WORKDIR/status.json" -w '%{http_code}' \
      "https://hermes.$LAB_DOMAIN/api/status" || true)
    if [ "$st_code" = "200" ] && python3 - "$WORKDIR/status.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
ok = data.get("gateway_running") is True and data.get("auth_required") is True
sys.exit(0 if ok else 1)
PY
    then
      res webapp_status PASS "gateway_running=true auth_required=true"
    else
      res webapp_status FAIL "code=${st_code:-none}"
    fi
  else
    res webapp_password_login FAIL "could not read webapp password over SSH"
    res webapp_auth_me FAIL "skipped: no password"
    res webapp_status FAIL "skipped: no password"
  fi

  # --- VNC: RFB banner and VncAuth security type on the private DNS name ---
  vnc_result=$(timeout 150 python3 - "$LAB_DOMAIN" <<'PY' 2>&1
import socket, sys, time
host = "hermes-vnc." + sys.argv[1]
last = None
for _ in range(24):
    try:
        s = socket.create_connection((host, 5900), timeout=10)
        banner = s.recv(12)
        if not banner.startswith(b"RFB "):
            print("banner_bad", banner)
            sys.exit(2)
        print("banner " + banner.decode(errors="replace").strip())
        s.sendall(b"RFB 003.008\n")
        n = s.recv(1)
        types = list(s.recv(n[0])) if n else []
        names = {1: "None", 2: "VncAuth", 16: "Tight", 18: "TLS", 19: "VeNCrypt"}
        print("security " + " ".join(names.get(t, str(t)) for t in types))
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001 - retry while the VM boots
        last = exc
        time.sleep(5)
print("error", repr(last))
sys.exit(1)
PY
)
  if printf '%s' "$vnc_result" | grep -q '^banner RFB 003\.'; then
    res vnc_rfb_banner PASS "$(printf '%s' "$vnc_result" | head -n1)"
  else
    res vnc_rfb_banner FAIL "$vnc_result"
  fi
  if printf '%s' "$vnc_result" | grep -q 'VncAuth'; then
    res vnc_auth_methods PASS "VncAuth offered on hermes-vnc.$LAB_DOMAIN:5900"
  else
    res vnc_auth_methods FAIL "$vnc_result"
  fi
fi
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--auth-key-file", default=str(ROOT / "secrets/tailscale-authkey")
    )
    ap.add_argument(
        "--staging-roots",
        default=str(ROOT / "test/certs/letsencrypt-staging-roots.pem"),
    )
    ap.add_argument("--tailscale-dir", default=str(DEFAULT_TS_DIR))
    ap.add_argument("--lab-domain", default="lab.example.com")
    ap.add_argument("--caddy-ip", default="10.10.0.10")
    ap.add_argument("--client-hostname", default="atlas-test-client")
    ap.add_argument("--workdir", default=None)
    ap.add_argument(
        "--modalities",
        action="store_true",
        help="Also test SSH, VNC and the Hermes webapp through lab DNS names",
    )
    ap.add_argument("--hermes-ip", default="10.10.0.40")
    ap.add_argument(
        "--ssh-key", default=str(ROOT / "out/bootstrap/hermes_ed25519")
    )
    args = ap.parse_args()

    workdir = Path(
        args.workdir
        or (ROOT / "out/test-e2e" / f"tailnet-client-{time.strftime('%Y%m%d-%H%M%S')}")
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    script = workdir / "client-inner.sh"
    script.write_text(INNER_SCRIPT)

    auth_key_file = Path(args.auth_key_file).resolve()
    if not auth_key_file.is_file():
        raise SystemExit(f"missing client auth key file: {auth_key_file}")
    ts_dir = Path(args.tailscale_dir).resolve()
    if not (ts_dir / "tailscaled").is_file() or not (ts_dir / "tailscale").is_file():
        raise SystemExit(f"tailscale binaries not found in {ts_dir}")
    ca_file = Path(args.staging_roots).resolve()
    if not ca_file.is_file():
        raise SystemExit(f"staging roots not found: {ca_file}")

    env = os.environ.copy()
    env.update(
        {
            "WORKDIR": str(workdir),
            "TS_DIR": str(ts_dir),
            "AUTH_KEY_FILE": str(auth_key_file),
            "CA_FILE": str(ca_file),
            "LAB_DOMAIN": args.lab_domain,
            "CADDY_IP": args.caddy_ip,
            "CLIENT_HOSTNAME": args.client_hostname,
            "MODALITIES": "1" if args.modalities else "0",
            "HERMES_IP": args.hermes_ip,
            "SSH_KEY": str(Path(args.ssh_key).resolve()),
        }
    )
    cmd = ["unshare", "-Urnm", "--propagation", "private", "bash", str(script)]
    if not shutil.which("slirp4netns"):
        raise SystemExit("slirp4netns is required for client namespace networking")
    start = time.time()
    (workdir / "ns.pid").unlink(missing_ok=True)
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    ns_pid_file = workdir / "ns.pid"
    ns_pid = None
    for _ in range(120):
        if ns_pid_file.exists():
            text = ns_pid_file.read_text().strip()
            if text.isdigit():
                ns_pid = text
                break
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    slirp = None
    slirp_log = None
    if ns_pid is None:
        output = proc.communicate(timeout=30)[0] or ""
    else:
        with open(workdir / "slirp4netns.log", "wb") as slirp_log:
            slirp = subprocess.Popen(
                ["slirp4netns", "--configure", "--mtu=65520", ns_pid, "tap0"],
                stdout=slirp_log,
                stderr=subprocess.STDOUT,
            )
            try:
                output = proc.communicate(timeout=1500)[0] or ""
            except subprocess.TimeoutExpired:
                proc.kill()
                output = (proc.communicate()[0] or "") + "\nTIMEOUT\n"
            finally:
                if slirp.poll() is None:
                    slirp.terminate()
                    try:
                        slirp.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        slirp.kill()
    (workdir / "client.log").write_text(output)

    results = {}
    for line in output.splitlines():
        if line.startswith("RESULT "):
            parts = line.split(" ", 3)
            if len(parts) >= 3:
                results[parts[1]] = {
                    "status": parts[2],
                    "detail": parts[3] if len(parts) > 3 else "",
                }
    required = [
        "network_tap",
        "network_http",
        "tailscaled_socket",
        "tailscale_up",
        "tailscale_backend",
        "tailscale_self_ip",
        "tailnet_peer_atlas",
        "dns_split_config",
        "dns_caddy",
        "dns_test",
        "dns_wildcard-probe",
        "dns_hermes",
        "tls_cert_staging",
        "tls_hermes",
        "http_caddy",
        "http_test",
        "http_wildcard-probe",
    ]
    if args.modalities:
        required += [
            "dns_hermes-ssh",
            "dns_hermes-vnc",
            "ssh_root_hostname",
            "ssh_hermes_whoami",
            "webapp_https_login",
            "webapp_auth_providers",
            "webapp_password_login",
            "webapp_auth_me",
            "webapp_status",
            "vnc_rfb_banner",
            "vnc_auth_methods",
        ]
    missing = [k for k in required if k not in results]
    failed = [k for k in required if results.get(k, {}).get("status") != "PASS"]
    summary = {
        "workdir": str(workdir),
        "duration_s": round(time.time() - start, 1),
        "returncode": proc.returncode,
        "checks_total": len(results),
        "required_missing": missing,
        "required_failed": failed,
        "results": results,
    }
    (workdir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    outdir = ROOT / "out/evidence"
    outdir.mkdir(exist_ok=True)
    shutil.copyfile(
        workdir / "summary.json", outdir / "real-tailnet-client-summary.json"
    )
    shutil.copyfile(workdir / "client.log", outdir / "real-tailnet-client.log")
    print(output)
    print(json.dumps(summary, indent=2))
    if proc.returncode == 0 and not missing and not failed:
        print("tailnet client DNS/TLS test PASSED")
        return 0
    print(f"tailnet client DNS/TLS test FAILED: missing={missing} failed={failed}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
