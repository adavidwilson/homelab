#!/usr/bin/env python3
"""Bootstrap Jellyfin and refresh its library from inside the guest."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "http://127.0.0.1:8096"
PASSWORD_FILE = Path("/etc/jellyfin-admin-password")
USER_FILE = Path("/etc/jellyfin-admin-user")
CLIENT = (
    'MediaBrowser Client="homelab", Device="jellyfin-admin", '
    'DeviceId="homelab-jellyfin-admin", Version="12.4.0"'
)


def api(method, path, *, body=None, token=None, timeout=30):
    headers = {"Content-Type": "application/json", "Authorization": CLIENT}
    if token:
        headers["Authorization"] = f'{CLIENT}, Token="{token}"'
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        BASE_URL + path, data=data, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{method} {path}: HTTP {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {path}: {exc.reason}") from exc


def get_json(path, *, token=None):
    status, raw = api("GET", path, token=token)
    if status != 200:
        raise RuntimeError(f"GET {path}: HTTP {status}")
    return json.loads(raw)


def wait_for_server(timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, raw = api("GET", "/health")
            if status == 200 and "Healthy" in raw:
                return get_json("/System/Info/Public")
        except (RuntimeError, json.JSONDecodeError):
            pass
        time.sleep(1)
    raise RuntimeError("Jellyfin did not become ready on 127.0.0.1:8096")


def authenticate(username, password):
    last_error = None
    for attempt in range(10):
        try:
            status, raw = api(
                "POST",
                "/Users/AuthenticateByName",
                body={"Username": username, "Pw": password},
            )
            if status == 200:
                return json.loads(raw)["AccessToken"]
        except (RuntimeError, KeyError, json.JSONDecodeError) as exc:
            last_error = exc
        if attempt < 9:
            time.sleep(1)
    raise RuntimeError(f"could not authenticate Jellyfin user {username}: {last_error}")


def qsv_settings(qsv_device):
    return {
        "AllowAv1Encoding": False,
        "AllowHevcEncoding": True,
        "EnableDecodingColorDepth10Hevc": True,
        "EnableDecodingColorDepth10HevcRext": False,
        "EnableDecodingColorDepth10Vp9": True,
        "EnableDecodingColorDepth12HevcRext": False,
        "EnableHardwareEncoding": True,
        "EnableIntelLowPowerH264HwEncoder": True,
        "EnableIntelLowPowerHevcHwEncoder": True,
        "EnableTonemapping": False,
        "EnableVppTonemapping": False,
        "HardwareAccelerationType": "qsv",
        "HardwareDecodingCodecs": [
            "h264",
            "hevc",
            "mpeg2video",
            "vc1",
            "vp8",
            "vp9",
            "av1",
        ],
        "QsvDevice": qsv_device,
        "VaapiDevice": qsv_device,
    }


def ensure_libraries(token, media_root):
    libraries = get_json("/Library/VirtualFolders", token=token)
    changed = False
    for name, collection_type, subdir in (
        ("Movies", "movies", "movies"),
        ("TV Shows", "tvshows", "tv"),
    ):
        exists = any(
            library.get("Name") == name
            and library.get("CollectionType") == collection_type
            for library in libraries
        )
        if exists:
            continue
        query = urllib.parse.urlencode(
            {
                "name": name,
                "collectionType": collection_type,
                "paths": str(Path(media_root) / subdir),
                "refreshLibrary": "true",
            }
        )
        status, _ = api("POST", f"/Library/VirtualFolders?{query}", token=token)
        if status not in (200, 204):
            raise RuntimeError(f"library {name}: HTTP {status}")
        changed = True
    return changed


def bootstrap(args):
    password = PASSWORD_FILE.read_text().strip()
    if not password:
        raise RuntimeError(f"{PASSWORD_FILE} is empty")
    info = wait_for_server()
    changed = False
    completed = info.get("StartupWizardCompleted", info.get("startupWizardCompleted"))
    if not completed:
        status, _ = api(
            "POST",
            "/Startup/Configuration",
            body={
                "ServerName": "Atlas",
                "UICulture": "en-US",
                "MetadataCountryCode": "US",
                "PreferredMetadataLanguage": "en",
            },
        )
        if status not in (200, 204):
            raise RuntimeError(f"startup configuration: HTTP {status}")
        # Fetching the initial user initializes it; POST returns 404 until then.
        for attempt in range(10):
            try:
                get_json("/Startup/User")
                break
            except RuntimeError:
                if attempt == 9:
                    raise
                time.sleep(1)
        status, _ = api(
            "POST",
            "/Startup/User",
            body={"Name": args.admin_user, "Password": password},
        )
        if status not in (200, 204):
            raise RuntimeError(f"startup user: HTTP {status}")
        api("POST", "/Startup/Complete")
        changed = True
        time.sleep(1)

    token = authenticate(args.admin_user, password)

    encoding = get_json("/System/Configuration/encoding", token=token)
    if args.qsv_device:
        desired = qsv_settings(args.qsv_device)
    else:
        desired = {"HardwareAccelerationType": "none"}
    if any(encoding.get(key) != value for key, value in desired.items()):
        encoding.update(desired)
        status, _ = api(
            "POST", "/System/Configuration/encoding", body=encoding, token=token
        )
        if status not in (200, 204):
            raise RuntimeError(f"encoding update: HTTP {status}")
        changed = True

    if ensure_libraries(token, args.media_root):
        changed = True
    print("changed" if changed else "ok")


def refresh(_args):
    username = USER_FILE.read_text().strip()
    password = PASSWORD_FILE.read_text().strip()
    token = authenticate(username, password)
    status, _ = api("POST", "/Library/Refresh", token=token)
    if status not in (200, 204):
        raise RuntimeError(f"library refresh: HTTP {status}")
    print("ok")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    bootstrap_parser = subparsers.add_parser("bootstrap")
    bootstrap_parser.add_argument("--admin-user", required=True)
    bootstrap_parser.add_argument("--media-root", required=True)
    bootstrap_parser.add_argument("--qsv-device")
    bootstrap_parser.add_argument("--disable-qsv", action="store_true")
    bootstrap_parser.set_defaults(func=bootstrap)

    refresh_parser = subparsers.add_parser("refresh")
    refresh_parser.set_defaults(func=refresh)

    args = parser.parse_args()
    if args.command == "bootstrap" and args.disable_qsv:
        args.qsv_device = None
    try:
        args.func(args)
    except RuntimeError as exc:
        print(f"jellyfin-admin: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
