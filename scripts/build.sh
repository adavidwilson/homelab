#!/bin/bash
# Reproducible rootless build of the Wi-Fi-enabled IncusOS image.
#
# Steps: fetch pinned upstream -> apply patches -> personal signing keys ->
# Go binaries + helper debs -> app artifacts -> mkosi image build ->
# inject Secure Boot/random seed -> raw USB image + ISO (rootless GPT conversion).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/out"
SRC="$OUT/src/incus-os"
CACHE="$OUT/cache"
LOGS="$OUT/logs"
IMAGES="base incus debug gpu-support"
# The appliance is Intel-only: skip the proprietary NVIDIA userland and kernel
# module sources in the gpu-support image (linux-firmware-gpu still ships the
# i915/xe/amdgpu firmware; the base image ships the GPU kernel modules).
APP_SKIP_LIST="${INCUSOS_SKIP_APPS:-nvidia-driver nvidia-open-gpu-kernel-modules}"
CLEAN=0
SKIP_APPS=0
TEST_IMAGE=0
OS_VERSION="${OS_VERSION:-}"

usage() {
  echo "usage: scripts/build.sh [--version YYYYMMDDHHMM] [--images 'base incus debug gpu-support'] [--skip-apps] [--test] [--clean]" >&2
  exit "${1:-2}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version)
      OS_VERSION="$2"
      shift 2
      ;;
    --images)
      IMAGES="$2"
      shift 2
      ;;
    --clean)
      CLEAN=1
      shift
      ;;
    --skip-apps)
      SKIP_APPS=1
      shift
      ;;
    --test)
      TEST_IMAGE=1
      shift
      ;;
    -h | --help) usage 0 ;;
    *)
      echo "unknown option: $1" >&2
      usage
      ;;
  esac
done

# Tool path defaults (rootless builder layout).
export PATH="$HOME/.local/bin:$HOME/.local/go/bin:$HOME/.local/tools/usr/bin:$PATH"
export GOPATH="${GOPATH:-$HOME/.local/gopath}"
export GOFLAGS="${GOFLAGS:--mod=mod}"
export PATH="$GOPATH/bin:$PATH"

for tool in git python3 go mkosi openssl dpkg-deb mcopy mdir mdel mmd mattrib tar; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "ERROR: required tool '$tool' not found in PATH." >&2
    echo "Install: mkosi 27.1 (pip install from systemd/mkosi@v27.1), Go >=1.26, mtools, dpkg, openssl, git, python3." >&2
    exit 1
  fi
done

mkdir -p "$OUT/images" "$OUT/artifacts" "$CACHE" "$LOGS" "$ROOT/keys"
chmod 700 "$ROOT/keys"

# shellcheck disable=SC1091
. "$ROOT/upstream.lock"
UPSTREAM_URL="${UPSTREAM_URL:-https://github.com/lxc/incus-os.git}"
UPSTREAM_COMMIT="${UPSTREAM_COMMIT:?upstream.lock must set UPSTREAM_COMMIT}"

if [ "$CLEAN" = 1 ]; then
  echo "== removing $SRC"
  rm -rf "$SRC"
fi

if [ ! -d "$SRC/.git" ]; then
  echo "== cloning upstream IncusOS"
  mkdir -p "$OUT/src"
  git clone "$UPSTREAM_URL" "$SRC"
fi

echo "== checking out pinned upstream $UPSTREAM_COMMIT"
git -C "$SRC" fetch --all --tags --quiet || true
git -C "$SRC" checkout --force "$UPSTREAM_COMMIT"
git -C "$SRC" reset --hard "$UPSTREAM_COMMIT" >/dev/null
git -C "$SRC" clean -fdq \
  -e app-build -e mkosi.packages -e certs \
  -e mkosi.crt -e mkosi.key -e .cache -e mkosi.output -e mkosi.tools 2>/dev/null || true

echo "== applying local patches"
shopt -s nullglob
PATCHES=("$ROOT"/patches/*.patch)
shopt -u nullglob
if [ ${#PATCHES[@]} -eq 0 ]; then
  echo "ERROR: no patches found in $ROOT/patches" >&2
  exit 1
fi
for p in "${PATCHES[@]}"; do
  echo "   $(basename "$p")"
  git -C "$SRC" apply --whitespace=nowarn "$p"
done

# Only build the mkosi subimages requested (base/incus/debug by default). This keeps
# the build tractable without maintaining diverging copies of the app image configs.
echo "== selecting mkosi subimages: $IMAGES"
DISABLED_DIR="$OUT/src/disabled-mkosi-images"
rm -rf "$DISABLED_DIR"
mkdir -p "$DISABLED_DIR"
for img in "$SRC"/mkosi.images/*; do
  name="$(basename "$img")"
  case " $IMAGES " in
    *" $name "*) ;;
    *) mv "$img" "$DISABLED_DIR/$name" ;;
  esac
done

# Remove any previous test-only overlay files so a production build after a
# test build never inherits the probe or simulated AP service.
rm -rf "$SRC/mkosi.images/base/mkosi.extra/usr/local/bin/incusos-test-probe" \
  "$SRC/mkosi.images/base/mkosi.extra/usr/local/lib/incusos-test" \
  "$SRC/mkosi.images/base/mkosi.extra/usr/lib/systemd/system/incusos-test-ap.service" \
  "$SRC/mkosi.images/base/mkosi.extra/usr/lib/systemd/system/incusos-test-probe.service" \
  "$SRC/mkosi.images/base/mkosi.extra/usr/lib/systemd/system-preset/99-incusos-test.preset" \
  "$SRC/mkosi.images/base/mkosi.conf.d/95-test.conf"

# Optional test-only overlay: an in-guest probe service and mac80211_hwsim/hostapd
# AP simulator. Never included in production images.
if [ "$TEST_IMAGE" = 1 ]; then
  echo "== adding TEST-ONLY overlay (probe + simulated AP)"
  cp -a "$ROOT/test/overlay/." "$SRC/mkosi.images/base/mkosi.extra/"
  chmod 755 "$SRC/mkosi.images/base/mkosi.extra/usr/local/bin/incusos-test-probe" \
    "$SRC/mkosi.images/base/mkosi.extra/usr/local/lib/incusos-test/ap-setup.sh"
  cat >"$SRC/mkosi.images/base/mkosi.conf.d/95-test.conf" <<'EOF'
[Content]
Packages=
    bash
    dnsmasq-base
    hostapd
    iputils-ping
    iw
    jq
EOF
fi

# --- Signing keys (personal / development chain generated from upstream's test key script).
echo "== preparing signing keys"
KEYS_BACKUP="$ROOT/keys/incusos"
if [ ! -d "$KEYS_BACKUP" ]; then
  echo "   generating personal Secure Boot/update keys (first build)"
  for tool in cert-to-efi-sig-list sign-efi-sig-list; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      echo "ERROR: '$tool' (efitools) is required to generate the personal signing keys." >&2
      echo "       Install efitools on the builder or place the generated certs in keys/incusos/." >&2
      exit 1
    fi
  done
  rm -rf "$SRC/certs" "$SRC/incus-osd/certs/files"
  (cd "$SRC" && ./scripts/test/generate-test-certificates.sh && ./scripts/test/generate-secure-boot-vars.sh)
  mkdir -p "$KEYS_BACKUP"
  cp -a "$SRC/certs" "$KEYS_BACKUP/certs"
  cp -a "$SRC/incus-osd/certs/files" "$KEYS_BACKUP/certs-files"
  chmod -R go-rwx "$KEYS_BACKUP"
  # Update CA public cert for the update provider seed.
  cp "$KEYS_BACKUP/certs-files/update-E1.crt" "$ROOT/keys/update-ca.crt"
  chmod 644 "$ROOT/keys/update-ca.crt"
  echo "   keys stored in $KEYS_BACKUP (private keys; back this directory up securely)"
else
  echo "   using existing keys from $KEYS_BACKUP"
  rm -rf "$SRC/certs" "$SRC/incus-osd/certs/files"
  cp -a "$KEYS_BACKUP/certs" "$SRC/certs"
  cp -a "$KEYS_BACKUP/certs-files" "$SRC/incus-osd/certs/files"
  chmod -R u+rwX,go-rwx "$SRC/certs"
fi
chmod 600 "$SRC"/certs/*.key 2>/dev/null || true

(cd "$SRC" && ./scripts/test/switch-secure-boot-signing-key.sh 1)
cp "$SRC/mkosi.crt" "$ROOT/keys/mkosi.crt"
chmod 644 "$ROOT/keys/mkosi.crt"
mkdir -p "$SRC/mkosi.images/base/mkosi.extra/boot/EFI" "$SRC/mkosi.images/base/mkosi.extra/usr/lib/verity.d"
cp "$SRC/incus-osd/certs/files/secureboot-DB-"*.crt "$SRC/mkosi.images/base/mkosi.extra/usr/lib/verity.d/"

# --- Build Go binaries, helper debs, and app artifacts.
echo "== building incus-osd and helper binaries"
(cd "$SRC" && make incus-osd flasher-tool generate-licenses generate-manifests image-publisher initrd-utils)
# Always refresh the incus-osd binary embedded in the base image. A full
# app-build would do this, but --skip-apps skips app-build, which can otherwise
# leave a stale patched binary in the base tree.
mkdir -p "$SRC/mkosi.images/base/mkosi.extra/usr/local/bin"
install -m 0755 "$SRC/incus-osd/incus-osd" "$SRC/mkosi.images/base/mkosi.extra/usr/local/bin/incus-osd"

echo "== building helper .debs (rootless dpkg-deb)"
cp "$SRC/incus-osd/initrd-utils" "$SRC/mkosi.packages/initrd-utils/initrd-utils"
rm -rf "$SRC/mkosi.packages/initrd-utils/repart.d"
cp -R "$SRC/mkosi.images/base/mkosi.extra/usr/lib/repart.d" "$SRC/mkosi.packages/initrd-utils/"
python3 "$ROOT/scripts/build_debs.py" "$SRC" "$SRC/mkosi.packages"

if [ "$SKIP_APPS" = 0 ]; then
  echo "== building application artifacts for images: $IMAGES (skipping: $APP_SKIP_LIST)"
  (cd "$SRC/app-build" && INCUSOS_IMAGES="$IMAGES" INCUSOS_SKIP_APPS="$APP_SKIP_LIST" python3 build-applications.py) \
    >"$LOGS/app-build.log" 2>&1 || {
      tail -40 "$LOGS/app-build.log" >&2
      exit 1
    }
else
  echo "== skipping application artifact build (--skip-apps)"
fi

if [ -z "$OS_VERSION" ]; then
  OS_VERSION="$(date -u +%Y%m%d%H%M)"
fi
printf '#!/bin/sh\necho %s\n' "$OS_VERSION" >"$SRC/mkosi.version"
chmod +x "$SRC/mkosi.version"

echo "== building image with mkosi (version $OS_VERSION, images: $IMAGES)"
BUILD_LOG="$LOGS/mkosi-build-${OS_VERSION}.log"
set +e
(cd "$SRC" && mkosi -f --cache-dir "$CACHE/mkosi" build) >"$BUILD_LOG" 2>&1
rc=$?
set -e
if [ $rc -ne 0 ]; then
  echo "ERROR: mkosi build failed; last log lines:" >&2
  tr '\r' '\n' <"$BUILD_LOG" | tail -40 >&2
  exit $rc
fi

RAW="$SRC/mkosi.output/IncusOS_${OS_VERSION}.raw"
if [ ! -f "$RAW" ]; then
  echo "ERROR: expected image $RAW not found" >&2
  ls -la "$SRC/mkosi.output" >&2
  exit 1
fi

echo "== injecting Secure Boot variables and random seed"
(cd "$SRC" && ./scripts/inject-secure-boot-vars.sh "$RAW" && ./scripts/inject-random-seed.sh "$RAW")

if [ ! -f "$SRC/mkosi.output/incus.raw" ]; then
  echo "ERROR: $SRC/mkosi.output/incus.raw missing; cannot bake Incus application" >&2
  exit 1
fi
BAKE_ARGS=(--incus "$SRC/mkosi.output/incus.raw")
if [ -f "$SRC/mkosi.output/gpu-support.raw" ]; then
  BAKE_ARGS+=(--gpu-support "$SRC/mkosi.output/gpu-support.raw")
fi
echo "== baking signed application sysexts into seed-data partition"
python3 "$ROOT/scripts/inject_baked_incus.py" "$RAW" "${BAKE_ARGS[@]}"

IMG_NAME="incusos-wifi-${OS_VERSION}"
if [ "$TEST_IMAGE" = 1 ]; then
  IMG_NAME="${IMG_NAME}-test"
fi
RAW_OUT="$OUT/images/${IMG_NAME}.img"
ISO_OUT="$OUT/images/${IMG_NAME}.iso"
cp "$RAW" "$RAW_OUT"
python3 "$ROOT/scripts/gpt.py" raw2iso "$RAW_OUT" "$ISO_OUT" >"$LOGS/raw2iso.log"
sha256sum "$RAW_OUT" "$ISO_OUT" >"$OUT/images/${IMG_NAME}.sha256"

for f in incus.raw debug.raw gpu-support.raw base.manifest gpu-support.manifest; do
  if [ -f "$SRC/mkosi.output/$f" ]; then
    cp "$SRC/mkosi.output/$f" "$OUT/artifacts/${IMG_NAME}-$f"
  fi
done

echo "== done"
echo "USB image: $RAW_OUT"
echo "ISO image: $ISO_OUT"
ls -lh "$RAW_OUT" "$ISO_OUT"
