#!/usr/bin/env python3
"""Validate required secrets/keys/site.env presence, format and permissions.

Never prints secret values; only masks status and gives exact remediation.
"""

from __future__ import annotations

import argparse
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from common import repo_root

PLACEHOLDER_WORDS = ("dummy", "placeholder", "changeme", "example", "replace")
REQUIRED_SITE_KEYS = [
    "SITE_HOSTNAME",
    "SITE_TIMEZONE",
    "LAB_DOMAIN",
    "UPDATE_SERVER_URL",
    "UPDATE_CHANNEL",
    "CADDY_ACME_MODE",
    "CADDY_ACME_EMAIL",
    "ENABLE_HERMES",
]


@dataclass
class Result:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    optional: bool = False


class Checker:
    def __init__(self, root: Path):
        self.root = root
        self.results: list[Result] = []

    def add(
        self,
        name: str,
        ok: bool,
        detail: str,
        fix: str = "",
        optional: bool = False,
    ) -> None:
        self.results.append(Result(name, ok, detail, fix, optional))

    def check_git_ignored(self) -> None:
        gitignore = self.root / ".gitignore"
        if not gitignore.is_file():
            self.add(".gitignore", False, "missing .gitignore", "restore .gitignore")
            return
        text = gitignore.read_text()
        required = ["secrets/", "keys/", "site.env", "out/"]
        missing = [item for item in required if item not in text.splitlines()]
        self.add(
            ".gitignore protections",
            not missing,
            "secrets/, keys/, site.env and out/ are ignored"
            if not missing
            else f"missing ignore entries: {', '.join(missing)}",
            "" if not missing else "add the missing entries to .gitignore",
        )
        if (self.root / ".git").exists():
            import subprocess

            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.root),
                    "ls-files",
                    "--",
                    "secrets",
                    "keys",
                    "site.env",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            tracked = proc.stdout.strip()
            self.add(
                "git tracking",
                not tracked,
                "no secret paths are tracked by git"
                if not tracked
                else f"secret paths are tracked by git: {tracked.splitlines()[:5]}",
                ""
                if not tracked
                else "git rm --cached <tracked secret path> and rotate the secret",
            )

    def _dir_perms(self, relative: str, required: bool = False) -> None:
        path = self.root / relative
        if not path.is_dir():
            if required:
                self.add(
                    f"{relative}/",
                    False,
                    "directory missing",
                    f"mkdir -p {relative} && chmod 700 {relative}",
                )
            return
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            self.add(
                f"{relative}/ permissions",
                False,
                f"mode {mode:04o} is accessible by group/other",
                f"chmod 700 {relative}",
            )
        else:
            self.add(f"{relative}/ permissions", True, f"mode {mode:04o}")

    def _secret_file(self, name: str, *, fix_hint: str) -> str | None:
        path = self.root / "secrets" / name
        label = f"secrets/{name}"
        if not path.is_file():
            self.add(
                label,
                False,
                "missing",
                f"mkdir -p secrets && chmod 700 secrets\nprintf '%s\\n' '<value>' > secrets/{name} && chmod 600 secrets/{name}\n({fix_hint})",
            )
            return None
        mode = stat.S_IMODE(path.stat().st_mode)
        value = path.read_text(errors="replace").strip()
        if mode & 0o077:
            self.add(
                f"{label} permissions",
                False,
                f"mode {mode:04o} is accessible by group/other",
                f"chmod 600 secrets/{name}",
            )
        if not value:
            self.add(
                label, False, "empty", f"write the value to secrets/{name} (chmod 600)"
            )
            return None
        return value

    def _placeholder(self, value: str) -> str | None:
        lower = value.lower()
        for word in PLACEHOLDER_WORDS:
            if word in lower:
                return word
        return None

    def check_secrets(self) -> None:
        self._dir_perms("secrets", required=True)
        ssid = self._secret_file(
            "wifi-ssid",
            fix_hint="paste the Wi-Fi SSID; see docs/provisioning.md",
        )
        if ssid is not None:
            word = self._placeholder(ssid)
            if word:
                self.add(
                    "secrets/wifi-ssid value",
                    False,
                    f"looks like a placeholder (contains {word!r})",
                    "replace secrets/wifi-ssid with the real SSID",
                )
            elif not (1 <= len(ssid.encode()) <= 32):
                self.add(
                    "secrets/wifi-ssid value",
                    False,
                    f"length {len(ssid.encode())} bytes is outside 1..32",
                    "write a 1-32 byte SSID to secrets/wifi-ssid",
                )
            else:
                self.add("secrets/wifi-ssid value", True, "present (non-placeholder)")

        psk = self._secret_file(
            "wifi-password",
            fix_hint="paste the WPA2/WPA3 passphrase (8-63 chars, or 64 hex)",
        )
        if psk is not None:
            word = self._placeholder(psk)
            is_hex64 = bool(re.fullmatch(r"[0-9a-fA-F]{64}", psk))
            if word:
                self.add(
                    "secrets/wifi-password value",
                    False,
                    f"looks like a placeholder (contains {word!r})",
                    "replace secrets/wifi-password with the real passphrase",
                )
            elif not (is_hex64 or 8 <= len(psk) <= 63):
                self.add(
                    "secrets/wifi-password value",
                    False,
                    f"length {len(psk)} is not 8..63 chars (or 64 hex)",
                    "write a valid WPA passphrase to secrets/wifi-password",
                )
            else:
                self.add("secrets/wifi-password value", True, "present (valid length)")

        key = self._secret_file(
            "tailscale-authkey",
            fix_hint="paste a Tailscale auth key (tskey-...)",
        )
        if key is not None:
            word = self._placeholder(key)
            if word:
                self.add(
                    "secrets/tailscale-authkey value",
                    False,
                    f"looks like a placeholder (contains {word!r})",
                    "replace secrets/tailscale-authkey with a real Tailscale auth key",
                )
            elif not key.startswith("tskey-"):
                self.add(
                    "secrets/tailscale-authkey value",
                    False,
                    "does not start with 'tskey-'",
                    "write a Tailscale auth key (tskey-auth-.../tskey-client-...) to secrets/tailscale-authkey",
                )
            else:
                self.add(
                    "secrets/tailscale-authkey value", True, "present (tskey- prefix)"
                )

        token = self._secret_file(
            "desec-token",
            fix_hint="paste the deSEC API token used by Caddy DNS-01",
        )
        if token is not None:
            word = self._placeholder(token)
            if word:
                self.add(
                    "secrets/desec-token value",
                    False,
                    f"looks like a placeholder (contains {word!r})",
                    "replace secrets/desec-token with the real deSEC token",
                )
            elif any(c.isspace() for c in token):
                self.add(
                    "secrets/desec-token value",
                    False,
                    "contains whitespace",
                    "write the token as a single line in secrets/desec-token",
                )
            else:
                self.add("secrets/desec-token value", True, "present (non-placeholder)")

    def check_site_env(self) -> None:
        path = self.root / "site.env"
        if not path.is_file():
            self.add(
                "site.env",
                False,
                "missing",
                "cp site.env.example site.env && chmod 644 site.env  # then edit hostname, domain, URLs, ACME settings",
            )
            return
        env: dict[str, str] = {}
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
        missing = [k for k in REQUIRED_SITE_KEYS if not env.get(k)]
        if missing:
            self.add(
                "site.env keys",
                False,
                "missing/empty keys: " + ", ".join(missing),
                "copy site.env.example to site.env and fill in every required key",
            )
        else:
            self.add("site.env keys", True, "all required keys present")

        problems: list[str] = []
        domain = env.get("LAB_DOMAIN", "")
        if (
            "example" in domain.lower()
            or "example" in env.get("CADDY_ACME_EMAIL", "").lower()
        ):
            problems.append("LAB_DOMAIN/CADDY_ACME_EMAIL still use example domains")
        if env.get("CADDY_ACME_MODE") not in ("staging", "production"):
            problems.append("CADDY_ACME_MODE must be staging or production")
        if env.get("UPDATE_SERVER_URL") and not re.match(
            r"^https?://", env["UPDATE_SERVER_URL"]
        ):
            problems.append("UPDATE_SERVER_URL must start with http:// or https://")
        if env.get("ENABLE_HERMES") not in ("true", "false"):
            problems.append("ENABLE_HERMES must be true or false")
        tz = env.get("SITE_TIMEZONE", "")
        if tz:
            try:
                ZoneInfo(tz)
            except (ZoneInfoNotFoundError, ValueError):
                problems.append(f"SITE_TIMEZONE {tz!r} is not a known IANA timezone")
        if problems:
            self.add(
                "site.env values",
                False,
                "; ".join(problems),
                "edit site.env (see site.env.example and docs/provisioning.md)",
            )
        else:
            self.add(
                "site.env values",
                True,
                "hostname/timezone/domain/ACME/update settings look valid",
            )

    def check_keys(self) -> None:
        self._dir_perms("keys", required=True)
        admin_key = self.root / "keys" / "admin-client.key"
        admin_crt = self.root / "keys" / "admin-client.crt"
        if not admin_key.is_file() or not admin_crt.is_file():
            self.add(
                "keys/admin-client.{key,crt}",
                False,
                "missing operator client certificate pair",
                "bin/mise run secrets:admin-cert",
            )
        else:
            mode = stat.S_IMODE(admin_key.stat().st_mode)
            if mode & 0o077:
                self.add(
                    "keys/admin-client.key permissions",
                    False,
                    f"mode {mode:04o} is accessible by group/other",
                    "chmod 600 keys/admin-client.key",
                )
            cert_ok = admin_crt.read_text(errors="replace").startswith(
                "-----BEGIN CERTIFICATE-----"
            )
            key_ok = (
                admin_key.read_text(errors="replace").lstrip().startswith("-----BEGIN")
            )
            self.add(
                "keys/admin-client.{key,crt}",
                cert_ok and key_ok,
                "present (PEM certificate + private key)"
                if cert_ok and key_ok
                else "file content is not PEM as expected",
                ""
                if cert_ok and key_ok
                else "regenerate with bin/mise run secrets:admin-cert",
            )

        for rel, label, fix in [
            (
                "keys/update-ca.crt",
                "keys/update-ca.crt",
                "run `bin/mise run build:image` once to generate the personal signing chain (keys/incusos/, update-ca.crt, mkosi.crt)",
            ),
            (
                "keys/mkosi.crt",
                "keys/mkosi.crt",
                "run `bin/mise run build:image` once to generate/restore keys/mkosi.crt",
            ),
        ]:
            path = self.root / rel
            if not path.is_file():
                self.add(label, False, "missing", fix)
            else:
                text = path.read_text(errors="replace")
                ok = "-----BEGIN CERTIFICATE-----" in text
                self.add(
                    label,
                    ok,
                    "present (PEM)" if ok else "not a PEM certificate",
                    "" if ok else fix,
                )

        incusos = self.root / "keys" / "incusos"
        if not incusos.is_dir():
            self.add(
                "keys/incusos/",
                False,
                "missing personal signing/update key chain",
                "run `bin/mise run build:image` once (first build generates keys/incusos/); back it up encrypted offline",
            )
        else:
            mode = stat.S_IMODE(incusos.stat().st_mode)
            perms_ok = not (mode & 0o077)
            self.add(
                "keys/incusos/",
                perms_ok,
                f"present (mode {mode:04o})"
                if perms_ok
                else f"mode {mode:04o} is accessible by group/other",
                ""
                if perms_ok
                else "chmod -R go-rwx keys/incusos && chmod 700 keys/incusos",
            )

    def run(self) -> list[Result]:
        self.check_git_ignored()
        self.check_secrets()
        self.check_site_env()
        self.check_keys()
        return self.results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate secrets/keys/site.env presence, format and permissions (never prints secret values)"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON results")
    parser.parse_args(argv)

    root = repo_root()
    checker = Checker(root)
    results = checker.run()
    failures = [r for r in results if not r.ok and not r.optional]
    warnings = [r for r in results if not r.ok and r.optional]

    if argv and "--json" in argv:
        import json

        print(
            json.dumps(
                [
                    {
                        "name": r.name,
                        "ok": r.ok,
                        "detail": r.detail,
                        "fix": r.fix,
                        "optional": r.optional,
                    }
                    for r in results
                ],
                indent=2,
            )
        )
    else:
        print(
            "secrets:check — required secrets, keys and site.env (values are never printed)"
        )
        for r in results:
            mark = "OK  " if r.ok else ("WARN" if r.optional else "FAIL")
            print(f"  [{mark}] {r.name}: {r.detail}")
            if not r.ok and r.fix:
                for line in r.fix.splitlines():
                    print(f"         -> {line}")
        print(
            f"\nSummary: {sum(1 for r in results if r.ok)} ok, "
            f"{len(failures)} failed, {len(warnings)} warnings"
        )
        if failures:
            print(
                "Missing files are expected on a fresh clone; follow the `->` fix lines above. "
                "See docs/dev-environment.md for the secret file list."
            )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
