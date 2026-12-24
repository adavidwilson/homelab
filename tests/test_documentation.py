#!/usr/bin/env python3
"""Documentation consistency checks (links and repo paths)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IGNORED_PARTS = {"out", "keys", "secrets"}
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
