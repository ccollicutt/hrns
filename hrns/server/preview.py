"""The owner-facing view of a PRD's initial agent inputs."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .. import backends
from ..backends import Backend
from .checks import check_files
from .runs import brief_text, initial_prompt

if TYPE_CHECKING:
    from ..store import PrdRow
    from .daemon import Server


def skill_fields(path: Path) -> dict[str, str]:
    """Read the display fields from standard SKILL.md front matter."""
    try:
        lines = path.read_text().splitlines()
        if not lines or lines[0].strip() != "---":
            return {}
        header = "\n".join(lines[1 : lines.index("---", 1)])
    except (OSError, ValueError):
        return {}
    fields: dict[str, str] = {}
    for match in re.finditer(r"^(name|description):[ \t]*(.*)((?:\n[ \t]+[^\n]*)*)", header, re.MULTILINE):
        key, value, continuation = match.groups()
        if value.startswith((">", "|")):
            value = continuation.strip()
        fields[key] = " ".join(value.split()).strip("'\"")
    return fields


def resources(repo: Path, backend: Backend) -> list[str]:
    paths = [path for pattern in backend.instructions for path in sorted(repo.glob(pattern)) if path.is_file()]
    if paths and paths[0].name == "AGENTS.override.md":
        paths = paths[:1]
    lines = ["Project instruction files:", *([f"- {path}" for path in paths] or ["None."]), "", "Project skills:"]
    roots = [repo / backend.skills_dir]
    if backend.name == "pi":
        roots.append(repo / ".pi" / "skills")
    skills = sorted({path for root in roots for path in (*root.rglob("SKILL.md"), *root.glob("*/SKILL.md"))})
    for path in skills:
        if path.is_file():
            fields = skill_fields(path)
            lines.append(
                f"- {fields.get('name') or path.parent.name} — {fields.get('description') or '(no description)'}"
            )
            lines.append(f"  {path}")
    if lines[-1] == "Project skills:":
        lines.append("None.")
    return lines


def check_setup(prd: PrdRow) -> list[str]:
    source = prd["checks_source"]
    if not prd["checks"]:
        if source == "writer":
            return ["Pending — the checker will write the checks."]
        return ["No acceptance checks are configured."]
    status = (
        "Owner-supplied checks — the checker is skipped for the initial run."
        if source == "owner"
        else "Checker-written checks."
    )
    try:
        names = [path.name for path in check_files(Path(prd["checks"]))]
    except OSError:
        return [status, "The checks directory is unavailable."]
    return [status, *([f"- {name}" for name in names] or ["No executable checks found."])]


def preview(server: Server, prd: PrdRow, roles: tuple[str, ...]) -> str:
    project = server.project(prd["project"])
    settings = server.runs.initial_settings(prd, project)
    backend = backends.get(settings.get("agent") or backends.DEFAULT)
    repo = Path(project["repo"])
    text = Path(prd["path"]).read_text()
    lines = [f"PRD {prd['id']} {project['name']}/{prd['slug']} — {prd['title']}"]
    for role in roles:
        lines += ["", f"## {role.title()} ({backend.name})", ""]
        if role == "checker" and (prd["checks_source"] == "owner" or prd["checks_source"] == "none"):
            lines += ["Checker-writing inputs shown for reference. This run skips the initial checker.", ""]
        lines += [
            "### Text hrns sends directly",
            "",
            "Brief:",
            brief_text(role, settings, backend),
            "Initial prompt:",
            initial_prompt(role, prd["title"], text, repo),
            "",
            "### PRD and checks",
            "",
            "PRD text:",
            text,
        ]
        if role == "lead":
            lines += [
                "Check feedback:",
                "After `hrns done`, a retry can include failed check names and output, plus any unreliable or "
                "skipped check names. The lead can read full failure output with `hrns check-output`.",
            ]
        else:
            lines += ["Acceptance checks:", *check_setup(prd)]
        lines += [
            "",
            "### Project resources discoverable by the backend",
            "",
            "The backend decides which resources to load.",
            "",
        ]
        if role == "lead":
            lines += resources(repo, backend)
        else:
            lines += [
                "Project instruction files: none.",
                "Project skills: none.",
                "The initial checker starts in an empty directory outside the repository.",
            ]
    return "\n".join(lines)
