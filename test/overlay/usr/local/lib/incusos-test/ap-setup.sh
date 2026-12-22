#!/bin/bash
# TEST-ONLY: simulate a Wi-Fi access point inside the test VM with mac80211_hwsim.
# Loads two virtual radios, moves one (and QEMU's test uplink NIC) into an "aptest"
# network namespace, then runs hostapd + dnsmasq there. The root namespace sees
# only the station radio, so IncusOS behaves exactly like on a Wi-Fi-only host.
set -euo pipefail

SEED_DEV=/dev/disk/by-partlabel/seed-data
RUN=/run/incusos-test
mkdir -p "$RUN"
exec > >(tee "$RUN/ap.log" 2>&1) 2>&1
echo "ap-setup start $(date -u +%H:%M:%S)"

# Wait briefly for udev to publish the seed partition symlink.
for _ in $(seq 1 50); do
  [ -e "$SEED_DEV" ] && break
  sleep 0.1
done
if [ ! -e "$SEED_DEV" ]; then
  echo "seed partition $SEED_DEV not found"
  exit 0
fi

# Test Wi-Fi seeds have no wifi.yaml after first-boot credential scrubbing, so use
# the dedicated wifi_test marker in probe.yaml to decide whether to bring up the AP.
if ! tar -xOf "$SEED_DEV" probe.yaml 2>/dev/null | grep -q '^wifi_test: *true'; then
  echo "not a Wi-Fi test seed; test AP not started"
  exit 0
fi

SSID="incusos-test"
PSK="incusos-test-psk"
AP_SAE=0
if tar -xOf "$SEED_DEV" probe.yaml 2>/dev/null | grep -q '^ap_sae: *true'; then
  AP_SAE=1
fi

modprobe mac80211_hwsim radios=2
for _ in $(seq 1 50); do
  [ -d /sys/class/net/wlan0 ] && [ -d /sys/class/net/wlan1 ] && break
  sleep 0.1
done
if [ ! -d /sys/class/net/wlan1 ]; then
  echo "hwsim radios did not appear"
  exit 1
fi

ip netns add aptest

# Move the second radio (phy1) into the AP namespace; root keeps wlan0 only.
iw phy phy1 set netns name aptest

# Move QEMU's secondary test uplink NIC into the AP namespace to provide NAT/internet.
UPLINK_MAC="52:54:00:aa:bb:cc"
UPLINK=""
for dev in /sys/class/net/*; do
  name=$(basename "$dev")
  [ "$name" = "lo" ] && continue
  addr=$(cat "$dev/address" 2>/dev/null || true)
  if [ "$addr" = "$UPLINK_MAC" ]; then
    UPLINK="$name"
    break
  fi
done

# Pick the wireless device inside the namespace (there is also the uplink NIC there).
APIF=$(ip netns exec aptest iw dev 2>/dev/null | awk '/Interface /{print $2; exit}')
if [ -z "$APIF" ]; then
  echo "could not determine AP interface name in netns; iw dev output:"
  ip netns exec aptest iw dev 2>&1 || true
  exit 1
fi
echo "AP interface: $APIF uplink: ${UPLINK:-none}"

if [ -n "$UPLINK" ]; then
  ip link set dev "$UPLINK" netns aptest
  ip netns exec aptest ip link set dev "$UPLINK" name uplink
  ip netns exec aptest ip addr add 10.0.2.15/24 dev uplink
  ip netns exec aptest ip link set dev uplink up
  ip netns exec aptest ip route add default via 10.0.2.2
  ip netns exec aptest sysctl -qw net.ipv4.ip_forward=1
  ip netns exec aptest nft add table ip testnat
  ip netns exec aptest nft 'add chain ip testnat post { type nat hook postrouting priority 100 ; }'
  ip netns exec aptest nft add rule ip testnat post oifname uplink masquerade
fi

cat >"$RUN/hostapd.conf" <<EOF
interface=$APIF
driver=nl80211
ctrl_interface=$RUN/hostapd
ssid=$SSID
hw_mode=g
channel=6
country_code=US
wpa=2
rsn_pairwise=CCMP
EOF

if [ "$AP_SAE" = "1" ]; then
  cat >>"$RUN/hostapd.conf" <<EOF
wpa_key_mgmt=SAE
ieee80211w=2
sae_password=$PSK
EOF
else
  cat >>"$RUN/hostapd.conf" <<EOF
wpa_key_mgmt=WPA-PSK
ieee80211w=0
wpa_passphrase=$PSK
EOF
fi

mkdir -p "$RUN/hostapd"
ip netns exec aptest hostapd -B -P "$RUN/hostapd.pid" "$RUN/hostapd.conf"
sleep 1
echo "hostapd pid: $(cat "$RUN/hostapd.pid" 2>/dev/null || echo none)"
ip netns exec aptest ip addr add 192.168.50.1/24 dev "$APIF" || true
ip netns exec aptest ip link set dev "$APIF" up

cat >"$RUN/dnsmasq.conf" <<EOF
interface=$APIF
bind-interfaces
except-interface=lo
dhcp-range=192.168.50.100,192.168.50.200,255.255.255.0,1h
dhcp-option=option:router,192.168.50.1
dhcp-option=option:dns-server,192.168.50.1
dhcp-authoritative
# dnsmasq-base doesn't create a dnsmasq system user; run as root inside the isolated netns.
user=root
dhcp-leasefile=$RUN/dnsmasq.leases
no-resolv
server=10.0.2.3
EOF

ip netns exec aptest dnsmasq --conf-file="$RUN/dnsmasq.conf" --pid-file="$RUN/dnsmasq.pid"
echo "test AP started on $APIF (ssid=$SSID, sae=$AP_SAE, uplink=${UPLINK:-none})"

# TEST-ONLY: when the bootstrap test seed requests it, simulate tailnet ingress
# with a veth named _tailscale0 (the real IncusOS tailscaled tun name) so QEMU
# hostfwd traffic arrives on the same interface name the real Tailscale tunnel uses.
if tar -xOf "$SEED_DEV" probe.yaml 2>/dev/null | grep -q '^tailnet_test: *true'; then
  ip link add _tailscale0 type veth peer name tlpeer
  ip link set tlpeer netns aptest
  ip link set dev _tailscale0 up
  ip addr add 100.64.0.1/30 dev _tailscale0
  ip route add 10.0.2.0/24 via 100.64.0.2 dev _tailscale0
  ip netns exec aptest ip link set tlpeer name tltest0
  ip netns exec aptest ip link set dev tltest0 up
  ip netns exec aptest ip addr add 100.64.0.2/30 dev tltest0
  ip netns exec aptest nft add table ip tlnat
  ip netns exec aptest nft 'add chain ip tlnat prerouting { type nat hook prerouting priority -100 ; }'
  ip netns exec aptest nft add rule ip tlnat prerouting iifname uplink tcp dport 8443 dnat to 100.64.0.1:8443
  echo "test-only simulated tailnet ready (_tailscale0 -> 100.64.0.1)"
fi
