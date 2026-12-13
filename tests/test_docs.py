# pyright: basic
"""The documentation: the name is written hrns, never Hrns, and published docs link only to published files.

Fenced code blocks are skipped, since they quote what the program prints."""

import fnmatch
import posixpath
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Built PRDs are not edited, and the briefs are what agents are told: they change only through the bench.
NOT_CHECKED = ("prds/archive/", "hrns/briefs/")
NAME = re.compile(r"\bHrns\b")
LINK = re.compile(r"\]\(([^)\s]+)\)")
# Public paths for a checkout without release/manifest.
PUBLIC = [
    "hrns/**",
    "tests/**",
    "README.md",
    "pyproject.toml",
    "uv.lock",
    "Makefile",
    ".gitignore",
    "LICENSE",
]


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def documents() -> list[Path]:
    return sorted(
        path
        for path in ROOT.rglob("*.md")
        if not any(part.startswith(".") or part in ("bench", "build", "dist") for part in path.relative_to(ROOT).parts)
        and not relative(path).startswith(NOT_CHECKED)
    )


def prose(path: Path) -> list[tuple[int, str]]:
    lines = []
    fenced = False
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            lines.append((number, line))
    return lines


def capitalised(path: Path, root: Path = ROOT) -> list[str]:
    name = path.relative_to(root).as_posix()
    return [f"{name}:{number}: {line.strip()}" for number, line in prose(path) if NAME.search(line)]


def public_patterns() -> list[str]:
    manifest = ROOT / "release" / "manifest"
    if not manifest.exists():
        return PUBLIC
    entries = [line.split("#", 1)[0].strip() for line in manifest.read_text().splitlines()]
    entries = [entry.removeprefix("binary:").strip() for entry in entries]  # as release.py reads binary: lines
    return [entry for entry in entries if entry] + [relative(path) for path in (ROOT / "release" / "public").rglob("*")]


def is_public(name: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/**") and name.startswith(pattern[:-2]):
            return True
        if name == pattern or fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def private_links(path: Path, patterns: list[str]) -> list[str]:
    found = []
    folder = posixpath.dirname(relative(path))
    for number, line in prose(path):
        for target in LINK.findall(line):
            target = target.split("#", 1)[0]
            if not target or re.match(r"[a-z]+:", target):
                continue  # an anchor in the same page, or a web or mail link
            name = posixpath.normpath(posixpath.join(folder, target))
            if not is_public(name, patterns) or not (ROOT / name).exists():
                found.append(f"{relative(path)}:{number}: {target}")
    return found


def test_docs_write_hrns_in_lower_case():
    paths = documents()
    assert ROOT / "README.md" in paths
    found = [line for path in paths for line in capitalised(path)]
    assert found == [], "write hrns, not Hrns:\n" + "\n".join(found)


def test_code_blocks_are_not_checked_for_the_name(tmp_path):
    sample = tmp_path / "sample.md"
    sample.write_text("hrns runs.\n```\n# Hrns report\n```\nHrns runs.\n")
    assert capitalised(sample, tmp_path) == ["sample.md:5: Hrns runs."]


def test_published_docs_link_only_to_published_files():
    patterns = public_patterns()
    published = [path for path in documents() if is_public(relative(path), patterns)]
    assert ROOT / "README.md" in published
    found = [line for path in published for line in private_links(path, patterns)]
    assert found == [], "a published doc links to a file that isn't published, or isn't there:\n" + "\n".join(found)


def test_what_counts_as_published():
    assert is_public("hrns/server/daemon.py", PUBLIC)
    assert is_public("hrns/server/__main__.py", PUBLIC)
    assert is_public("hrns/briefs/lead.md", PUBLIC)
    assert is_public("hrns/backends/pi_hook.ts", PUBLIC)
    assert not is_public("docs/theory.md", PUBLIC)
    assert not is_public("tools/check_leaks.py", PUBLIC)
    assert not is_public("PROJECT.md", PUBLIC)
    assert not is_public("docs/audit-2026-12-11.md", PUBLIC)
    assert not is_public("prds/PRD-12-public-release.md", PUBLIC)
