#!/usr/bin/env python3
"""Documentation consistency checks (links, catalog tables, repo paths)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MARKDOWN_FILES = [
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    ROOT / "docs" / "architecture.md",
    ROOT / "docs" / "build.md",
    ROOT / "docs" / "development.md",
    ROOT / "docs" / "hardware.md",
    ROOT / "docs" / "history.md",
    ROOT / "docs" / "operations.md",
    ROOT / "docs" / "provisioning.md",
    ROOT / "docs" / "security.md",
    ROOT / "docs" / "tasks.md",
    ROOT / "docs" / "testing.md",
    ROOT / "docs" / "troubleshooting.md",
    ROOT / "docs" / "updates.md",
    ROOT / "mgmt" / "README.md",
    ROOT / "patches" / "README.md",
]
REMOVED_DOCS = (
    "FINAL_REPORT.md",
    "guests.md",
    "network.md",
    "bootstrap.md",
    "commands.md",
    "dev-environment.md",
)
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _strip_fenced_code(text: str) -> list[str]:
    lines = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(line)
    return lines


class DocumentationTests(unittest.TestCase):
    def test_internal_markdown_links_resolve(self):
        problems = []
        for path in MARKDOWN_FILES:
            text = path.read_text()
            for line in _strip_fenced_code(text):
                for match in LINK_RE.finditer(line):
                    target = match.group(1).strip()
                    if not target or target.startswith(("#", "mailto:")):
                        continue
                    if SCHEME_RE.match(target):
                        continue
                    rel = target.split("#", 1)[0].split("?", 1)[0]
                    if not rel:
                        continue
                    resolved = (path.parent / rel).resolve()
                    if not resolved.exists():
                        problems.append(
                            f"{path.relative_to(ROOT)}: broken link {target!r}"
                        )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_removed_docs_are_not_linked(self):
        problems = []
        for path in MARKDOWN_FILES:
            for line in _strip_fenced_code(path.read_text()):
                for removed in REMOVED_DOCS:
                    if re.search(r"\]\([^)]*" + re.escape(removed) + r"\)", line):
                        problems.append(
                            f"{path.relative_to(ROOT)}: links removed {removed}"
                        )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_architecture_guest_table_matches_catalog(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        expected = {}
        for name, guest in cfg["guests"].items():
            kind = "VM" if guest.get("type") == "virtual-machine" else "LXC container"
            memory = str(guest["memory"]).replace("GiB", " GiB").replace("MiB", " MiB")
            resources = f"{guest['cpu']} CPU / {memory} / {str(guest['disk']).replace('GiB', ' GiB').replace('MiB', ' MiB')}"
            expected[name] = (str(guest["ipv4"]), kind, resources)
        rows = {}
        row_re = re.compile(
            r"^\| `([^`]+)` \| `([0-9.]+)` \| (LXC container|VM) \| ([^|]+?) \|"
        )
        for line in (ROOT / "docs" / "architecture.md").read_text().splitlines():
            m = row_re.match(line)
            if m:
                rows[m.group(1)] = (m.group(2), m.group(3), m.group(4).strip())
        self.assertEqual(rows, expected)
        self.assertEqual(set(rows), set(cfg["guests"]))

        readme = (ROOT / "README.md").read_text()
        for name, (ipv4, _, _) in expected.items():
            self.assertTrue(
                any(name in line and ipv4 in line for line in readme.splitlines()),
                f"README topology missing {name} {ipv4}",
            )

    def test_http_services_and_dns_records_are_documented(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        architecture = (ROOT / "docs" / "architecture.md").read_text()
        for svc in cfg["http_services"]:
            self.assertIn(f"`{svc['host']}`", architecture)
        for rec in cfg["dns_records"]:
            self.assertIn(f"`{rec['name']}`", architecture)

    def test_backticked_repo_paths_exist(self):
        prefixes = (
            "scripts/",
            "docs/",
            "ansible/",
            "tofu/",
            "patches/",
            "mgmt/",
            "seed/",
            "applications/",
            "env/",
            "tests/",
            "config/",
            "test/",
        )
        skip_tokens = {
            "docs/*.md",
            "scripts/*.sh",
            "scripts/dev/",
            "env/toolchain/",
            "seed/templates/",
            "test/overlay/",
            "scripts/test_*.py",
            "ansible/playbooks/site.yml",
            "mgmt/files/",
        }
        upstream_paths = {
            "scripts/inject-secure-boot-vars.sh",
            "scripts/inject-random-seed.sh",
            "scripts/test/generate-test-certificates.sh",
            "scripts/test/generate-secure-boot-vars.sh",
            "scripts/test/switch-secure-boot-signing-key.sh",
        }
        problems = []
        for path in MARKDOWN_FILES:
            for line in _strip_fenced_code(path.read_text()):
                for token in INLINE_CODE_RE.findall(line):
                    token = token.strip()
                    if token in skip_tokens or token in upstream_paths:
                        continue
                    if not token.startswith(prefixes):
                        continue
                    if any(ch in token for ch in "*<>|{},[]= "):
                        continue
                    token = token.rstrip(".,;:)")
                    if (ROOT / token).exists() or list(ROOT.glob(token + "*")):
                        continue
                    problems.append(f"{path.relative_to(ROOT)}: missing path {token!r}")
        self.assertEqual(problems, [], "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
