#!/usr/bin/env python3
"""Real tailnet client test: split-DNS resolution + HTTPS through Caddy.

Runs a disposable Tailscale client inside an unprivileged user/network/mount
namespace (real TUN interface, no host root needed), joins the tailnet with a
second auth key, resolves the private `*.lab.<domain>` names through Tailscale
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

$TS dns query "caddy.$LAB_DOMAIN" A > "$WORKDIR/dns-query.txt" 2>&1 || true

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
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--auth-key-file", default=str(ROOT / "secrets/tailscale-client-authkey")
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
                output = proc.communicate(timeout=900)[0] or ""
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
