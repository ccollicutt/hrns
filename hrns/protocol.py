"""What the client and daemon send on the socket: one JSON request per line, one or more replies."""

from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

if TYPE_CHECKING:
    from .config import Account
    from .limits import Hold
    from .report import Report


class Request(TypedDict):
    op: str
    args: dict[str, Any]  # read by the op's handler, straight from the socket's JSON
    agent: NotRequired[str]  # an agent's token


class Message(TypedDict):
    """One event, as `hrns watch` receives it."""

    time: float
    kind: str
    project: str | None
    prd: int | None
    agent: int | None
    text: str
    data: NotRequired[dict[str, Any]]  # what the event carries for programs, such as an agent_model's model


class ProjectInfo(TypedDict):
    name: str
    repo: str
    current: int | None
    queued: int
    state: str
    paused: bool


class PrdInfo(TypedDict):
    id: int
    project: str
    title: str
    slug: str
    state: str
    outcome: str | None
    worked: float


class Result(TypedDict, total=False):
    """A reply's result: `text` for people, and the fields each request's caller reads."""

    text: str | None
    id: int
    slug: str
    pid: int
    socket: str
    home: str
    path: str
    agent: str | None
    state: str
    outcome: str | None
    project: str
    report: "Report | None"
    hold: "Hold | None"
    account: "Account"
    projects: list[ProjectInfo]
    prds: list[PrdInfo]


class Reply(TypedDict, total=False):
    ok: bool
    result: Result
    error: str
    streaming: bool
    event: Message
