from __future__ import annotations

import json
import re
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_TRACKED_BINARIES = frozenset(
    {
        "app/assets/mediastore_io.jar",
        "docs/assets/pixel-photo-sync-banner.png",
        "docs/assets/pixel-photo-sync-social-preview.png",
    }
)

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".jar",
        ".apk",
        ".ipa",
        ".dylib",
        ".so",
        ".dll",
        ".exe",
        ".bin",
        ".dex",
    }
)

# Constructed via concatenation so this guardrail file itself never stores raw personal literals
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("macos_home_path", re.compile(r"/" + r"Users/")),
    ("linux_home_path", re.compile(r"/" + r"home/")),
    ("private_lan_subnet", re.compile(r"192\.168\." + r"234\.")),
    ("personal_handle_1", re.compile(r"\b" + "oo" + "xx\b", re.IGNORECASE)),
    ("personal_handle_2", re.compile(r"\b" + "yumi" + "mao\b", re.IGNORECASE)),
    ("personal_email_1", re.compile("china" + "zp1", re.IGNORECASE)),
    ("personal_email_2", re.compile("lee07" + "Secondary", re.IGNORECASE)),
    ("personal_label_1", re.compile(r"\b" + "halu" + "ka\b", re.IGNORECASE)),
    ("personal_label_2", re.compile("\u751f" + "\u7d20")),
    ("personal_pin", re.compile("233" + "466")),
    ("device_serial", re.compile("HT73" + "A020" + "3733", re.IGNORECASE)),
    ("nas_model_ref", re.compile("DS36" + "22xs", re.IGNORECASE)),
    ("pve_vmid_ref", re.compile(r"\bVM\s+" + "211\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----")),
)

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _iter_tracked_files() -> list[Path]:
    git_dir = REPO_ROOT / ".git"
    if git_dir.exists():
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=True,
        )
        rels = [p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p]
        return [REPO_ROOT / r for r in rels if (REPO_ROOT / r).is_file()]
    files: list[Path] = []
    skip_dirs = {".git", "__pycache__", ".pytest_cache", "data", "staging", "work", ".envs"}
    for p in REPO_ROOT.rglob("*"):
        if any(part in skip_dirs for part in p.relative_to(REPO_ROOT).parts):
            continue
        if p.is_file():
            files.append(p)
    return sorted(files)


class RepoHygieneGuardrailTests(unittest.TestCase):
    def test_sanitization_guardrail_zero_personal_leaks(self) -> None:
        violations: list[str] = []
        for path in _iter_tracked_files():
            if path.suffix.lower() in BINARY_EXTENSIONS:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(content.splitlines(), start=1):
                for rule_name, pattern in FORBIDDEN_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{rel}:{lineno} [{rule_name}]")
        self.assertEqual(
            violations,
            [],
            msg="Sanitization guardrail caught forbidden personal/private references:\n" + "\n".join(violations[:40]),
        )

    def test_tracked_binary_allowlist_and_reproducible_source(self) -> None:
        tracked_binaries: set[str] = set()
        for path in _iter_tracked_files():
            if path.suffix.lower() in BINARY_EXTENSIONS:
                tracked_binaries.add(path.relative_to(REPO_ROOT).as_posix())
        unexpected = sorted(tracked_binaries - ALLOWED_TRACKED_BINARIES)
        self.assertEqual(
            unexpected,
            [],
            msg=f"Unexpected tracked binary files outside allowlist: {unexpected}",
        )
        jar = REPO_ROOT / "app/assets/mediastore_io.jar"
        java_src = REPO_ROOT / "tools/mediastore_io/MediaStoreIO.java"
        self.assertTrue(jar.is_file(), "Expected app/assets/mediastore_io.jar")
        self.assertTrue(java_src.is_file(), "Expected reproducible source tools/mediastore_io/MediaStoreIO.java")
        self.assertLess(jar.stat().st_size, 10_240, "mediastore_io.jar unexpectedly grew beyond 10 KB")

    def test_markdown_relative_links_and_images_resolve(self) -> None:
        broken: list[str] = []
        md_files = [p for p in _iter_tracked_files() if p.suffix.lower() == ".md"]
        self.assertGreaterEqual(len(md_files), 6)
        for md in md_files:
            text = md.read_text(encoding="utf-8")
            # Strip fenced code blocks so sample markdown snippets aren't falsely flagged
            cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
            for match in MD_LINK_RE.finditer(cleaned):
                raw_target = match.group(1).strip().strip("<>")
                if not raw_target or raw_target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                target_path = raw_target.split("#", 1)[0].split("?", 1)[0]
                if not target_path:
                    continue
                resolved = (md.parent / target_path).resolve()
                if not resolved.exists():
                    rel_md = md.relative_to(REPO_ROOT).as_posix()
                    broken.append(f"{rel_md} -> {raw_target}")
        self.assertEqual(broken, [], msg="Broken relative Markdown links:\n" + "\n".join(broken))

    def test_svg_assets_are_well_formed_xml(self) -> None:
        svg_dir = REPO_ROOT / "docs/assets"
        svgs = sorted(svg_dir.glob("*.svg")) if svg_dir.is_dir() else []
        self.assertGreaterEqual(len(svgs), 2, "Expected at least 2 SVG diagrams in docs/assets/")
        for svg in svgs:
            tree = ET.parse(svg)
            root = tree.getroot()
            self.assertTrue(root.tag.endswith("svg"), f"{svg.name} root tag is not <svg>")

    def test_example_configs_are_valid_and_secret_free(self) -> None:
        profiles = json.loads((REPO_ROOT / "profiles.example.json").read_text(encoding="utf-8"))
        accounts = profiles.get("accounts", [])
        self.assertGreaterEqual(len(accounts), 2)
        for acc in accounts:
            self.assertTrue(str(acc["google_email"]).endswith("@example.com"))

        secrets_tmpl = (REPO_ROOT / ".secrets.env.example").read_text(encoding="utf-8")
        for line in secrets_tmpl.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            self.assertEqual(val.strip(), "", msg=f".secrets.env.example must keep {key} empty")


if __name__ == "__main__":
    unittest.main()
