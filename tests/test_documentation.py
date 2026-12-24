#!/usr/bin/env python3
"""Documentation consistency checks (links, catalog tables, repo paths)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
IGNORED_PARTS = {"out", "keys", "secrets"}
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
# Paths referring to files in the pinned upstream IncusOS tree, not this repo.
UPSTREAM_PATHS = {
    "scripts/inject-secure-boot-vars.sh",
    "scripts/inject-random-seed.sh",
    "scripts/test/generate-test-certificates.sh",
    "scripts/test/generate-secure-boot-vars.sh",
    "scripts/test/switch-secure-boot-signing-key.sh",
}


def maintained_markdown_files() -> list[Path]:
    files = []
    for path in ROOT.rglob("*.md"):
        parts = path.relative_to(ROOT).parts
        if any(part.startswith(".") or part in IGNORED_PARTS for part in parts):
            continue
        files.append(path)
    return sorted(files)


MARKDOWN_FILES = maintained_markdown_files()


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
    @staticmethod
    def _heading_slugs(path: Path) -> set[str]:
        """Approximate GitHub heading anchors for simple internal checks."""
        slugs: set[str] = set()
        counts: dict[str, int] = {}
        for line in _strip_fenced_code(path.read_text()):
            match = re.match(r"^#{1,6}\s+(.*?)\s*$", line)
            if not match:
                continue
            heading = re.sub(r"`([^`]*)`", r"\1", match.group(1))
            heading = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading)
            heading = heading.lower()
            heading = re.sub(r"[^\w\s-]", "", heading)
            base = re.sub(r"\s", "-", heading).strip("-")
            slug = base
            while slug in slugs:
                counts[base] = counts.get(base, 0) + 1
                slug = f"{base}-{counts[base]}"
            slugs.add(slug)
        return slugs

    def test_internal_markdown_links_resolve(self):
        problems = []
        slugs_cache: dict[Path, set[str]] = {}
        for path in MARKDOWN_FILES:
            text = path.read_text()
            for line in _strip_fenced_code(text):
                for match in LINK_RE.finditer(line):
                    target = match.group(1).strip()
                    if not target or target.startswith("mailto:"):
                        continue
                    if SCHEME_RE.match(target):
                        continue
                    path_part, _, anchor = target.partition("#")
                    path_part = path_part.split("?", 1)[0]
                    resolved = (
                        (path.parent / path_part).resolve() if path_part else path
                    )
                    if not resolved.exists():
                        problems.append(
                            f"{path.relative_to(ROOT)}: broken link {target!r}"
                        )
                        continue
                    if anchor and resolved.suffix == ".md" and resolved.is_file():
                        slugs = slugs_cache.setdefault(
                            resolved, self._heading_slugs(resolved)
                        )
                        if anchor not in slugs:
                            problems.append(
                                f"{path.relative_to(ROOT)}: missing heading anchor {target!r}"
                            )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_documentation_index_lists_all_docs(self):
        readme = (ROOT / "README.md").read_text()
        for path in sorted((ROOT / "docs").glob("*.md")):
            self.assertIn(
                f"docs/{path.name}", readme, f"README index missing {path.name}"
            )

    def test_removed_docs_are_absent_and_unreferenced(self):
        for name in REMOVED_DOCS:
            self.assertFalse((ROOT / "docs" / name).exists(), f"{name} still exists")
        problems = []
        for path in MARKDOWN_FILES:
            text = path.read_text()
            for name in REMOVED_DOCS:
                if f"docs/{name}" in text or name in text:
                    problems.append(
                        f"{path.relative_to(ROOT)}: references removed {name}"
                    )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_architecture_guest_table_matches_catalog(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        expected = {}
        for name, guest in cfg["guests"].items():
            kind = "VM" if guest.get("type") == "virtual-machine" else "LXC container"
            memory = str(guest["memory"]).replace("GiB", " GiB").replace("MiB", " MiB")
            disk = str(guest["disk"]).replace("GiB", " GiB").replace("MiB", " MiB")
            resources = f"{guest['cpu']} CPU / {memory} / {disk}"
            expected[name] = (str(guest["ipv4"]), kind, resources)
        rows = {}
        row_count = 0
        row_re = re.compile(
            r"^\| `([^`]+)` \| `([0-9.]+)` \| (LXC container|VM) \| ([^|]+?) \|"
        )
        for line in (ROOT / "docs" / "architecture.md").read_text().splitlines():
            m = row_re.match(line)
            if m:
                row_count += 1
                rows[m.group(1)] = (m.group(2), m.group(3), m.group(4).strip())
        self.assertEqual(row_count, len(expected), "duplicate guest table rows")
        self.assertEqual(rows, expected)
        self.assertEqual(set(rows), set(cfg["guests"]))

        readme = (ROOT / "README.md").read_text()
        topology_match = re.search(r"```text\n(.*?)\n```", readme, re.DOTALL)
        self.assertIsNotNone(topology_match, "README topology block missing")
        topology = topology_match.group(1)
        for name, (ipv4, kind, _) in expected.items():
            matches = [
                line for line in topology.splitlines() if name in line and ipv4 in line
            ]
            self.assertTrue(matches, f"README topology missing {name} {ipv4}")
            marker = "VM" if kind == "VM" else "LXC"
            self.assertIn(
                marker, matches[0], f"README topology type mismatch for {name}"
            )

    def test_http_services_and_dns_records_match_catalog(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        architecture = (ROOT / "docs" / "architecture.md").read_text()
        sentence = architecture.split("`config/homelab.yaml` also declares", 1)[1]
        sentence = sentence.split("The table above", 1)[0]
        services_part, records_part = sentence.split("and the private", 1)
        self.assertEqual(
            set(INLINE_CODE_RE.findall(services_part)),
            {str(s["host"]) for s in cfg["http_services"]},
        )
        self.assertEqual(
            set(INLINE_CODE_RE.findall(records_part)),
            {str(r["name"]) for r in cfg["dns_records"]},
        )

    def test_monitoring_guest_is_documented(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        monitoring = cfg["guests"]["monitoring"]
        self.assertEqual(monitoring["ipv4"], "10.10.0.20")
        self.assertEqual(monitoring["type"], "container")
        self.assertEqual(
            (str(monitoring["cpu"]), monitoring["memory"], monitoring["disk"]),
            ("2", "2GiB", "30GiB"),
        )
        for rel in (
            "README.md",
            "docs/architecture.md",
            "docs/operations.md",
            "docs/provisioning.md",
            "docs/security.md",
            "docs/testing.md",
            "docs/troubleshooting.md",
        ):
            self.assertIn("monitoring", (ROOT / rel).read_text(), rel)
        for rel in (
            "README.md",
            "docs/architecture.md",
            "docs/operations.md",
            "docs/testing.md",
            "docs/troubleshooting.md",
        ):
            self.assertIn("10.10.0.20", (ROOT / rel).read_text(), rel)

    def test_current_verification_docs_have_no_stale_counts(self):
        stale = ("27 passed", "27/27", "29 passed", "29/29", "45 health checks")
        for rel in ("README.md", "docs/testing.md"):
            text = (ROOT / rel).read_text()
            for phrase in stale:
                self.assertNotIn(phrase, text, f"{rel} still contains {phrase!r}")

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

        def exists(token: str) -> bool:
            if (ROOT / token).exists():
                return True
            if token.startswith("patches/") and re.fullmatch(
                r"000[0-9]", token.split("/")[1]
            ):
                return bool(
                    list((ROOT / "patches").glob(token.split("/")[1] + "-*.patch"))
                )
            return False

        problems = []
        for path in MARKDOWN_FILES:
            for line in _strip_fenced_code(path.read_text()):
                for token in INLINE_CODE_RE.findall(line):
                    token = token.strip()
                    if token in UPSTREAM_PATHS:
                        continue
                    if not token.startswith(prefixes):
                        continue
                    if any(ch in token for ch in "*<>|{},[]= "):
                        continue
                    token = token.rstrip(".,;:)")
                    if exists(token):
                        continue
                    problems.append(f"{path.relative_to(ROOT)}: missing path {token!r}")
        self.assertEqual(problems, [], "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
