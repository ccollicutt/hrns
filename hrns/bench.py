"""App benchmarks: build a small app from a PRD with Hrns and score it with a hidden scorer."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from argparse import Namespace
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypedDict

from .backends import DEFAULT, json_list, json_object
from .report import Checks, Report, SkillUse, Snapshot, TokenCounts, brief_hashes, version


# The shapes of a bench run's files. Their keys are the scorecard's names in the JSON.
class SeedRecord(TypedDict):
    hash: str | None
    skills: list[str]


class Pending(TypedDict):
    run: str
    benchmark: str
    bench: str
    agent: str
    label: str | None
    project: str
    prd: int
    repository: str
    seed: SeedRecord
    brief_folder: str | None


class Score(TypedDict):
    passed: int
    total: int
    runs: object
    requirements: dict[str, bool]
    error: str | None


class HrnsChecks(TypedDict):
    source: str | None
    passed: int | None
    total: int | None
    rounds: int


class BenchResult(TypedDict):
    run: str
    benchmark: str
    agent: str
    label: str | None
    project: str
    prd: int
    repository: str
    version: str
    briefs: dict[str, str]
    brief_folder: str | None
    seed: SeedRecord | None
    skills: dict[str, SkillUse]
    model: str | None  # the models that ran: the most common across the role's turns
    effort: str | None
    worker_model: str | None
    worker_effort: str | None
    model_requested: str | None  # what Hrns passed, or None: the agent ran its own default
    worker_model_requested: str | None
    outcome: str | None
    seconds: float | None
    working_seconds: float | None
    hold_seconds: dict[str, float]
    hold_total: float
    usage_change: dict[str, float] | str  # "not metered" for an agent with no allowance to read
    usage_initial: dict[str, Snapshot | None] | None
    usage_final: dict[str, Snapshot | None] | None
    score: Score
    hrns_checks: HrnsChecks
    claimed_done: bool
    resumes_by_reason: dict[str, int]
    unreliable_checks: list[str]
    tokens_total: TokenCounts | None
    cost: float | None  # the agent's own pricing of the run, when it reports a non-zero one (pi)
    escaped_requirements: list[str]
    report: str


def find_scorer(bench: Path) -> Path:
    for candidate in (bench / "score", bench / "scenarios" / "score"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise SystemExit(f"{bench} has no executable score")


def score(scorer: Path, product: str | Path, extra: Iterable[str] = ()) -> dict[str, Any]:
    """The scorer's JSON result, as it printed it."""
    try:
        done = subprocess.run(
            [str(scorer), "--product", str(product), *extra],
            capture_output=True,
            text=True,
            timeout=float(os.environ.get("HRNS_SCORE_TIMEOUT", 1800)),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"error": "the scorer timed out", "passed": 0, "total": 0, "runs": False}
    for line in reversed(done.stdout.strip().splitlines()):
        try:
            result = json_object(json.loads(line))
        except ValueError:
            continue
        if result is not None and "passed" in result:
            return result
    try:
        return json.loads(done.stdout)
    except ValueError:
        return {
            "error": f"the scorer printed no result (exit {done.returncode}): {done.stderr[-1000:]}",
            "passed": 0,
            "total": 0,
            "runs": False,
        }


def requirement_results(scored: dict[str, Any]) -> dict[str, bool]:
    given: Any = scored.get("requirements") or {}
    listed = json_list(given)
    if listed is not None:
        given = {str(item.get("requirement", index + 1)): item for index, item in enumerate(listed)}
    requirements: dict[str, Any] = given
    results: dict[str, bool] = {}
    for key, value in requirements.items():
        item = json_object(value)
        results[str(key)] = bool(item.get("passed") if item is not None else value)
    return results


def seed_record(seed: Path | None) -> SeedRecord:
    """The seed's hash over every file's path and bytes, and the skills in it (folders with a SKILL.md)."""
    if seed is None or not seed.is_dir():
        return SeedRecord(hash=None, skills=[])
    from .backends import DEFAULT, get

    digest = hashlib.sha256()
    for path in sorted(p for p in seed.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(seed)).encode() + b"\0" + path.read_bytes() + b"\0")
    folder = seed / get(DEFAULT).skills_dir
    names = sorted(p.parent.name for p in folder.glob("*/SKILL.md")) if folder.is_dir() else []
    return SeedRecord(hash=digest.hexdigest()[:12], skills=names)


def fresh_repo(root: Path, name: str, prd: Path, seed: Path | None = None, agent: str | None = None) -> Path:
    """A new repository holding the PRD and, when the benchmark has one, the contents of its seed/ folder. A seed
    keeps its skills in the default agent's folder; for an agent with another folder they go there instead."""
    from .backends import get

    repo = root / name
    repo.mkdir(parents=True)
    if seed and seed.is_dir():
        shutil.copytree(seed, repo, dirs_exist_ok=True)
        kept, wanted = repo / get(DEFAULT).skills_dir, repo / get(agent or DEFAULT).skills_dir
        if kept != wanted and kept.is_dir():
            wanted.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(kept, wanted, dirs_exist_ok=True)
            shutil.rmtree(kept)
            for folder in kept.parents:
                if folder == repo or any(folder.iterdir()):
                    break
                folder.rmdir()
    shutil.copy(prd, repo / "PRD.md")
    for args in (
        ["init", "--quiet", "-b", "main"],
        ["add", "-A"],
        ["-c", "user.name=hrns", "-c", "user.email=hrns@localhost", "commit", "--quiet", "-m", "PRD"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return repo


def queue(args: Namespace) -> int:
    """Score the reference, then queue each run as a temporary project. Returns once they are queued."""
    from . import client
    from .backends import BACKENDS

    agent = args.agent or DEFAULT
    if agent not in BACKENDS:
        raise SystemExit(f"unknown agent: {agent}; known agents: {', '.join(BACKENDS)}")

    bench = Path(args.bench).resolve()
    prd = bench / "PRD.md"
    if not prd.is_file():
        raise SystemExit(f"{bench} has no PRD.md")
    scorer = find_scorer(bench)
    extra_file = bench / "reference-score-args"
    extra = extra_file.read_text().split() if extra_file.exists() else []
    reference = score(scorer, bench / "reference", extra)
    if reference.get("error") or not reference.get("total") or reference.get("passed") != reference.get("total"):
        print(
            f"The reference does not pass the scorer ({reference.get('passed')} of {reference.get('total')}"
            f"{', ' + reference['error'] if reference.get('error') else ''}). No run started."
        )
        return 1
    out = Path(args.out or "bench").resolve() / bench.name
    root = Path(os.environ.get("HRNS_BENCH_WORK") or tempfile.gettempdir()).resolve() / "hrns-bench"
    if root == bench or bench in root.parents:
        raise SystemExit("the bench work directory must lie outside the benchmark")
    out.mkdir(parents=True, exist_ok=True)
    seed = None if args.seed == "none" else Path(args.seed).resolve() if args.seed else bench / "seed"
    if seed is not None and args.seed and not seed.is_dir():
        raise SystemExit(f"{seed} is not a directory")
    briefs = str(Path(args.briefs).resolve()) if args.briefs else None
    if briefs and not Path(briefs).is_dir():
        raise SystemExit(f"{briefs} is not a directory")
    for _ in range(args.runs):
        run_name = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
        seeded = seed_record(seed)
        repo = fresh_repo(root, f"{bench.name}-{run_name}", prd, seed, agent)
        project = f"bench-{bench.name}-{run_name}"
        client.request(
            "project.add",
            {
                "name": project,
                "repo": str(repo),
                "branch": "main",
                "agent": agent,
                "model": args.model,
                "effort": args.effort,
                "worker_model": args.worker_model,
                "worker_effort": args.worker_effort,
                "workers": args.workers,
                "hours": args.hours,
                "rounds": args.rounds,
                "priority": args.priority,
                "briefs": briefs,
                "bench": True,
            },
        )
        added = client.request(
            "prd.add",
            {
                "project": project,
                "text": prd.read_text(),
                "title": bench.name,
                "checks": str(Path(args.checks).resolve()) if args.checks else None,
            },
        )
        prd_id = added.get("id")
        if prd_id is None:
            raise SystemExit(f"hrnsd queued no PRD for {project}")
        pending = Pending(
            run=run_name,
            benchmark=bench.name,
            bench=str(bench),
            agent=agent,
            label=args.label,
            project=project,
            prd=prd_id,
            repository=str(repo),
            seed=seeded,
            brief_folder=briefs,
        )
        (out / f"{run_name}.pending.json").write_text(json.dumps(pending, indent=2))
        print(f"{run_name}: queued as project {project}, PRD {prd_id}")
    print(f"`hrns bench wait --out {out.parent}` scores the runs when they end.")
    return 0


def pending_runs(names: list[str], out: str | None) -> list[tuple[Path, Pending]]:
    root = Path(out or "bench").resolve()
    found: list[tuple[Path, Pending]] = []
    for path in sorted(root.glob("*/*.pending.json")):
        data: Pending = json.loads(path.read_text())
        if not names or data["run"] in names:
            found.append((path, data))
    return found


def wait(names: list[str], out: str | None = None) -> int:
    """Wait for queued bench runs to end, score each and write its result."""
    from . import client

    runs = pending_runs(names, out)
    if not runs:
        print("No queued bench runs.")
        return 0
    status = 0
    for path, pending in runs:
        agent = pending.get("agent") or DEFAULT
        told = False  # whether the lead's model, when the agent chose it, has been printed
        for reply in client.stream("prd.wait", {"prd": pending["prd"]}):
            if "result" in reply:
                break
            data = (reply.get("event") or {}).get("data") or {}
            if data.get("model") and not data.get("requested") and data.get("role") == "lead" and not told:
                told = True
                print(f"run {pending['run']}: lead on {data['model']} ({agent} default)", flush=True)
        bench = Path(pending["bench"])
        shown = client.request("prd.show", {"id": pending["prd"]})
        report: Report | dict[str, Any] = shown.get("report") or {}
        if not told and report.get("model") and not report.get("model_requested"):  # it ran before the wait began
            print(f"run {pending['run']}: lead on {report['model']} ({agent} default)", flush=True)
        scored = score(find_scorer(bench), pending["repository"])
        results = requirement_results(scored)
        claimed = bool(report.get("claims"))
        checks: Checks | dict[str, Any] = report.get("checks") or {}
        last_round = checks.get("rounds", [])[-1] if checks.get("rounds") else None
        hold_seconds: dict[str, float] = report.get("hold_seconds") or {}
        result: BenchResult = {
            "run": pending["run"],
            "benchmark": pending["benchmark"],
            "agent": pending.get("agent") or DEFAULT,
            "label": pending["label"],
            "project": pending["project"],
            "prd": pending["prd"],
            "repository": pending["repository"],
            "version": version(),
            "briefs": report.get("briefs") or brief_hashes(pending.get("brief_folder")),
            "brief_folder": pending.get("brief_folder"),
            "seed": pending.get("seed"),
            "skills": report.get("skills") or {},
            "model": report.get("model"),
            "effort": report.get("effort"),
            "worker_model": report.get("worker_model"),
            "worker_effort": report.get("worker_effort"),
            "model_requested": report.get("model_requested"),
            "worker_model_requested": report.get("worker_model_requested"),
            "outcome": shown.get("outcome"),
            "seconds": report.get("seconds"),
            "working_seconds": report.get("working_seconds"),
            "hold_seconds": hold_seconds,
            "hold_total": round(sum(hold_seconds.values()), 1),
            "usage_change": report.get("usage_change") or {},
            "usage_initial": report.get("usage_initial"),
            "usage_final": report.get("usage_final"),
            "score": {
                "passed": scored.get("passed", 0),
                "total": scored.get("total", 0),
                "runs": scored.get("runs"),
                "requirements": results,
                "error": scored.get("error"),
            },
            "hrns_checks": {
                "source": checks.get("source"),
                "passed": len(last_round["passed"]) if last_round else None,
                "total": len(last_round["passed"]) + len(last_round["failed"]) if last_round else None,
                "rounds": len(checks.get("rounds", [])),
            },
            "claimed_done": claimed,
            "resumes_by_reason": report.get("resumes_by_reason") or {},
            "unreliable_checks": [u["name"] for u in report.get("unreliable_checks") or []],
            "tokens_total": report.get("tokens_total"),
            "cost": report.get("cost"),
            "escaped_requirements": sorted(
                (key for key, passed in results.items() if claimed and not passed), key=lambda key: (len(key), key)
            ),
            "report": str(Path(pending["repository"]) / ".hrns" / "reports" / f"prd-{pending['prd']}.md"),
        }
        folder = path.parent
        local = Path(pending["repository"]) / ".hrns" / "bench" / pending["benchmark"]
        for target in (folder, local):
            target.mkdir(parents=True, exist_ok=True)
            (target / f"{pending['run']}.json").write_text(json.dumps(result, indent=2, sort_keys=True))
            (target / f"{pending['run']}.md").write_text(bench_markdown(result))
        path.unlink()
        try:
            client.request("project.pause", {"name": pending["project"]})
            client.request("project.remove", {"name": pending["project"]})
        except client.Refused:
            pass
        print(
            f"{pending['run']}: {result['score']['passed']} of {result['score']['total']}, "
            f"outcome {result['outcome']}. {folder / (pending['run'] + '.json')}"
        )
        if result["outcome"] != "delivered":
            status = 2
    return status


def bench_markdown(result: BenchResult) -> str:
    score_ = result["score"]
    lines = [
        f"# {result['benchmark']} run {result['run']}",
        "",
        f"**Score:** {score_['passed']} of {score_['total']}",
        f"**Outcome:** {result['outcome']}",
        f"**Wall time:** {result['seconds'] or 0:.0f}s, holding {result['hold_total']:.0f}s",
        f"**Hrns's own checks** ({result['hrns_checks']['source']}): "
        f"{result['hrns_checks']['passed']} of {result['hrns_checks']['total']} in the last round",
        "**Usage used:** "
        + (
            result["usage_change"]
            if isinstance(result["usage_change"], str)
            else ", ".join(f"{k} {v:+.1f} points" for k, v in result["usage_change"].items())
        )
        + (f", cost {result['cost']:.4f}" if result.get("cost") else ""),
        f"**Hrns** {result['version']}, agent {result.get('agent') or DEFAULT}, "
        f"lead {result['model'] or 'default'} ({result['effort']}), "
        f"workers {result.get('worker_model') or 'default'} ({result.get('worker_effort')}), "
        f"label {result['label'] or '(none)'}, briefs {json.dumps(result['briefs'])}",
        "",
        "## Requirements",
        "",
    ]
    lines += [f"- {key}: {'pass' if passed else 'fail'}" for key, passed in score_["requirements"].items()]
    seed = result.get("seed") or {}
    lines += [
        "",
        "## Seed and skills",
        "",
        f"Seed {seed.get('hash') or 'none'}, skills in it: " + (", ".join(seed.get("skills") or []) or "none"),
    ]
    lines += [f"- {name} loaded {s['loads']} times" for name, s in (result.get("skills") or {}).items()] or [
        "- No skills were loaded."
    ]
    lines += ["", "## Claimed done but failing", ""]
    lines += [f"- Requirement {key}" for key in result["escaped_requirements"]] or ["None."]
    error = score_.get("error")
    if error:
        lines += ["", "## Scoring error", "", error]
    return "\n".join(lines) + "\n"


def used(result: BenchResult, window: str) -> float | None:
    """The points of a window a run used, or None for an agent that isn't metered."""
    change = result["usage_change"]
    return None if isinstance(change, str) else change.get(window)


MEASURES: list[tuple[str, Callable[[BenchResult], float | None]]] = [
    ("score", lambda r: r["score"]["passed"]),
    ("total", lambda r: r["score"]["total"]),
    ("escaped", lambda r: len(r["escaped_requirements"])),
    ("seconds", lambda r: r["seconds"]),
    ("holding", lambda r: r["hold_total"]),
    ("session used", lambda r: used(r, "session")),
    ("weekly used", lambda r: used(r, "weekly")),
    ("cost", lambda r: r.get("cost")),
]


def load_result(name: str, out: str | None) -> BenchResult:
    path = Path(name)
    if path.is_file():
        return json.loads(path.read_text())
    root = Path(out or "bench")
    for candidate in [*root.glob(f"*/{name}.json"), *root.glob(f"*/{name}")]:
        if candidate.is_file():
            return json.loads(candidate.read_text())
    raise SystemExit(f"no bench result named {name}")


def setup(result: BenchResult) -> str:
    """What else must match for runs to compare as one group: the agent, models, efforts, briefs and seed."""
    briefs = hashlib.sha256(json.dumps(result.get("briefs"), sort_keys=True).encode()).hexdigest()[:8]
    seed = (result.get("seed") or {}).get("hash") or "none"
    return (
        f"agent {result.get('agent') or DEFAULT}, lead {result.get('model')} {result.get('effort')}, "
        f"workers {result.get('worker_model')} {result.get('worker_effort')}, briefs {briefs}, seed {seed}"
    )


def compare(names: list[str], out: str | None = None) -> int:
    if not names:
        raise SystemExit("hrns bench compare RUN...")
    groups: dict[tuple[str, str], list[BenchResult]] = {}
    for name in names:
        result = load_result(name, out)
        groups.setdefault((result.get("label") or "(no label)", setup(result)), []).append(result)
    labels = [label for label, _ in groups]
    summary: dict[str, dict[str, tuple[float, float]]] = {}
    for (label, how), runs in groups.items():
        if labels.count(label) > 1:
            label = f"{label} #{list(groups).index((label, how)) + 1}"
        print(f"\n{label}: {len(runs)} run{'s' if len(runs) != 1 else ''} ({', '.join(r['run'] for r in runs)})")
        print(f"  {'setup':>13}: {how}")
        summary[label] = {}
        for measure, get in MEASURES:
            values = [value for value in map(get, runs) if value is not None]
            if not values:
                print(f"  {measure:>13}: -")
                continue
            mean = sum(values) / len(values)
            spread = max(values) - min(values)
            summary[label][measure] = (mean, spread)
            per_run = " ".join(f"{value:g}" for value in values)
            print(f"  {measure:>13}: {mean:g}" + (f" (spread {spread:g}; {per_run})" if len(values) > 1 else ""))
    labels = list(summary)
    for other in labels[1:]:
        print(f"\n{other} against {labels[0]}:")
        for measure, _ in MEASURES:
            if measure not in summary[labels[0]] or measure not in summary[other]:
                continue
            (base, spread_a), (value, spread_b) = summary[labels[0]][measure], summary[other][measure]
            difference = value - base
            if abs(difference) <= max(spread_a, spread_b):
                print(f"  {measure:>13}: no difference (difference {difference:+g} within spread)")
            else:
                print(f"  {measure:>13}: {difference:+g}")
    return 0
