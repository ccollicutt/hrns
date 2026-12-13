"""Argument parsing and help for the hrns command."""

import argparse
import os
import shutil
import sys
import textwrap
from argparse import _SubParsersAction  # pyright: ignore[reportPrivateUsage]  # argparse names no public type for it
from collections.abc import Callable
from typing import TypeAlias

from . import backends

Commands: TypeAlias = "_SubParsersAction[argparse.ArgumentParser]"  # not subscriptable at run time


class Parser(argparse.ArgumentParser):
    """The top parser, which also keeps each command group's parser for its help."""

    groups: dict[str, argparse.ArgumentParser]


AGENT_COMMANDS = {"spawn", "workers", "done", "report", "limits", "checks", "check-output"}
HELP: dict[str, str] = {
    "spawn": "Start a worker agent on TASK. The worker gets its own git worktree and a branch made from the main "
    "branch, with the worker brief and TASK. It commits on that branch and finishes with a summary, which "
    "the lead receives. Use it for a part of the work that can go ahead on its own branch. The command "
    "returns at once with the worker's ID and branch; it does not wait for the worker. Above the project's "
    "worker limit the request is queued, and the worker starts when another finishes. It does not merge "
    "the branch: that is up to the lead.",
    "workers": "List this PRD's workers: ID, state, branch, model, and the final message or latest line, kept to "
    "300 characters with cut lines marked. Use it to see where the workers are. With --full ID it prints "
    "one worker's final message in full. It does not start, stop or merge workers.",
    "done": "Say the PRD is met. Use it when every numbered requirement works on the main branch. Hrns records the "
    "claim, and when the turn ends it runs the hidden checks on a fresh clone of the main branch; failures "
    "come back as the next prompt. It returns at once. It does not end the turn or check anything itself.",
    "report": "Record a blocker that needs a person, such as a missing credential or service. Use it when something "
    "only a person can provide stands in the way. The text goes in the PRD's report and to the owner. "
    "With --requirement N it says requirement N can't be met as written. "
    "It returns at once; nobody answers during the run. It does not pause the work or stop the PRD.",
    "limits": "Show the time and allowance: working time used, session and weekly use against their caps or pace, "
    "and any hold. Use it to see what is left. It changes nothing.",
    "checks": "(check writer) Hand over check files with `checks ready FILE...`. Use it once the checks are written "
    "and tried. Hrns copies them out of the working directory, makes them executable and replaces any "
    "handed over before.",
    "check-output": "Print one check's full stored output, up to 20,000 characters, from the latest round or from "
    "--round N. Use it when a round message cut a check's output. It prints output only, not the "
    "check's file, and runs nothing.",
}
GROUPS = ("server", "project", "prd", "account", "config")

OVERVIEW: list[tuple[str | None, str | list[tuple[str, str]]]] = [
    (None, "hrns keeps the coding agent building your PRDs, unattended, within its subscription."),
    (
        "Getting started",
        [
            ("server install", "install and start the hrnsd service"),
            ("project add NAME --repo DIR", "add a project: a git repository to build in"),
            ("prd add PROJECT FILE", "queue a PRD for that project"),
            ("status", "see what is running"),
        ],
    ),
    (
        "Projects and PRDs",
        [
            ("project ACTION", "add, list, pause, resume or remove projects"),
            ("prd ACTION", "add, list, show, preview, move, stop, retry or remove PRDs"),
        ],
    ),
    (
        "Watching",
        [
            ("status", "everything on one screen"),
            ("pace", "the week's pace: readings, allowed agents, changes"),
            ("watch [PROJECT]", "events as they happen"),
            ("log AGENT_ID | PRD [ROLE]", "follow one agent's output until it finishes"),
            ("log PRD ROLE", "follow a PRD's lead, checker or worker"),
        ],
    ),
    (
        "Settings and service",
        [
            ("config ACTION", "check, show or reload the configuration file"),
            ("account show", "the account's caps and usage"),
            ("server ACTION", "install, check, read the logs of or stop hrnsd"),
        ],
    ),
    (
        "Benchmarks",
        [
            ("bench BENCH [--runs N]", "build a benchmark app and score it"),
            ("bench wait [RUN...]", "wait for bench runs to finish"),
            ("bench compare RUN...", "compare bench results"),
        ],
    ),
    (
        None,
        "Agents use spawn, workers, done, report, limits and checks; you won't need them.\n"
        "Run 'hrns help COMMAND' for details, for example 'hrns help prd'.",
    ),
]


def overview() -> str:
    width = max(len(name) for _, rows in OVERVIEW if isinstance(rows, list) for name, _ in rows) + 2
    colour = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    bold: Callable[[str], str] = (lambda text: f"\033[1m{text}\033[0m") if colour else str
    lines: list[str] = []
    for title, rows in OVERVIEW:
        if isinstance(rows, str):
            lines += ["", rows] if lines else [rows]
            continue
        lines += ["", bold(title or "")]
        lines += [f"  hrns {name:<{width}}{text}" for name, text in rows]
    return "\n".join(lines)


def hours(value: str) -> float | str:
    if value == "none":
        return value
    try:
        return float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("hours is a number, or none") from None


PRD_HELP = "the PRD's number or name, a prefix only its name has, or PROJECT/NAME; `hrns prd list` lists them"


def help_width() -> int:
    return min(shutil.get_terminal_size().columns, 100)


class Formatter(argparse.RawDescriptionHelpFormatter):
    """The owner's help: wrapped at the terminal's width, at most 100 columns, with examples kept as written."""

    def __init__(self, prog: str) -> None:
        super().__init__(prog, width=help_width())


def examples(*lines: tuple[str, str]) -> str:
    """An epilog of example lines: (command, what it does)."""
    width = max(len(command) for command, _ in lines) + 3
    return "examples:\n" + "\n".join(f"  {command:<{width}}{text}" for command, text in lines)


def owner(
    commands: Commands,
    name: str,
    text: str,
    *example_lines: tuple[str, str],
    usage: str | None = None,
    description: str | None = None,
) -> argparse.ArgumentParser:
    """An owner's command: its help, the wrapping formatter and an example epilog."""
    return commands.add_parser(
        name,
        help=text,
        usage=usage,
        description=textwrap.fill(description or text[0].upper() + text[1:] + ".", help_width() - 2),
        epilog=examples(*example_lines),
        formatter_class=Formatter,
    )


def parser() -> Parser:
    top = Parser(
        prog="hrns", description="Keep the coding agent building PRDs within the allowance.", formatter_class=Formatter
    )
    commands = top.add_subparsers(dest="command", metavar="COMMAND", parser_class=argparse.ArgumentParser)
    top.groups = {}
    owner(
        commands,
        "help",
        "show this help, or a command's",
        ("hrns help", "the overview"),
        ("hrns help prd add", "how to queue a PRD"),
    ).add_argument("topic", nargs="*", metavar="COMMAND", help="the command to explain, such as prd or prd add")

    top.groups["server"] = owner(
        commands,
        "server",
        "the hrnsd service",
        ("hrns server install", "install and start it"),
        ("hrns server logs -f", "follow its log"),
    )
    server = top.groups["server"].add_subparsers(dest="action", metavar="ACTION", title="actions")
    install = owner(
        server,
        "install",
        "write, enable and start the systemd user unit",
        ("hrns server install", "install and start hrnsd"),
        ("hrns server install --dry-run", "print what it would do"),
    )
    install.add_argument("--dry-run", action="store_true", help="print the unit and the commands only")
    owner(server, "status", "is hrnsd running, and since when", ("hrns server status", "the service and its socket"))
    logs = owner(
        server,
        "logs",
        "the service's log",
        ("hrns server logs", "the last 200 lines"),
        ("hrns server logs -f", "keep printing new lines"),
    )
    logs.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    owner(server, "stop", "wait up to 60 s for running turns, then stop", ("hrns server stop", "stop hrnsd"))

    top.groups["project"] = owner(
        commands,
        "project",
        "projects: git repositories hrns builds in",
        ("hrns project add shop --repo ~/src/shop", "add a project"),
        ("hrns project list", "list them"),
    )
    project = top.groups["project"].add_subparsers(dest="action", metavar="ACTION", title="actions")
    add = owner(
        project,
        "add",
        "add a project",
        ("hrns project add shop --repo ~/src/shop", "build in ~/src/shop"),
        ("hrns project add blog --repo ~/blog --branch trunk", "merge work into trunk"),
    )
    add.add_argument(
        "name",
        metavar="NAME",
        help="the new project's full name; no spaces or slashes, and it can't "
        "start another project's name or be the start of one",
    )
    add.add_argument("--repo", required=True, metavar="DIR", help="the git repository")
    add.add_argument("--branch", metavar="BRANCH", help="the branch work is merged into (default main)")
    add.add_argument(
        "--agent", metavar="AGENT", help="the agent program the project runs (default the first one Hrns knows)"
    )
    add.add_argument("--priority", type=int, metavar="N", help="higher goes first when projects take turns (default 0)")
    owner(
        project, "set", "removed: edit the configuration file", ("hrns config show", "the settings in force")
    ).add_argument("values", nargs="*", metavar="VALUE", help="ignored: settings live in the configuration file")
    owner(project, "list", "list projects", ("hrns project list", "name, repository, PRD, queue and state"))
    for name, text in (
        ("pause", "start no new work in a project"),
        ("resume", "start work in a paused project again"),
        ("remove", "remove a bench project (others: remove its table from the file)"),
    ):
        owner(
            project, name, text, (f"hrns project {name} shop", f"{name} shop, or any project only it starts")
        ).add_argument("name", metavar="PROJECT", help="the project's name, or a prefix only it has")

    top.groups["prd"] = owner(
        commands,
        "prd",
        "PRDs and the queue",
        ("hrns prd add shop cart.md", "queue a PRD"),
        ("hrns prd list", "list them"),
        ("hrns prd show 3", "one PRD in full"),
    )
    prd = top.groups["prd"].add_subparsers(dest="action", metavar="ACTION", title="actions")
    add = owner(
        prd,
        "add",
        "queue a PRD for a project",
        ("hrns prd add shop cart.md", "queue cart.md for shop"),
        ("hrns prd add shop cart.md --first --hours 4", "at the front, with 4 hours of work"),
    )
    add.add_argument("project", metavar="PROJECT", help="the project's name, or a prefix only it has")
    add.add_argument("file", metavar="FILE", help="the PRD, a Markdown file")
    add.add_argument("--title", metavar="TITLE", help="a title (default: the file name without .md)")
    add.add_argument(
        "--checks", metavar="DIR", help="a folder of your own acceptance checks, instead of the check writer's"
    )
    add.add_argument(
        "--hours", type=hours, metavar="HOURS", help="working-time limit for this PRD, or none for no limit"
    )
    add.add_argument("--rounds", type=int, metavar="N", help="how many check rounds before it is not delivered")
    add.add_argument("--first", action="store_true", help="put it at the front of the queue")
    owner(
        prd,
        "list",
        "list PRDs, queued, running and finished",
        ("hrns prd list", "every project's PRDs"),
        ("hrns prd list shop", "shop's only"),
    ).add_argument(
        "project", nargs="?", metavar="PROJECT", help="only this project's PRDs (a name, or a prefix only it has)"
    )
    for name, text, example in (
        ("show", "one PRD: state, agents, checks and outcome", "its agents' numbers, checks and report"),
        ("remove", "take a queued PRD off the queue", "take PRD 3 off the queue"),
        ("stop", "stop a running PRD", "stop PRD 3 and write its report"),
        ("retry", "queue a finished or stopped PRD again", "queue PRD 3 again, at the front"),
        ("repair-checks", "resume an unfinished PRD at checker repair", "resume PRD 3's original checker"),
    ):
        owner(prd, name, text, (f"hrns prd {name} 3", example), (f"hrns prd {name} shop/cart", "by name")).add_argument(
            "id", metavar="PRD", help=PRD_HELP
        )
    preview = owner(
        prd,
        "preview",
        "preview the lead and checker briefs, prompts and project resources",
        ("hrns prd preview shop/cart", "preview both roles"),
        ("hrns prd preview 3 --role checker", "preview the checker only"),
    )
    preview.add_argument("id", metavar="PRD", help=PRD_HELP)
    preview.add_argument("--role", metavar="ROLE", choices=("lead", "checker"), help="preview only this role")
    move = owner(
        prd,
        "move",
        "change a PRD's place in the queue",
        ("hrns prd move 5 --first", "PRD 5 goes next"),
        ("hrns prd move 5 --before 4", "PRD 5 goes just ahead of PRD 4"),
    )
    move.add_argument("id", metavar="PRD", help="the queued PRD to move: " + PRD_HELP)
    where = move.add_mutually_exclusive_group(required=True)
    where.add_argument("--before", metavar="PRD", help="just ahead of this queued PRD")
    where.add_argument("--after", metavar="PRD", help="just behind this queued PRD")
    where.add_argument("--first", action="store_true", help="at the front of its project's queue")

    top.groups["account"] = owner(commands, "account", "the account's caps", ("hrns account show", "caps and usage"))
    account = top.groups["account"].add_subparsers(dest="action", metavar="ACTION", title="actions")
    owner(
        account, "set", "removed: edit the configuration file", ("hrns config show", "the settings in force")
    ).add_argument("values", nargs="*", metavar="VALUE", help="ignored: settings live in the configuration file")
    owner(account, "show", "the caps and the latest usage readings", ("hrns account show", "caps, agents and usage"))

    top.groups["config"] = owner(
        commands,
        "config",
        "the configuration file",
        ("hrns config check", "validate it"),
        ("hrns config reload", "apply it to the server"),
    )
    config = top.groups["config"].add_subparsers(dest="action", metavar="ACTION", title="actions")
    owner(config, "check", "validate the file, without the server", ("hrns config check", "is the file valid?"))
    owner(config, "show", "the settings in force, with where each comes from", ("hrns config show", "every setting"))
    owner(config, "reload", "make the server read the file again", ("hrns config reload", "after editing it"))

    owner(commands, "status", "everything on one screen", ("hrns status", "the account, projects, PRDs and agents"))
    owner(
        commands,
        "pace",
        "the week's pace: the last 24 hours, the session cost and the pacer's changes",
        ("hrns pace", "readings by hour and the pacer's changes"),
    )
    owner(
        commands,
        "watch",
        "show the last 20 events, then stream new events until Ctrl-C",
        ("hrns watch", "every project's events"),
        ("hrns watch shop", "shop's only"),
    ).add_argument(
        "project", nargs="?", metavar="PROJECT", help="only this project's events (a name, or a prefix only it has)"
    )
    log = owner(
        commands,
        "log",
        "follow one agent's output until it finishes",
        ("hrns log 2", "follow agent 2 until it finishes"),
        ("hrns log 1 lead", "follow PRD 1's lead"),
        ("hrns log shop/cart", "follow the running or latest agent for shop/cart"),
        ("hrns log cart lead", "follow the lead of the PRD named cart"),
        ("hrns log 2 --no-follow", "print agent 2's output so far"),
        description="Follow one agent's output until it finishes, ends or is interrupted. An agent is one "
        "running lead, checker or worker; `hrns status` and `hrns prd show PRD` give their numbers.",
    )
    log.add_argument(
        "agent",
        metavar="AGENT_ID_OR_PRD",
        help="an agent's number or a PRD name; with ROLE, a PRD number also works",
    )
    log.add_argument(
        "role", nargs="?", metavar="ROLE", help="lead, checker or worker: that PRD's latest agent in the role"
    )
    log.add_argument("--no-follow", action="store_true", help="print the output so far and exit")

    spawn = commands.add_parser("spawn", help="(lead) start a parallel worker", description=HELP["spawn"])
    spawn.add_argument("task")
    workers = commands.add_parser("workers", help="(lead) list workers", description=HELP["workers"])
    workers.add_argument("--full", type=int, metavar="ID", help="print one worker's final message in full")
    commands.add_parser("done", help="(lead) say the PRD is met", description=HELP["done"]).add_argument(
        "summary", nargs="?", default=""
    )
    report = commands.add_parser("report", help="(agent) record a blocker", description=HELP["report"])
    report.add_argument("text")
    report.add_argument("--requirement", type=int, metavar="N", help="the requirement that can't be met as written")
    commands.add_parser("limits", help="(agent) time and allowance", description=HELP["limits"]).add_argument(
        "--hook", action="store_true"
    )
    checks = commands.add_parser("checks", help="(check writer) hand over checks", description=HELP["checks"])
    checks.add_argument("action", choices=["ready"])
    checks.add_argument("files", nargs="+")
    output = commands.add_parser("check-output", help="(lead) a check's full output", description=HELP["check-output"])
    output.add_argument("name")
    output.add_argument("--round", type=int)

    bench = owner(
        commands,
        "bench",
        "build a benchmark app and score it; or wait for runs, or compare them",
        ("hrns bench benchmarks/todo --runs 3", "three runs of the todo benchmark"),
        ("hrns bench wait", "wait for every queued run"),
        ("hrns bench compare RUN1 RUN2", "compare two results"),
        usage="hrns bench BENCH [options]\n       hrns bench wait [RUN...]\n       hrns bench compare RUN...",
        description="Build a benchmark app from a fresh repository and score it with tests the agents never see. "
        "`hrns bench wait` waits for runs to finish; `hrns bench compare` puts results side by side.",
    )
    bench.add_argument(
        "bench", metavar="BENCH", help="a benchmark directory (with PRD.md, score and reference/), or wait, or compare"
    )
    bench.add_argument("more", nargs="*", metavar="RUN", help="with wait or compare: run names or result folders")
    bench.add_argument("--runs", type=int, default=1, metavar="N", help="runs to build, default 1")
    bench.add_argument("--label", metavar="TEXT", help="a label recorded with each result, default none")
    bench.add_argument("--out", metavar="DIR", help="where results go, default ./bench")
    bench.add_argument(
        "--checks", metavar="DIR", help="a folder of acceptance checks for the runs, default: the check writer's"
    )
    bench.add_argument("--priority", type=int, default=-1, metavar="N", help="the runs' project priority, default -1")
    bench.add_argument(
        "--hours",
        type=hours,
        metavar="HOURS",
        help="working-time limit per run, or none; default: the configuration file's",
    )
    bench.add_argument(
        "--rounds", type=int, metavar="N", help="check rounds per run, default: the configuration file's"
    )
    bench.add_argument(
        "--agent",
        metavar="AGENT",
        help=f"the agent program the runs use: {', '.join(backends.BACKENDS)}; default {backends.DEFAULT}",
    )
    bench.add_argument(
        "--model", metavar="MODEL", help="the lead's model, default: the configuration file's, or the agent's own"
    )
    bench.add_argument("--effort", metavar="EFFORT", help="the lead's effort, default: the configuration file's")
    bench.add_argument(
        "--seed", metavar="DIR", help="a folder to use as the seed in place of BENCH/seed, or none; default BENCH/seed"
    )
    bench.add_argument(
        "--briefs",
        metavar="DIR",
        help="a folder of brief files to use in place of the shipped ones, default: the shipped ones",
    )
    bench.add_argument("--worker-model", metavar="MODEL", help="the workers' model, default: the configuration file's")
    bench.add_argument(
        "--worker-effort", metavar="EFFORT", help="the workers' effort, default: the configuration file's"
    )
    bench.add_argument(
        "--workers", type=int, metavar="N", help="workers at once per run, default: the configuration file's"
    )
    return top
