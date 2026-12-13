"""Where things live, and the server's database (only the server writes it)."""

import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict


# Rows of the tables read outside this module. At run time they are sqlite3.Row, read by column name only.
class ProjectRow(TypedDict):
    id: int
    name: str
    repo: str
    paused: int
    removed: int
    bench: int
    overrides: str | None
    last_launch: float
    created_at: float


class PrdRow(TypedDict):
    id: int
    project: int
    title: str
    path: str
    checks: str | None
    checks_source: str
    hours: float | str | None
    rounds: int | None
    position: float
    state: str
    phase: str | None
    outcome: str | None
    outcome_detail: str | None
    settings: str | None
    start_commit: str | None
    created_at: float
    started_at: float | None
    ended_at: float | None
    worked: float
    work_since: float | None
    held: float
    retry_of: int | None
    slug: str


class AgentRow(TypedDict):
    id: int
    prd: int
    role: str
    token: str
    task: str | None
    session_id: str | None
    worktree: str
    branch: str | None
    state: str
    pid: int | None
    pending_prompt: str | None
    pending_reason: str | None
    resumed: int
    last_line: str | None
    final_message: str | None
    created_at: float
    started_at: float | None
    ended_at: float | None
    hook_shown_at: float | None
    hook_key: str | None
    model: str | None
    effort: str | None
    model_requested: str | None


class UsageRow(TypedDict):
    id: int
    window: str | None
    percent: float
    resets_at: float | None
    observed_at: float
    error: str | None
    backend: str | None
    detail: str | None
    reached: str | None


class AccountHoldRow(TypedDict):
    kind: str
    until: float | None
    observed_at: float
    evidence: str | None
    signature: str | None
    count: int | None
    backend: str | None


class PacingRow(TypedDict):
    id: int
    at: float
    allowed: int
    weekly: float | None
    session: float | None
    target_now: float | None
    lead: float | None
    reason: str
    backend: str | None


class NotesTable(TypedDict):
    name: str
    rows: int | None


def data_dir() -> Path:
    if os.environ.get("HRNS_HOME"):
        return Path(os.environ["HRNS_HOME"])
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "hrns"


def socket_path() -> Path:
    if os.environ.get("HRNS_SOCKET"):
        return Path(os.environ["HRNS_SOCKET"])
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "hrns" / "hrns.sock"


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, repo TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
    removed INTEGER NOT NULL DEFAULT 0, bench INTEGER NOT NULL DEFAULT 0, overrides TEXT,
    last_launch REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS project_name ON projects(name) WHERE removed=0;
CREATE TABLE IF NOT EXISTS prds(
    id INTEGER PRIMARY KEY, project INTEGER NOT NULL, title TEXT NOT NULL, path TEXT NOT NULL,
    checks TEXT, checks_source TEXT NOT NULL, hours REAL, rounds INTEGER, position REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', phase TEXT, outcome TEXT, outcome_detail TEXT, settings TEXT,
    start_commit TEXT, created_at REAL NOT NULL, started_at REAL, ended_at REAL,
    worked REAL NOT NULL DEFAULT 0, work_since REAL, held REAL NOT NULL DEFAULT 0, retry_of INTEGER);
CREATE TABLE IF NOT EXISTS agents(
    id INTEGER PRIMARY KEY, prd INTEGER NOT NULL, role TEXT NOT NULL, token TEXT NOT NULL UNIQUE, task TEXT,
    session_id TEXT, worktree TEXT NOT NULL, branch TEXT, state TEXT NOT NULL, pid INTEGER, pending_prompt TEXT,
    resumed INTEGER NOT NULL DEFAULT 0, last_line TEXT, final_message TEXT, created_at REAL NOT NULL,
    started_at REAL, ended_at REAL, hook_shown_at REAL, hook_key TEXT);
CREATE TABLE IF NOT EXISTS turns(
    id INTEGER PRIMARY KEY, agent INTEGER NOT NULL, started_at REAL NOT NULL, ended_at REAL, exit_code INTEGER,
    exit_kind TEXT, tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
    tokens_cached INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, prompt TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS usage(
    id INTEGER PRIMARY KEY, window TEXT, percent REAL, resets_at REAL, observed_at REAL NOT NULL, error TEXT);
CREATE TABLE IF NOT EXISTS account_holds(
    kind TEXT NOT NULL, until REAL, observed_at REAL NOT NULL, evidence TEXT, signature TEXT, count INTEGER,
    backend TEXT NOT NULL, PRIMARY KEY(kind, backend));
CREATE TABLE IF NOT EXISTS holds(
    id INTEGER PRIMARY KEY, reason TEXT NOT NULL, detail TEXT NOT NULL, started_at REAL NOT NULL,
    expected_end REAL, ended_at REAL);
CREATE TABLE IF NOT EXISTS checks(
    id INTEGER PRIMARY KEY, prd INTEGER NOT NULL, round INTEGER NOT NULL, name TEXT NOT NULL, passed INTEGER NOT NULL,
    exit_code INTEGER, output TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reports(
    id INTEGER PRIMARY KEY, prd INTEGER NOT NULL, agent INTEGER, text TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS hrns_pacing(
    id INTEGER PRIMARY KEY, at REAL NOT NULL, allowed INTEGER NOT NULL, weekly REAL, session REAL, target_now REAL,
    lead REAL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS skill_uses(
    id INTEGER PRIMARY KEY, agent INTEGER NOT NULL, skill TEXT NOT NULL, at REAL NOT NULL, turn INTEGER);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, project INTEGER, prd INTEGER, agent INTEGER, kind TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0, key TEXT UNIQUE);
"""


def drop_settings(db: sqlite3.Connection) -> None:
    """Remove the project settings columns once the configuration file holds them."""
    for column in SETTINGS:
        if column in columns(db, "projects"):
            db.execute(f"ALTER TABLE projects DROP COLUMN {column}")


def old_settings(db: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The account and project settings kept in a database from before the configuration file."""
    rows = {
        key: db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        for key in ("session_cap", "weekly_cap", "max_agents", "notify")
    }
    account: dict[str, Any] = {key: row["value"] for key, row in rows.items() if row}
    for key in ("session_cap", "weekly_cap"):
        if key in account:
            account[key] = float(account[key])
    if "max_agents" in account:
        account["max_agents"] = int(account["max_agents"])
    projects: dict[str, dict[str, Any]] = {}
    if "model" in columns(db, "projects"):
        for row in db.execute("SELECT * FROM projects WHERE removed=0 AND bench=0 ORDER BY id"):
            projects[row["name"]] = {"repo": row["repo"], **{key: row[key] for key in SETTINGS}}
    return account, projects


# Columns added after the first release: (table, column, declaration). Backend columns are filled with the default.
ADDED = [
    ("projects", "agent", "TEXT"),
    ("usage", "backend", "TEXT"),
    ("account_holds", "backend", "TEXT"),
    ("turns", "backend", "TEXT"),
    ("projects", "overrides", "TEXT"),
    ("agents", "model", "TEXT"),
    ("agents", "effort", "TEXT"),
    ("turns", "model", "TEXT"),
    ("turns", "effort", "TEXT"),
    ("agents", "pending_reason", "TEXT"),
    ("turns", "reason", "TEXT"),
    ("turns", "tokens_cache_write", "INTEGER NOT NULL DEFAULT 0"),
    ("checks", "commit_id", "TEXT"),
    ("checks", "status", "TEXT"),
    ("checks", "rerun_output", "TEXT"),
    ("checks", "rerun_exit", "INTEGER"),
    ("reports", "requirement", "INTEGER"),
    ("prds", "slug", "TEXT"),
    ("usage", "detail", "TEXT"),
    ("usage", "reached", "TEXT"),
    ("holds", "backend", "TEXT"),
    ("hrns_pacing", "backend", "TEXT"),
    ("turns", "model_requested", "TEXT"),
    ("turns", "cost", "REAL"),
    ("agents", "model_requested", "TEXT"),
]
# Project settings that lived in the database before the configuration file.
SETTINGS = ("branch", "model", "effort", "workers", "hours", "rounds", "priority", "on_failure", "agent")


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def update(db: sqlite3.Connection, table: str, row_id: int, fields: Mapping[str, object]) -> None:
    """Set columns of one row. Each name is checked against the table, so a caller's keyword can't reach the SQL."""
    unknown = set(fields) - columns(db, table)
    if unknown:
        raise ValueError(f"no column {', '.join(sorted(unknown))} in {table}")
    names = ",".join(f"{key}=?" for key in fields)
    db.execute(f"UPDATE {table} SET {names} WHERE id=?", (*fields.values(), row_id))  # noqa: S608  # names checked above


def migrate(db: sqlite3.Connection) -> None:
    from .backends import DEFAULT

    for table, column, declaration in ADDED:
        if table == "projects" and column == "agent" and "model" not in columns(db, "projects"):
            continue
        if column not in columns(db, table):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            if column == "model_requested":  # until PRD-18 every model recorded was the one requested
                db.execute(f"UPDATE {table} SET model_requested=model")  # noqa: S608  # names from ADDED
        if column in ("agent", "backend"):
            db.execute(f"UPDATE {table} SET {column}=? WHERE {column} IS NULL", (DEFAULT,))  # noqa: S608  # names from ADDED
    key_holds_by_backend(db)
    name_prds(db)


def key_holds_by_backend(db: sqlite3.Connection) -> None:
    """Give account_holds the key (kind, backend), so each agent's account has its own holds (PRD-17)."""
    if sum(1 for row in db.execute("PRAGMA table_info(account_holds)") if row["pk"]) != 1:
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("""CREATE TABLE account_holds_new(
            kind TEXT NOT NULL, until REAL, observed_at REAL NOT NULL, evidence TEXT, signature TEXT, count INTEGER,
            backend TEXT NOT NULL, PRIMARY KEY(kind, backend))""")
        db.execute("""INSERT INTO account_holds_new(kind,until,observed_at,evidence,signature,count,backend)
            SELECT kind,until,observed_at,evidence,signature,count,backend FROM account_holds""")
        db.execute("DROP TABLE account_holds")
        db.execute("ALTER TABLE account_holds_new RENAME TO account_holds")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def name_prds(db: sqlite3.Connection) -> None:
    """Give every PRD without a slug one from its title, in order of number, unique within its project."""
    from .slugs import unique

    unnamed = db.execute("SELECT id, project, title FROM prds WHERE slug IS NULL ORDER BY id").fetchall()
    if unnamed:
        taken: dict[int, set[str]] = {}
        for project, name in db.execute("SELECT project, slug FROM prds WHERE slug IS NOT NULL"):
            taken.setdefault(project, set()).add(name)
        db.execute("BEGIN IMMEDIATE")
        try:
            for prd in unnamed:
                names = taken.setdefault(prd["project"], set())
                name = unique(prd["title"], names)
                names.add(name)
                db.execute("UPDATE prds SET slug=? WHERE id=?", (name, prd["id"]))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS prd_slug ON prds(project, slug)")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(path or data_dir() / "hrns.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    db.executescript(SCHEMA)
    migrate(db)
    return db


def default_backend() -> str:
    """The agent a reading without one is counted for: readings from before PRD-08 were all its."""
    from .backends import DEFAULT

    return DEFAULT


def latest_reading(db: sqlite3.Connection, window: str, backend: str) -> UsageRow | None:
    return db.execute(
        """SELECT * FROM usage WHERE window=? AND error IS NULL AND coalesce(backend, ?)=?
        ORDER BY observed_at DESC, percent DESC, id DESC LIMIT 1""",
        (window, default_backend(), backend),
    ).fetchone()


def last_success(db: sqlite3.Connection, backend: str) -> float | None:
    return db.execute(
        "SELECT max(observed_at) FROM usage WHERE error IS NULL AND coalesce(backend, ?)=?",
        (default_backend(), backend),
    ).fetchone()[0]


def last_error(db: sqlite3.Connection, backend: str) -> UsageRow | None:
    return db.execute(
        "SELECT * FROM usage WHERE error IS NOT NULL AND coalesce(backend, ?)=? ORDER BY id DESC LIMIT 1",
        (default_backend(), backend),
    ).fetchone()


def notes_tables(path: str | Path) -> list[NotesTable]:
    """The tables agents made in a project's notes database, with row counts."""
    if not Path(path).exists():
        return []
    db = sqlite3.connect(str(path), timeout=30)
    try:
        names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                "ORDER BY name"
            )
        ]
        tables: list[NotesTable] = []
        for name in names:
            try:
                quoted = '"' + name.replace('"', '""') + '"'
                count = db.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]  # noqa: S608  # from sqlite_master, quoted
            except sqlite3.Error:
                count = None
            tables.append({"name": name, "rows": count})
        return tables
    finally:
        db.close()
