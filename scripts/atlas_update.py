#!/usr/bin/env python3
"""Stage, apply and verify Atlas IncusOS updates from the operator checkout.

Like the dr:* tasks this builds an isolated Incus client config from
keys/admin-client.{crt,key} and the host's pinned TLS certificate, then drives
the host IncusOS API and the update-server guest through the `atlas` remote.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dr

MIRROR_DEFAULT = ROOT / "out" / "update-mirror"
MIRROR_PATH = "/srv/update-mirror/os"
UPDATE_SERVER = "atlas:update-server"
MGMT = "atlas:mgmt"
VERSION_RE = re.compile(r"^\d{12}$")
REQUIRED_USR_TYPES = (
    "update-usr",
    "update-usr-verity",
    "update-usr-verity-signature",
)
ETHERNET_INTERFACE = {
    "name": "ethernet",
    "hwaddr": "auto",
    "addresses": ["dhcp4"],
    "route_metric": 100,
    "required_for_online": "no",
    "firewall_rules": [
        {
            "action": "accept",
            "source": "192.168.0.0/16",
            "protocol": "tcp",
            "port": 8443,
        },
        {"action": "accept", "source": "10.0.0.0/8", "protocol": "tcp", "port": 8443},
        {
            "action": "accept",
            "source": "172.16.0.0/12",
            "protocol": "tcp",
            "port": 8443,
        },
        {"action": "drop"},
    ],
}
WIFI_ROUTE_METRIC = 600
JELLYFIN_LAN_RULE = {
    "action": "accept",
    "source": "192.168.1.0/24",
    "protocol": "tcp",
    "port": 443,
}


class UpdateError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(msg, flush=True)


def require_host(args: argparse.Namespace) -> str:
    host = args.host or os.environ.get("ATLAS_HOST")
    if not host:
        raise UpdateError(
            "--host is required (Atlas tailnet IP or hostname, or ATLAS_HOST)"
        )
    return host


def host_context(args: argparse.Namespace):
    try:
        return dr.host_context(require_host(args))
    except dr.DrError as exc:
        raise UpdateError(str(exc)) from exc


def api(ctx, method: str, path: str, body=None, timeout: float = 120) -> dict:
    # dr.host_context pins the host's self-signed certificate as the trust anchor;
    # it has no SAN for arbitrary tailnet IPs, so verify the pinned CA only.
    context = ssl.create_default_context(cafile=str(ctx.host_cert))
    context.check_hostname = False
    context.load_cert_chain(str(ctx.conf / "client.crt"), str(ctx.conf / "client.key"))
    conn = http.client.HTTPSConnection(
        str(ctx.host), int(ctx.port), context=context, timeout=timeout
    )
    payload = None
    headers = {}
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"{method} {path}: {exc}") from exc
    finally:
        conn.close()
    if response.status >= 400:
        detail = raw.decode(errors="replace")[:400]
        raise UpdateError(f"{method} {path}: HTTP {response.status}: {detail}")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UpdateError(f"{method} {path}: invalid JSON response") from exc


def api_metadata(
    ctx, path: str, method: str = "GET", body=None, timeout: float = 120
) -> dict:
    return api(ctx, method, path, body=body, timeout=timeout).get("metadata") or {}


def guest_exec(
    ctx, guest: str, *command: str, timeout: float = 120, check: bool = True
):
    return dr.incus(["exec", "-T", guest, "--", *command], timeout=timeout, check=check)


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise UpdateError(f"missing {path}")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise UpdateError(f"invalid JSON in {path}: {exc}") from exc


def latest_local_version(mirror: Path) -> str:
    index = load_json(mirror / "index.json")
    updates = index.get("updates") or []
    for update in updates:
        version = update.get("version")
        if version:
            return str(version)
    raise UpdateError(f"{mirror / 'index.json'} lists no releases")


def validate_local_release(
    mirror: Path, version: str, *, verify_hash: bool = True
) -> dict:
    index = load_json(mirror / "index.json")
    versions = [str(u.get("version")) for u in index.get("updates", [])]
    if version not in versions:
        raise UpdateError(
            f"{version} is not listed in {mirror / 'index.json'} "
            f"(available: {', '.join(versions)})"
        )

    version_dir = mirror / version
    update = load_json(version_dir / "update.json")
    if str(update.get("version")) != version:
        raise UpdateError(
            f"{version_dir / 'update.json'} is for {update.get('version')!r}, not {version}"
        )

    files = update.get("files") or []
    counts = {
        kind: sum(1 for entry in files if entry.get("type") == kind)
        for kind in REQUIRED_USR_TYPES
    }
    bad = {kind: count for kind, count in counts.items() if count != 1}
    if bad:
        raise UpdateError(
            f"{version} has an unexpected OS artifact mix: "
            + ", ".join(f"{kind}={count}" for kind, count in bad.items())
        )

    total = sum(int(entry.get("size", 0)) for entry in files)
    log(
        f"== verifying local release {version}: "
        f"{len(files)} files, {total / (1024**3):.2f} GiB"
    )
    for entry in files:
        path = version_dir / str(entry.get("filename"))
        if not path.is_file():
            raise UpdateError(f"missing local file: {path}")
        if path.stat().st_size != int(entry.get("size", -1)):
            raise UpdateError(
                f"{entry['filename']}: size {path.stat().st_size} != "
                f"{entry.get('size')} in update.json"
            )
        if verify_hash:
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != entry.get("sha256"):
                raise UpdateError(f"{entry['filename']}: sha256 mismatch")
    log("== local release files verified")
    return update


def update_server_host() -> str:
    address = None
    try:
        import yaml

        config = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text()) or {}
        address = ((config.get("guests") or {}).get("update-server") or {}).get("ipv4")
    except Exception:  # noqa: BLE001 - fall back to the documented default
        address = None
    return str(address or "10.10.0.3")


def list_remote_releases(ctx) -> list[str]:
    proc = guest_exec(ctx, UPDATE_SERVER, "ls", "-1", MIRROR_PATH, timeout=60)
    return [
        name.strip()
        for name in proc.stdout.splitlines()
        if name.strip() and VERSION_RE.match(name.strip())
    ]


def remote_file_sizes(ctx) -> dict[str, int]:
    proc = guest_exec(
        ctx,
        UPDATE_SERVER,
        "sh",
        "-c",
        f"cd {MIRROR_PATH} && find . -type f -printf '%P %s\\n'",
        timeout=120,
    )
    sizes: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        name, _, size = line.rpartition(" ")
        if name and size.isdigit():
            sizes[name] = int(size)
    return sizes


def fetch_server_index(ctx) -> dict:
    base = f"http://{update_server_host()}:8080/os"
    proc = guest_exec(ctx, MGMT, "curl", "-fsS", f"{base}/index.json", timeout=60)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UpdateError("invalid update-server index.json fetched from mgmt") from exc


def check_server_release(ctx, version: str) -> None:
    index = fetch_server_index(ctx)
    versions = [str(u.get("version")) for u in index.get("updates", [])]
    if version not in versions:
        raise UpdateError(
            f"update-server index does not list {version} (has: {', '.join(versions)})"
        )
    base = f"http://{update_server_host()}:8080/os"
    proc = guest_exec(
        ctx, MGMT, "curl", "-fsS", f"{base}/{version}/update.json", timeout=60
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UpdateError(f"served {version}/update.json is not valid JSON") from exc
    if str(payload.get("version")) != version:
        raise UpdateError(
            f"served {version}/update.json is for {payload.get('version')!r}"
        )


def stage_release(ctx, mirror: Path, version: str, *, verify_hash: bool = True) -> None:
    validate_local_release(mirror, version, verify_hash=verify_hash)

    local_versions = sorted(
        path.name
        for path in mirror.iterdir()
        if path.is_dir() and VERSION_RE.match(path.name)
    )
    for stale in sorted(set(list_remote_releases(ctx)) - set(local_versions)):
        log(f"== removing old remote release {stale}")
        guest_exec(
            ctx, UPDATE_SERVER, "rm", "-rf", f"{MIRROR_PATH}/{stale}", timeout=600
        )

    files = sorted(path for path in (mirror / version).rglob("*") if path.is_file())
    total = len(files)
    log(f"== pushing {version} ({total} files)")
    for number, path in enumerate(files, start=1):
        rel = path.relative_to(mirror).as_posix()
        size_mib = path.stat().st_size / (1024 * 1024)
        log(f"[{number}/{total}] {rel} ({size_mib:.1f} MiB)")
        dr.incus(
            ["file", "push", "-p", str(path), f"{UPDATE_SERVER}{MIRROR_PATH}/{rel}"],
            timeout=3600,
        )

    root_files = sorted(path for path in mirror.iterdir() if path.is_file())
    for path in root_files:
        log(f"-> {path.name}")
        dr.incus(
            [
                "file",
                "push",
                "-p",
                str(path),
                f"{UPDATE_SERVER}{MIRROR_PATH}/{path.name}",
            ],
            timeout=600,
        )

    log("== verifying remote sizes")
    remote = remote_file_sizes(ctx)
    expected = {
        path.relative_to(mirror).as_posix(): path.stat().st_size
        for path in [*files, *root_files]
    }
    mismatches = [
        f"{rel}: local {size}, remote {remote.get(rel)}"
        for rel, size in expected.items()
        if remote.get(rel) != size
    ]
    if mismatches:
        raise UpdateError(
            "remote mirror does not match local files:\n  " + "\n  ".join(mismatches)
        )

    log("== verifying served update-server release")
    check_server_release(ctx, version)


def cmd_stage(args: argparse.Namespace) -> int:
    mirror = Path(args.mirror).resolve()
    version = args.version or latest_local_version(mirror)
    with host_context(args) as ctx:
        stage_release(ctx, mirror, version, verify_hash=not args.no_hash)
    log(f"== staged {version}")
    return 0


def fetch_health_checks(ctx) -> tuple[dict, str]:
    proc = dr.incus(
        [
            "exec",
            "-T",
            MGMT,
            "--",
            "sh",
            "-c",
            "cd /srv/homelab && /usr/bin/python3 scripts/health_checks.py",
        ],
        timeout=600,
        check=False,
    )
    try:
        return json.loads(proc.stdout), ""
    except json.JSONDecodeError:
        return {}, (proc.stdout or "")[-800:] + (proc.stderr or "")[-400:]


def api_checks(ctx, expected: str | None) -> list[str]:
    failures: list[str] = []
    env = api_metadata(ctx, "/os/1.0").get("environment") or {}
    log(f"os_version: {env.get('os_version')}")
    log(f"os_version_alternate: {env.get('os_version_alternate')}")
    log(f"os_version_next: {env.get('os_version_next')}")
    if expected and env.get("os_version") != expected:
        failures.append(f"os_version is {env.get('os_version')}, expected {expected}")

    state = api_metadata(ctx, "/os/1.0/system/update").get("state") or {}
    log(
        "update: "
        f"os_status={state.get('os_status')} needs_reboot={state.get('needs_reboot')} "
        f"in_progress={state.get('in_progress')} status={state.get('status')}"
    )
    if state.get("needs_reboot"):
        failures.append("update state reports needs_reboot=true")

    app = api_metadata(ctx, "/os/1.0/applications/incus").get("state") or {}
    log(
        "incus application: "
        f"initialized={app.get('initialized')} is_primary={app.get('is_primary')} "
        f"version={app.get('version')}"
    )
    if not app.get("initialized"):
        failures.append("incus application is not initialized")
    return failures


def guest_checks(ctx) -> list[str]:
    proc = dr.incus(["list", "-f", "csv", "-c", "ns"], timeout=120)
    states = {}
    for line in proc.stdout.splitlines():
        fields = line.strip().split(",")
        if len(fields) >= 2 and fields[0]:
            states[fields[0]] = fields[1]
    not_running = {name: state for name, state in states.items() if state != "RUNNING"}
    log(f"guests: {len(states) - len(not_running)}/{len(states)} running")
    if not_running:
        return [
            "guests not running: "
            + ", ".join(
                f"{name}={state}" for name, state in sorted(not_running.items())
            )
        ]
    return []


def run_verify(ctx, expected: str | None = None, wait: float = 0) -> int:
    failures = api_checks(ctx, expected)
    failures += guest_checks(ctx)

    deadline = time.monotonic() + max(wait, 0)
    while True:
        result, detail = fetch_health_checks(ctx)
        bad = {name: value for name, value in result.items() if value != "pass"}
        if result and not bad:
            log(f"health checks: {len(result)} passed")
            break
        if time.monotonic() >= deadline:
            if bad:
                failures.append(
                    "health checks failing: "
                    + ", ".join(
                        f"{name}={value}" for name, value in sorted(bad.items())
                    )
                )
            else:
                failures.append(
                    "health checks did not return results: " + detail.strip()
                )
            log(f"health checks: FAILED ({detail.strip() or bad})")
            break
        log(f"   waiting for health checks ({len(bad) or 'no results'} failing)...")
        time.sleep(10)

    if failures:
        for failure in failures:
            log(f"VERIFY FAILED: {failure}")
        return 1
    log("== verification passed")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    with host_context(args) as ctx:
        return run_verify(ctx, expected=args.version, wait=args.wait)


def cmd_apply(args: argparse.Namespace) -> int:
    with host_context(args) as ctx:
        version = args.version
        if not version:
            index = fetch_server_index(ctx)
            updates = index.get("updates") or []
            if not updates:
                raise UpdateError("update-server index has no releases")
            version = str(updates[0].get("version"))

        env = api_metadata(ctx, "/os/1.0").get("environment") or {}
        current = env.get("os_version")
        log(f"== Atlas running {current}; target {version}")
        if current == version:
            log(f"== already on {version}; verifying")
            return run_verify(ctx, expected=version, wait=0)

        check_server_release(ctx, version)

        log("== triggering full update check")
        try:
            api(
                ctx,
                "POST",
                "/os/1.0/system/update/:check",
                body={},
                timeout=max(60, args.timeout),
            )
        except UpdateError as exc:
            if "HTTP" in str(exc):
                raise
            log(f"   request dropped ({exc}); host is probably rebooting")

        deadline = time.monotonic() + args.timeout
        last = None
        last_state: dict = {}
        while time.monotonic() < deadline:
            time.sleep(args.interval)
            try:
                env = api_metadata(ctx, "/os/1.0", timeout=30).get("environment") or {}
                last_state = (
                    api_metadata(ctx, "/os/1.0/system/update", timeout=30).get("state")
                    or {}
                )
            except UpdateError:
                if last != "api-down":
                    log("   host API unavailable (reboot in progress)")
                    last = "api-down"
                continue
            current = env.get("os_version")
            line = (
                f"os_version={current} os_status={last_state.get('os_status')} "
                f"needs_reboot={last_state.get('needs_reboot')} "
                f"in_progress={last_state.get('in_progress')}"
            )
            if line != last:
                log("   " + line)
                last = line
            if current == version:
                log(f"== Atlas is on {version}")
                if args.no_verify:
                    return 0
                return run_verify(ctx, expected=version, wait=args.settle)

        hint = ""
        if last_state.get("needs_reboot"):
            hint = (
                " (update staged with needs_reboot=true; reboot Atlas, then re-run "
                "update:apply or update:verify)"
            )
        raise UpdateError(
            f"timed out after {args.timeout:.0f}s waiting for {version}; last: {last}{hint}"
        )


def cmd_rollout(args: argparse.Namespace) -> int:
    mirror = Path(args.mirror).resolve()
    args.version = args.version or latest_local_version(mirror)
    if cmd_stage(args) != 0:
        return 1
    return cmd_apply(args)


def transform_network_config(config: dict) -> dict:
    result = json.loads(json.dumps(config))
    interfaces = result.get("interfaces") or []
    found = False
    for iface in interfaces:
        if iface.get("name") == "ethernet":
            iface.clear()
            iface.update(json.loads(json.dumps(ETHERNET_INTERFACE)))
            found = True
        elif iface.get("wireless") is not None:
            iface["route_metric"] = WIFI_ROUTE_METRIC
            rules = [
                rule
                for rule in iface.get("firewall_rules") or []
                if not (
                    rule.get("action") == "accept"
                    and rule.get("protocol") == "tcp"
                    and str(rule.get("port")) in {"8096", "443"}
                )
            ]
            drop_at = next(
                (i for i, rule in enumerate(rules) if rule.get("action") == "drop"),
                len(rules),
            )
            rules.insert(drop_at, dict(JELLYFIN_LAN_RULE))
            iface["firewall_rules"] = rules
    if not found:
        interfaces.append(json.loads(json.dumps(ETHERNET_INTERFACE)))
    result["interfaces"] = interfaces
    return result


def network_summary(config: dict) -> str:
    lines = []
    for iface in config.get("interfaces") or []:
        details = [
            f"hwaddr={iface.get('hwaddr')}",
            f"route_metric={iface.get('route_metric')}",
            f"required_for_online={iface.get('required_for_online')}",
        ]
        if iface.get("wireless") is not None:
            details.append("wireless=yes")
        if iface.get("firewall_rules"):
            details.append(f"firewall_rules={len(iface['firewall_rules'])}")
        lines.append(f"  {iface.get('name')}: " + " ".join(details))
    return "interfaces:\n" + "\n".join(lines)


def cmd_network(args: argparse.Namespace) -> int:
    with host_context(args) as ctx:
        data = api_metadata(ctx, "/os/1.0/system/network")
        config = data.get("config") or {}
        updated = transform_network_config(config)
        if updated == config:
            log("== network config already up to date")
            print(network_summary(config))
            return 0
        log("== planned network configuration")
        print(network_summary(updated))
        if args.dry_run:
            log("== dry run; not applying")
            return 0
        log("== applying network configuration")
        api(ctx, "PUT", "/os/1.0/system/network", body={"config": updated}, timeout=240)
        current = api_metadata(ctx, "/os/1.0/system/network")
        current_config = current.get("config") or {}
        if "ethernet" not in [
            i.get("name") for i in current_config.get("interfaces", [])
        ]:
            raise UpdateError("network config did not persist the ethernet interface")
        print(network_summary(current_config))
        for name, state in sorted(
            ((current.get("state") or {}).get("interfaces") or {}).items()
        ):
            log(
                f"  state {name}: state={state.get('state')} "
                f"addresses={', '.join(state.get('addresses') or []) or '-'}"
            )
        log("== network configuration applied")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_host(p):
        p.add_argument(
            "--host",
            default=None,
            help="Atlas Incus API host (tailnet IP or hostname; default $ATLAS_HOST)",
        )

    stage = sub.add_parser("stage", help="push a published release to update-server")
    add_host(stage)
    stage.add_argument(
        "--version", help="release version (default: newest local mirror)"
    )
    stage.add_argument("--mirror", default=str(MIRROR_DEFAULT))
    stage.add_argument("--no-hash", action="store_true", help="skip local sha256 check")
    stage.set_defaults(func=cmd_stage)

    apply = sub.add_parser("apply", help="trigger the OS update check and wait")
    add_host(apply)
    apply.add_argument("--version", help="expected release (default: newest on server)")
    apply.add_argument(
        "--timeout", type=float, default=900, help="wait timeout seconds"
    )
    apply.add_argument(
        "--interval", type=float, default=10, help="poll interval seconds"
    )
    apply.add_argument(
        "--settle", type=float, default=240, help="health-check settle seconds"
    )
    apply.add_argument("--no-verify", action="store_true")
    apply.set_defaults(func=cmd_apply)

    verify = sub.add_parser("verify", help="check update, guest and health state")
    add_host(verify)
    verify.add_argument("--version", help="expected os_version")
    verify.add_argument(
        "--wait", type=float, default=0, help="retry health checks seconds"
    )
    verify.set_defaults(func=cmd_verify)

    rollout = sub.add_parser("rollout", help="stage then apply a release")
    add_host(rollout)
    rollout.add_argument(
        "--version", help="release version (default: newest local mirror)"
    )
    rollout.add_argument("--mirror", default=str(MIRROR_DEFAULT))
    rollout.add_argument("--no-hash", action="store_true")
    rollout.add_argument("--timeout", type=float, default=900)
    rollout.add_argument("--interval", type=float, default=10)
    rollout.add_argument("--settle", type=float, default=240)
    rollout.add_argument("--no-verify", action="store_true")
    rollout.set_defaults(func=cmd_rollout)

    network = sub.add_parser(
        "network", help="apply the wired recovery interface and route metrics"
    )
    add_host(network)
    network.add_argument("--dry-run", action="store_true")
    network.set_defaults(func=cmd_network)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except UpdateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
