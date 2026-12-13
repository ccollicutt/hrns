"""The configuration file: account settings, defaults for every project, and one table per project."""

import json
import os
import re
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn, NotRequired, TypedDict

from . import backends
from .backends import json_object

Check = Callable[[Any], str | None]  # a value from the file: None when it is valid, else what is wrong
Sourced = dict[str, tuple[Any, str]]  # {key: (value, where it came from)}


class Account(TypedDict):
    session_cap: float
    weekly_cap: float
    max_agents: int
    notify: str


class PacingSettings(TypedDict):
    enabled: bool
    target: float
    session_reserve: float


class ProjectSettings(TypedDict):
    agent: str
    model: str | None  # None: the agent runs its own default
    worker_model: str | None
    effort: str
    worker_effort: str
    workers: int
    hours: float | str  # a number of hours, or "none"
    rounds: int
    on_failure: str
    branch: str
    priority: int
    repo: NotRequired[str]


BUILTIN: dict[str, dict[str, Any]] = {
    "account": {"session_cap": 90, "weekly_cap": 100, "max_agents": 6, "notify": ""},
    "defaults": {
        "agent": backends.DEFAULT,
        "model": None,  # the agent's own default
        "worker_model": None,
        "effort": "high",
        "worker_effort": None,
        "workers": 3,
        "hours": 12,
        "rounds": 2,
        "on_failure": "pause",
        "branch": "main",
        "priority": 0,
    },
    "pacing": {"enabled": True, "target": 90, "session_reserve": 10},
}
CURRENT: dict[str, Any] | None = None  # the configuration in force in this process (the server's)


class ConfigError(Exception):
    pass


def path() -> Path:
    return Path(
        os.environ.get("HRNS_CONFIG")
        or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "hrns" / "config.toml"
    )


def _number(
    low: float, high: float | None = None, integer: bool = False, none: bool = False, above: bool = False
) -> Check:
    def check(value: Any) -> str | None:
        if none and value == "none":
            return None
        if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
            return f"must be {'a whole number' if integer else 'a number'}" + (' or "none"' if none else "")
        if above and value <= low:
            return f"must be more than {low}"
        if value < low or (high is not None and value > high):
            return f"must be at least {low}" + (f" and at most {high}" if high is not None else "")

    return check


def _choice(*options: str) -> Check:
    return lambda value: None if value in options else f"must be one of {', '.join(map(str, options))}"


def _text(value: object) -> str | None:
    return None if isinstance(value, str) else "must be a string"


def _name(value: object) -> str | None:
    return None if isinstance(value, str) and value.strip() else "must be a non-empty string"


def _word(value: object) -> str | None:
    """An effort: passed to the agent as it is, so only a word of letters; the agent refuses one it doesn't know."""
    return None if isinstance(value, str) and re.fullmatch(r"[A-Za-z]+", value) else "must be one word of letters"


def _flag(value: object) -> str | None:
    return None if isinstance(value, bool) else "must be true or false"


CHECKS: dict[str, dict[str, Check]] = {
    "account": {
        "session_cap": _number(0, 100),
        "weekly_cap": _number(0, 100),
        "max_agents": _number(1, integer=True),
        "notify": _text,
    },
    "defaults": {
        "agent": lambda value: None
        if value in backends.BACKENDS
        else f"unknown agent: {value}; known agents: {', '.join(backends.BACKENDS)}",
        "model": _name,
        "worker_model": _name,
        "effort": _word,
        "worker_effort": _word,
        "workers": _number(0, integer=True),
        "hours": _number(0, none=True, above=True),
        "rounds": _number(0, integer=True),
        "on_failure": _choice("continue", "pause"),
        "branch": _name,
        "priority": _number(-(10**6), integer=True),
    },
    "pacing": {"enabled": _flag, "target": _number(1, 100), "session_reserve": _number(0, 99)},
}
PROJECT: dict[str, Check] = {**CHECKS["defaults"], "repo": _name}


def line_of(text: str, table: str, key: str | None = None) -> int | None:
    """The line of a table's header, or of a key in it."""
    current = None
    for number, line in enumerate(text.splitlines(), 1):
        header = re.match(r"\s*\[\s*([^\]]+?)\s*\]\s*(#.*)?$", line)
        if header:
            current = header.group(1).replace('"', "").replace("'", "").replace(" ", "")
            if key is None and current == table:
                return number
        elif key and current == table and re.match(rf"\s*[\"']?{re.escape(key)}[\"']?\s*=", line):
            return number
    return None


def git_branch_exists(repo: str | Path, branch: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def repo_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def parse(text: str, where: str = "config.toml") -> dict[str, Any]:
    """Read and check the text of a configuration file. Returns its data; raises ConfigError naming the line."""
    try:
        data: dict[str, Any] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{where}: {error}") from None

    def fail(table: str, key: str | None, reason: str) -> NoReturn:
        line = line_of(text, table, key)
        raise ConfigError(f"{where}" + (f", line {line}" if line else "") + f": {reason}")

    for table, value in data.items():
        if table not in (*CHECKS, "projects"):
            fail(table, None, f"unknown table [{table}]; the tables are {', '.join(CHECKS)} and projects.NAME")
        if not isinstance(value, dict):
            fail(table, None, f"{table} must be a table")
    tables: list[tuple[str, dict[str, Any], dict[str, Check]]] = [
        (name, data.get(name, {}), CHECKS[name]) for name in CHECKS if name != "pacing"
    ]
    pacing_table = dict(table_of(data, "pacing"))
    for name in [key for key, value in pacing_table.items() if isinstance(value, dict)]:
        if name not in backends.BACKENDS:
            fail("pacing", name, f"unknown agent in [pacing.{name}]; known agents: {', '.join(backends.BACKENDS)}")
        tables.append((f"pacing.{name}", pacing_table.pop(name), CHECKS["pacing"]))
    tables.insert(1, ("pacing", pacing_table, CHECKS["pacing"]))
    for name, value in table_of(data, "projects").items():
        project = json_object(value)
        if project is None:
            fail("projects", name, f"projects.{name} must be a table")
        if not name or any(c in name for c in " /\t\n"):
            fail(f"projects.{name}", None, f"the project name {name!r} has spaces or slashes")
        if "repo" not in project:
            fail(f"projects.{name}", None, f"[projects.{name}] has no repo")
        tables.append((f"projects.{name}", project, PROJECT))
    for table, values, checks in tables:
        for key, value in values.items():
            if key not in checks:
                fail(table, key, f"unknown key {key} in [{table}]; known keys: {', '.join(checks)}")
            problem = checks[key](value)
            if problem:
                fail(table, key, f"{key} = {json.dumps(value)} in [{table}] {problem}")
    defaults = table_of(data, "defaults")
    for key in ("model", "worker_model"):
        problem = backends.foreign_model(defaults.get("agent", BUILTIN["defaults"]["agent"]), defaults.get(key))
        if problem:
            fail("defaults", key, f"{key} = {json.dumps(defaults[key])} in [defaults]: {problem}")
    for name in table_of(data, "projects"):
        settings = resolve(data, name)
        for key in ("model", "worker_model"):
            problem = backends.foreign_model(settings["agent"][0], settings[key][0])
            if problem:
                fail(f"projects.{name}", key, f"{key} = {json.dumps(settings[key][0])} in [projects.{name}]: {problem}")
        repo = repo_path(settings["repo"][0])
        if not (repo / ".git").exists():
            fail(f"projects.{name}", "repo", f"{repo} (projects.{name}.repo) is not a git repository")
        if not git_branch_exists(repo, settings["branch"][0]):
            key = "branch" if "branch" in data["projects"][name] else "repo"
            fail(f"projects.{name}", key, f"{repo} (projects.{name}) has no branch {settings['branch'][0]}")
    return data


def load(file: str | Path | None = None) -> dict[str, Any]:
    file = Path(file or path())
    try:
        text = file.read_text()
    except OSError as error:
        raise ConfigError(f"cannot read {file}: {error.strerror}") from None
    return parse(text, str(file))


def table_of(data: dict[str, Any], name: str) -> dict[str, Any]:
    """A table of the parsed file, or an empty one."""
    return data.get(name) or {}


def resolve(data: dict[str, Any], name: str | None = None, table: dict[str, Any] | None = None) -> Sourced:
    """A project's settings as {key: (value, source)}: project, defaults or built-in default."""
    if table is None:
        table = table_of(table_of(data, "projects"), name or "")
    defaults = table_of(data, "defaults")
    settings: Sourced = {}
    for key, builtin in BUILTIN["defaults"].items():
        if key in table:
            settings[key] = (table[key], "project")
        elif key in defaults:
            settings[key] = (defaults[key], "defaults")
        else:
            settings[key] = (builtin, "built-in default")
    agent = settings["agent"][0]
    owner_of_defaults = defaults.get("agent", BUILTIN["defaults"]["agent"])
    for key in ("model", "worker_model"):
        # The defaults' model is for the agent [defaults] names. A project on another agent runs that agent's own
        # default, even an agent that could run the model (pi runs any provider's).
        value, source = settings[key]
        if (
            source != "project"
            and value is not None
            and (agent != owner_of_defaults or backends.foreign_model(agent, value))
        ):
            owner = backends.family_of(value) or owner_of_defaults
            settings[key] = (None, f"[defaults] {key} is for {owner}; {agent}'s own default")
    for worker, lead in (("worker_model", "model"), ("worker_effort", "effort")):
        if settings[worker][0] is None:
            settings[worker] = (settings[lead][0], settings[lead][1] + f", as {lead}")
    if "repo" in table:
        settings["repo"] = (str(repo_path(table["repo"])), "project")
    return settings


def values(settings: Sourced) -> dict[str, Any]:
    return {key: value for key, (value, _) in settings.items()}


def section(data: dict[str, Any], name: str) -> Sourced:
    """The account or pacing settings as {key: (value, source)}."""
    given = table_of(data, name)
    return {
        key: (given[key], "file") if key in given else (builtin, "built-in default")
        for key, builtin in BUILTIN[name].items()
    }


def account() -> Account:
    given = values(section(CURRENT or {}, "account"))
    return Account(
        session_cap=given["session_cap"],
        weekly_cap=given["weekly_cap"],
        max_agents=given["max_agents"],
        notify=given["notify"],
    )


def pacing(backend: str | None = None) -> PacingSettings:
    """The pacing settings, for one agent's account with its [pacing.AGENT] table over them."""
    given = values(section(CURRENT or {}, "pacing"))
    given.update(json_object(table_of(CURRENT or {}, "pacing").get(backend or "")) or {})
    return PacingSettings(enabled=given["enabled"], target=given["target"], session_reserve=given["session_reserve"])


def project(name: str, overrides: dict[str, Any] | None = None) -> ProjectSettings:
    """A project's settings in force: from its table, or for a bench project its own overrides on the defaults."""
    data = CURRENT or {}
    if overrides is not None:
        given = values(resolve(data, table={k: v for k, v in overrides.items() if v is not None}))
    else:
        given = values(resolve(data, name))
    settings = ProjectSettings(**{key: given[key] for key in BUILTIN["defaults"]})
    if "repo" in given:
        settings["repo"] = given["repo"]
    return settings


def show(data: dict[str, Any]) -> str:
    lines: list[str] = []
    for name in ("account", "pacing"):
        lines.append(f"[{name}]")
        lines += [f"{key} = {json.dumps(value)}    # {source}" for key, (value, source) in section(data, name).items()]
        lines.append("")
    for agent, overrides in table_of(data, "pacing").items():
        if isinstance(overrides, dict):
            lines.append(f"[pacing.{agent}]")
            lines += [f"{key} = {json.dumps(value)}    # file" for key, value in overrides.items()]  # pyright: ignore[reportUnknownVariableType]  # checked by parse
            lines.append("")
    for name in table_of(data, "projects"):
        lines.append(f"[projects.{name}]")
        settings = resolve(data, name)
        lines += [
            f"{key} = {shown(key, value, settings['agent'][0])}    # {source}"
            for key, (value, source) in settings.items()
        ]
        lines.append("")
    return "\n".join(lines).rstrip()


def shown(key: str, value: object, agent: str | None = None) -> str:
    """A setting as `config show` prints it: an unset model is the agent's own default, not a name. An agent that
    runs any provider's models (pi) picks its own, so it is named."""
    if value is None and key in ("model", "worker_model"):
        backend = backends.BACKENDS.get(agent or "")
        return f"({agent}'s default)" if backend is not None and not backend.family else "(agent's default)"
    return json.dumps(value)


def toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float)):
        return repr(value)
    return json.dumps(value)


def table_text(table: str, values_: dict[str, Any]) -> str:
    key = table if re.fullmatch(r"[A-Za-z0-9_-]+", table) else json.dumps(table)
    header = f"[{key}]" if table in CHECKS else f"[projects.{key}]"
    return (
        header
        + "\n"
        + "".join(f"{name} = {toml_value(value)}\n" for name, value in values_.items() if value is not None)
    )


def first_text(account_values: dict[str, Any], projects: dict[str, dict[str, Any]]) -> str:
    """A new configuration file: the account, the built-in defaults, and a table for each existing project."""
    parts = [
        "# Hrns settings. Edit, then run `hrns config reload`.\n",
        table_text("account", account_values),
        table_text("defaults", {k: v for k, v in BUILTIN["defaults"].items() if k not in ("branch", "priority")}),
    ]
    parts += [table_text(name, settings) for name, settings in projects.items()]
    return "\n".join(parts)


def append(file: str | Path, text: str) -> None:
    """Add text at the end of the file, leaving every existing byte as it was."""
    file = Path(file)
    existing = file.read_bytes() if file.exists() else b""
    with open(file, "a") as handle:
        handle.write(("" if not existing or existing.endswith(b"\n") else "\n") + ("\n" if existing else "") + text)
