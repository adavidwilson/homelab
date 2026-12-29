#!/bin/bash
# Validate the project without physical hardware.
#   ./scripts/validate_project.sh           # static + patch + unit tests (+ image checks if built)
#   ./scripts/validate_project.sh --e2e    # also run the QEMU wired + wifi end-to-end tests
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:$HOME/.local/go/bin:$HOME/.local/tools/usr/bin:$PATH"
export GOPATH="${GOPATH:-$HOME/.local/gopath}"
export GOFLAGS="${GOFLAGS:--mod=mod}"

RUN_E2E=0
[ "${1:-}" = "--e2e" ] && RUN_E2E=1

FAILED=0
PASSED=0
pass() {
  echo "PASS: $*"
  PASSED=$((PASSED + 1))
}
fail() {
  echo "FAIL: $*"
  FAILED=$((FAILED + 1))
}

section() {
  echo
  echo "== $*"
}

TMP="$(mktemp -d "${TMPDIR:-/tmp}/incusos-validate.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# ---------------------------------------------------------------- syntax & unit tests
section "Shell and Python syntax"
for f in "$ROOT"/scripts/*.sh "$ROOT"/scripts/test/*.sh "$ROOT"/test/overlay/usr/local/lib/incusos-test/*.sh; do
  [ -f "$f" ] || continue
  if bash -n "$f"; then pass "bash -n $(basename "$f")"; else fail "bash -n $f"; fi
done
if python3 -m py_compile "$ROOT"/scripts/*.py "$ROOT"/tests/*.py; then pass "python compile"; else fail "python compile"; fi

section "Host-side unit tests (GPT, seeds)"
if python3 -m unittest discover -s "$ROOT/tests" -v >"$TMP/unittest.log" 2>&1; then
  pass "python unit tests ($(grep -c '^test_' "$TMP/unittest.log" || true) tests)"
else
  fail "python unit tests"
  cat "$TMP/unittest.log"
fi

# ---------------------------------------------------------------- patch application + Go tests
section "Pinned upstream + patch application"
# shellcheck disable=SC1091
. "$ROOT/upstream.lock"
MIRROR="$ROOT/out/cache/upstream.git"
if [ ! -d "$MIRROR" ]; then
  mkdir -p "$(dirname "$MIRROR")"
  git clone --bare --filter=blob:none "$UPSTREAM_URL" "$MIRROR" >/dev/null 2>&1 || true
fi
if git -C "$MIRROR" cat-file -e "$UPSTREAM_COMMIT^{commit}" 2>/dev/null ||
  git -C "$MIRROR" fetch --quiet origin "$UPSTREAM_COMMIT" 2>/dev/null; then
  pass "upstream commit $UPSTREAM_COMMIT available"
else
  fail "cannot fetch upstream commit $UPSTREAM_COMMIT"
fi

SRC="$TMP/src"
if git -C "$MIRROR" worktree add --detach "$SRC" "$UPSTREAM_COMMIT" >/dev/null 2>&1; then
  patches_ok=1
  for p in "$ROOT"/patches/*.patch; do
    if ! git -C "$SRC" apply "$p" 2>"$TMP/patch.err"; then
      fail "patch does not apply: $(basename "$p")"
      cat "$TMP/patch.err"
      patches_ok=0
    fi
  done
  if [ "$patches_ok" = 1 ]; then
    pass "all $(find "$ROOT/patches" -maxdepth 1 -name "*.patch" | wc -l) patches apply sequentially to $UPSTREAM_COMMIT"
  fi

  section "Go build + unit tests on patched source"
  if [ "$patches_ok" = 1 ]; then
    if (cd "$SRC/incus-osd" && go build ./...) >"$TMP/gobuild.log" 2>&1; then
      pass "go build ./..."
    else
      fail "go build ./..."
      tail -30 "$TMP/gobuild.log"
    fi
    if (cd "$SRC/incus-osd" && go test ./internal/network ./internal/seed ./internal/nftables ./internal/rest ./api/...) >"$TMP/gotest.log" 2>&1; then
      pass "go test network/seed/nftables/rest/api"
    else
      fail "go test"
      tail -40 "$TMP/gotest.log"
    fi
    if (cd "$SRC/incus-osd" && go test ./internal/network -run 'TestWireless|TestIwd|TestHasWireless' -v) >"$TMP/wifitest.log" 2>&1; then
      pass "wireless Go tests: $(grep -c -- '--- PASS' "$TMP/wifitest.log") passed"
    else
      fail "wireless Go tests"
      tail -30 "$TMP/wifitest.log"
    fi
    if [ -z "$(gofmt -l "$SRC/incus-osd/internal/network" "$SRC/incus-osd/internal/seed" "$SRC/incus-osd/internal/nftables" "$SRC/incus-osd/internal/rest" "$SRC/incus-osd/cmd" 2>/dev/null)" ]; then
      pass "gofmt clean"
    else
      fail "gofmt differences found"
    fi

    section "Patch content assertions"
    if grep -q '^enable iwd.service' "$SRC/mkosi.images/base/mkosi.extra/usr/lib/systemd/system-preset/00-incus-os.preset"; then
      pass "iwd.service enabled in preset"
    else
      fail "iwd preset missing"
    fi
    if grep -q 'iwd' "$SRC/mkosi.images/base/mkosi.conf.d/03-core-packages.conf"; then
      pass "iwd package in base image"
    else
      fail "iwd package missing"
    fi
    if grep -q 'firmware-iwlwifi' "$SRC/mkosi.images/base/mkosi.conf.d/03-core-packages.conf"; then
      pass "firmware-iwlwifi package in base image"
    else
      fail "firmware-iwlwifi missing"
    fi
    if grep -q '"var/lib/iwd"' "$SRC/incus-osd/cmd/initrd-utils/cleanup.go"; then
      pass "var/lib/iwd persisted across root cleanup"
    else
      fail "cleanup allowlist missing var/lib/iwd"
    fi
    if grep -q 'homelab0.*10.10.0.2.*8443.*accept' "$SRC/incus-osd/internal/nftables/nft.go"; then
      pass "management guest direct host API firewall exception present"
    else
      fail "management guest firewall exception missing"
    fi
    if grep -q 'EnsureBakedApplications' "$SRC/incus-osd/cmd/incus-osd/main.go"; then
      pass "baked application hook present"
    else
      fail "baked application hook missing"
    fi
    if grep -q 'gpu-support' "$SRC/incus-osd/internal/applications/baked.go" && grep -q 'bakedApplications = \[\]string{"incus", "gpu-support"}' "$SRC/incus-osd/internal/applications/baked.go"; then
      pass "baked application list includes gpu-support"
    else
      fail "baked gpu-support application missing"
    fi
    if grep -q 'INCUSOS_SKIP_APPS' "$SRC/app-build/build-applications.py"; then
      pass "app-build supports INCUSOS_SKIP_APPS (NVIDIA userland skipped)"
    else
      fail "INCUSOS_SKIP_APPS filter missing"
    fi
    if python3 - "$SRC/incus-osd/cmd/incus-osd/main.go" "$SRC/incus-osd/internal/seed/wifi.go" <<'PYCHECK'
import sys
from pathlib import Path
main = Path(sys.argv[1]).read_text()
seed = Path(sys.argv[2]).read_text()
assert main.index("s.ServicesSeedApplied = true") < main.index("seed.ScrubServicesSeed(ctx)"), "services seed scrubbed before application"
assert main.index("seed.ScrubServicesSeed(ctx)") < main.index("// Run services startup actions"), "services seed scrub must happen before service startup"
wifi = seed[seed.index("func ScrubWifiSeed"):seed.index("func ScrubServicesSeed")]
assert "stripServiceSecrets" not in wifi, "ScrubWifiSeed must not strip the Tailscale auth key before services seed is applied"
PYCHECK
    then
      pass "Tailscale auth key scrubbed only after services seed is applied"
    else
      fail "services seed scrub ordering/location regression"
    fi
    if grep -q 'RouteMetric={{.RouteMetricValue}}' "$SRC/incus-osd/internal/network/templates/network-common.txt" &&
      grep -q 'Metric={{.Metric}}' "$SRC/incus-osd/internal/network/templates/network-common.txt" &&
      grep -q 'func validateRouteMetric' "$SRC/incus-osd/internal/network/networkd_validate.go" &&
      grep -q 'func uniqueEthernetMAC' "$SRC/incus-osd/internal/network/wireless.go"; then
      pass "route metric and wired auto-MAC support present"
    else
      fail "route metric or wired auto-MAC support missing"
    fi
    if python3 - "$SRC/incus-osd/internal/nftables/nft.go" <<'PYCHECK'
import sys
from pathlib import Path
nft = Path(sys.argv[1]).read_text()
assert nft.index("for _, iface := range networkCfg.Wireguard") < nft.index('"tcp", "dport", "8443", "drop"'), "global 8443 drop must follow per-interface firewall rules"
PYCHECK
    then
      pass "8443 drop rule runs after per-interface firewall rules"
    else
      fail "8443 drop rule ordering regression"
    fi
  fi
  git -C "$MIRROR" worktree remove --force "$SRC" >/dev/null 2>&1 || true
else
  fail "could not create upstream worktree"
fi

# ---------------------------------------------------------------- seed hygiene
section "Seed hygiene"
if [ -d "$ROOT/secrets" ] && [ -f "$ROOT/keys/admin-client.crt" ] && [ -f "$ROOT/keys/update-ca.crt" ]; then
  for mode in base test-wired test-wifi; do
    python3 "$ROOT/scripts/make_seed.py" --mode "$mode" --out "$TMP/$mode.tar" >/dev/null || fail "render $mode seed"
  done
  if python3 - "$ROOT" "$TMP" <<'PY'
import sys, tarfile
from pathlib import Path
root, tmp = Path(sys.argv[1]), Path(sys.argv[2])
secrets = []
for name in ("wifi-ssid", "wifi-password", "tailscale-authkey"):
    p = root / "secrets" / name
    if p.exists():
        v = p.read_text().strip()
        if v:
            secrets.append(v)
needles = [s.encode() for s in secrets]
problems = []
for mode in ("base", "test-wired", "test-wifi"):
    with tarfile.open(tmp / f"{mode}.tar") as t:
        for m in t.getmembers():
            if not m.isfile():
                continue
            data = t.extractfile(m).read()
            for n in needles:
                if n in data:
                    problems.append(f"{mode}.tar:{m.name} contains a real secret")
        names = [m.name for m in t.getmembers()]
        if mode == "base":
            if "wifi.yaml" in names or "network.yaml" in names or "services.yaml" in names:
                problems.append("base seed contains site-specific files")
            if any(b"wifi_test" in t.extractfile(m).read() for m in t.getmembers() if m.isfile()):
                problems.append("base seed contains test probe data")
        if mode == "test-wired" and "wifi.yaml" in names:
            problems.append(f"{mode} seed has wifi.yaml")
if problems:
    print("\n".join(problems)); sys.exit(1)
sys.exit(0)
PY
  then
    pass "base/test seeds contain no real secrets or site-specific files"
  else
    fail "seed hygiene"
  fi
else
  echo "SKIP: secrets/ or keys/ not initialized on this checkout"
fi

# ---------------------------------------------------------------- image checks
section "Built image checks"
latest_file() {
  local dir="$1"
  shift
  find "$dir" -maxdepth 1 -type f "$@" -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -n1 | cut -d' ' -f2-
}
PROD_IMG=$(latest_file "$ROOT/out/images" -name 'incusos-wifi-*.img' ! -name '*-test.img')
PROD_ISO=$(latest_file "$ROOT/out/images" -name 'incusos-wifi-*.iso' ! -name '*-test.iso')
TEST_IMG=$(latest_file "$ROOT/out/images" -name 'incusos-wifi-*-test.img')
if [ -n "$PROD_IMG" ] && [ -n "$PROD_ISO" ]; then
  if python3 - "$PROD_IMG" "$PROD_ISO" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parent.parent.parent / "scripts"))
import gpt
img, iso = Path(sys.argv[1]), Path(sys.argv[2])
g1 = gpt.GPT(img, 512); g1.verify()
g2 = gpt.GPT(iso, 2048); g2.verify()
names1 = [(p.name, g1.partition_bytes(p)) for p in g1.partitions]
names2 = [(p.name, g2.partition_bytes(p)) for p in g2.partitions]
assert names1 == names2, (names1, names2)
assert any(n == "esp" for n, _ in names1), "no esp partition"
assert any(n == "seed-data" for n, _ in names1), "no seed-data partition"
assert g1.disk_guid == g2.disk_guid, "disk GUID differs between raw and ISO"
print(f"raw/iso partitions verified: {[n for n, _ in names1]}")
PY
  then
    pass "raw + ISO GPT valid, same partition labels/offsets/GUIDs"
  else
    fail "raw/ISO GPT verification"
  fi

  # Public base image seed tar area must be empty; the baked Incus app header
  # must be present after it with no credentials in the seed area.
  if python3 - "$ROOT" "$PROD_IMG" <<'PY'
import json, struct, sys
from pathlib import Path
root, img = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(root / "scripts"))
import gpt
g = gpt.GPT(img, 512)
p = g.find("seed-data")
off, size = g.partition_bytes(p)
with open(img, "rb") as f:
    f.seek(off)
    head = f.read(min(size, 1024 * 1024)).rstrip(b"\x00")
    if head:
        sys.exit("seed tar area is not empty in public base image")
    f.seek(off + 16 * 1024 * 1024)
    n = struct.unpack("<I", f.read(4))[0]
    header = json.loads(f.read(n))
assert header["version"] == 1
assert "incus.raw" in header["files"], "baked incus app missing"
assert "gpu-support.raw" in header["files"], "baked gpu-support app missing"
for name, meta in header["files"].items():
    assert meta["offset"] >= 64 * 1024 * 1024, f"{name}: bad offset"
    assert meta["size"] > 0, f"{name}: empty"
    assert meta["offset"] + meta["size"] <= size, f"{name}: exceeds seed-data partition"
sys.exit(0)
PY
  then
    pass "public base image seed tar area empty; baked Incus + gpu-support app header present"
  else
    fail "public base image seed partition layout check"
  fi

  MANIFEST=$(latest_file "$ROOT/out/artifacts" \( -name 'incusos-wifi-*-test-base.manifest' -o -name 'incusos-wifi-*-base.manifest' \))
  if [ -n "$MANIFEST" ]; then
    if grep -q '"name": "iwd"' "$MANIFEST" && grep -q '"name": "firmware-iwlwifi"' "$MANIFEST" && grep -q '"name": "wireless-regdb"' "$MANIFEST"; then
      pass "iwd, firmware-iwlwifi, wireless-regdb installed in image"
    else
      fail "wireless packages missing from manifest"
    fi
    case "$MANIFEST" in
      *-test-base.manifest)
        if grep -q '"name": "hostapd"' "$MANIFEST"; then
          pass "test-only hostapd present in test manifest"
        else
          fail "test overlay hostapd missing"
        fi
        ;;
      *)
        if grep -q '"name": "hostapd"' "$MANIFEST"; then
          fail "hostapd (test-only) present in production image?"
        else
          pass "no test-only hostapd in production manifest"
        fi
        ;;
    esac
  fi

  if [ -f "$ROOT/keys/mkosi.crt" ] && command -v sbverify >/dev/null 2>&1; then
    if mcopy -i "$PROD_IMG@@1048576" '::/EFI/Linux/*.efi' "$TMP/" >/dev/null 2>&1; then
      ok=1
      for uki in "$TMP"/*.efi; do
        [ -f "$uki" ] || continue
        sbverify --cert "$ROOT/keys/mkosi.crt" "$uki" >/dev/null 2>&1 || ok=0
      done
      if [ "$ok" = 1 ]; then
        pass "UKI signature verifies against personal signing cert"
      else
        fail "UKI signature check"
      fi
    else
      echo "SKIP: mcopy could not read EFI/Linux from ESP"
    fi
  else
    echo "SKIP: sbverify not available or mkosi.crt missing"
  fi
else
  echo "SKIP: no built production image found (run scripts/build.sh)"
fi

if [ "$RUN_E2E" = 1 ]; then
  section "QEMU end-to-end tests"
  if [ -z "$TEST_IMG" ]; then
    fail "no test image found; build with scripts/build.sh --test"
  else
    for mode in wired wifi; do
      python3 "$ROOT/scripts/make_seed.py" --mode "test-$mode" --out "$TMP/seed-$mode.tar" >/dev/null
      if python3 "$ROOT/scripts/test_e2e.py" --image "$TEST_IMG" --seed "$TMP/seed-$mode.tar" --mode "$mode"; then
        pass "QEMU e2e $mode"
      else
        fail "QEMU e2e $mode"
      fi
    done
  fi
fi

echo
echo "Validation summary: $PASSED passed, $FAILED failed"
[ "$FAILED" = 0 ]
