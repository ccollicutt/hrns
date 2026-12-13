"""The seam between Hrns and the coding agent: one backend per agent, looked up by name."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple, NotRequired, Protocol, TypedDict, cast


class UsageError(Exception):
    """No allowance reading could be taken."""


class SigninError(UsageError):
    """The reading was refused for the account's credentials, after the backend's one try at renewing them."""


class Tokens(TypedDict):
    input: int
    output: int
    cache_read: int
    cache_write: int


class SessionEvent(TypedDict):
    kind: Literal["session"]
    id: str


class ToolEvent(TypedDict):
    kind: Literal["tool"]
    name: str


class SkillEvent(TypedDict):
    kind: Literal["skill"]
    name: str


class TextEvent(TypedDict):
    kind: Literal["text"]
    text: str


class UsageEvent(Tokens):
    kind: Literal["usage"]
    cost: NotRequired[float]  # what the agent worked out the message cost, when it reports a price


class ResultEvent(TypedDict):
    kind: Literal["result"]
    text: str
    is_error: bool
    usage: Tokens | None


class OtherEvent(TypedDict):
    kind: Literal["other"]
    line: str


class ModelEvent(TypedDict):
    """The model that runs the turn, as the agent reports it."""

    kind: Literal["model"]
    name: str


Event = SessionEvent | ToolEvent | SkillEvent | TextEvent | UsageEvent | ResultEvent | OtherEvent | ModelEvent
Note = Callable[[dict[str, Any]], None]  # writes one line of Hrns's own to the agent's log
Parser = Callable[[str], list[Event]]


class Reading(NamedTuple):
    """One allowance reading: the window (session or weekly), its percent used and when it resets.
    `detail` holds what else the agent reports with it, such as credits, and `reached` says the account is at a
    limit the windows don't show (a spend control, say)."""

    window: str
    percent: float
    resets_at: float | None
    detail: dict[str, Any] | None = None
    reached: str | None = None


WEEK_MINUTES = 7 * 24 * 60


def window_names(windows: list[tuple[float | None, str]]) -> list[str]:
    """Names for windows given as (length in minutes or None, name to use when the length is unknown). A week or
    more is weekly, anything shorter a session. When windows of different lengths would share a name, the longest of
    them is weekly and the shortest the session; windows of the same length keep the same name."""
    names = [
        fallback if minutes is None else "weekly" if minutes >= WEEK_MINUTES else "session"
        for minutes, fallback in windows
    ]
    for shared in ("weekly", "session"):
        lengths = [minutes for (minutes, _), name in zip(windows, names, strict=True) if name == shared and minutes]
        if len(set(lengths)) > 1:
            longest, shortest = max(lengths), min(lengths)
            names = [
                name
                if name != shared
                else "weekly"
                if minutes == longest
                else "session"
                if minutes == shortest
                else name
                for (minutes, _), name in zip(windows, names, strict=True)
            ]
    return names


def json_object(value: object) -> dict[str, Any] | None:
    """A JSON object read from outside Hrns, or None when the value is something else."""
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]  # JSON keys are str


def json_list(value: object) -> list[Any] | None:
    """A JSON array read from outside Hrns, or None when the value is something else."""
    return value if isinstance(value, list) else None  # pyright: ignore[reportUnknownVariableType]  # JSON values


def event(kind: str, **fields: object) -> Event:
    """One normalised thing that happened in a turn: session, tool, skill, text, usage, result, model or other."""
    return cast(Event, {"kind": kind, **fields})  # callers pass the fields of their kind, as PRD-08 section 2 lists


class Backend(Protocol):
    name: str
    account_name: str  # the account's name in briefs: "a share of the Claude allowance"
    login_hint: str
    env_drop: tuple[str, ...]
    skills_dir: str
    instructions: tuple[str, ...]
    family: str  # the prefix of this vendor's model names: "claude-" or "gpt-"; "" for an agent of any vendor
    hooks: bool  # whether install_hooks reaches the agent between turns
    session_window: bool  # whether every reading has a session window
    metered: bool  # whether the account has an allowance to read: readings, pacing and caps apply only then
    needs_result: bool  # whether a turn that exits without a result failed, its stderr saying why
    log_every_line: bool  # whether every line of the agent's output goes in its log, or only those that are events

    def command(
        self, model: str | None, effort: str, brief: Path, prompt: str, session: str | None = None
    ) -> list[str]: ...
    def environment(self) -> dict[str, str]: ...
    def parse(self, line: str) -> list[Event]: ...
    def turn_parser(self, note: Note) -> Parser: ...
    def install_hooks(self, worktree: str | Path, hook_command: str | Path) -> None: ...
    def allowance(self) -> list[Reading]: ...
    def renew_signin(self) -> None: ...
    def credentials_signature(self) -> str: ...
    def failure_check(self, model: str | None) -> str | None: ...


from .claude import Claude  # noqa: E402
from .codex import Codex  # noqa: E402
from .pi import Pi  # noqa: E402

DEFAULT = "claude"
BACKENDS: dict[str, Backend] = {DEFAULT: Claude(), "codex": Codex(), "pi": Pi()}


def foreign_model(agent: str, model: object) -> str | None:
    """Why a model can't run on an agent (it names another agent's family), or None."""
    backend = BACKENDS.get(agent)
    if backend is None or not isinstance(model, str):
        return None
    if not backend.family:
        return None  # an agent of any vendor runs any model it can find
    others = [other.family for other in BACKENDS.values() if other is not backend and other.family]
    if model.startswith(tuple(others)):
        return f"the model {model} is not one {agent} runs; give a {backend.family}* model or leave it out"
    return None


def family_of(model: object) -> str | None:
    """The agent whose family a model name belongs to, or None."""
    if isinstance(model, str):
        for name, backend in BACKENDS.items():
            if backend.family and model.startswith(backend.family):
                return name
    return None


def get(name: str) -> Backend:
    if name not in BACKENDS:
        raise KeyError(f"unknown agent: {name}; known agents: {', '.join(BACKENDS)}")
    return BACKENDS[name]
