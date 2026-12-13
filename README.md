# hrns

[![hrns: Engineered for autonomy.](assets/hrns.jpg)](assets/hrns.pdf)

hrns runs coding agents unattended, with as little structure as possible.

Queue a PRD with the requirements for the work. The agent decides how to build it. hrns holds the work when the subscription's allowance runs low and checks the result with tests the agent never sees.

hrns runs Claude Code, the Codex CLI or pi as they are, with one hook that shows the agent its limits. You get improvements from newer agents without changing hrns.

## Contents

- [What hrns adds](#what-hrns-adds)
- [Why it's built this way](#why-its-built-this-way)
- [Install](#install)
- [Quick start](#quick-start)
- [How a run works](#how-a-run-works)
- [Pacing the week](#pacing-the-week)
- [Skills](#skills)
- [Commands](#commands)
- [Files](#files)
- [Settings](#settings)
- [Coding agents](#coding-agents)
- [What hrns is not](#what-hrns-is-not)
- [An example](#an-example)
- [Contributing](#contributing)
- [Licence](#licence)

## What hrns adds

| | The agent on its own | With hrns |
| --- | --- | --- |
| Where it runs | In a terminal, until you close it | In `hrnsd`, a background service that survives logout and reboots |
| Working unattended | Stops when it thinks it's done or has a question | hrns resumes the agent until it says it's done. It reports questions as blockers |
| Usage limits | Stops at the limit and waits for you | Holds at your cap and resumes the same conversation when the window refills |
| Its budget | Can't see usage or time | Sees elapsed time and session and weekly usage |
| Deciding it's done | Judges its own work | Hidden acceptance tests, written from the PRD alone, run on a fresh clone |
| A backlog | One task per session | A queue of PRDs per project, several projects sharing one allowance |
| Helpers | Subagents end with the session | Workers on their own branches, held and resumed with the allowance |
| Knowing what happened | A transcript | A report per PRD: outcome, time, allowance used, checks, tokens, blockers |
| Whether a change helps | A guess | `hrns bench` builds the same app two ways and compares the scores |

## Why it's built this way

Harnesses add planners, step lists and review stages to cover for what models can't do yet. As models improve, those extra steps can start costing more than they save.

In Anthropic's tests, as reported in ["Unhobbling agent harnesses"](https://claude.dev/blog/unhobbling-agent-harnesses/):

- a verification step raised cost about 23%, and a reviewer on every tool call about 89%, with no gain in accuracy;
- an agent that couldn't see its real budget resolved 41% of tasks, and 100% when it could;
- a single agent with skills often beat a team of specialists.

In hrns, the lead has a shell, git and a database. It decides when to bring in workers. Use `hrns bench` to check whether findings like these hold for hrns.

Further reading:

- [Unhobbling agent harnesses](https://claude.dev/blog/unhobbling-agent-harnesses/)
- [How the coding agent team thinks about verification](https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/)
- [When to fold subagents into your main agent loop](https://claude.com/resources/articles/building-agents-when-to-fold-subagents-into-your-main-agent-loop)
- [Safely scaling multi-agent teams](https://claude.dev/blog/safely-scaling-multi-agent-teams-with-fable-5-2/)
- [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)
- [Harness design for long-running application development](https://www.anthropic.com/engineering/harness-design-long-running-apps)
- [The new rules of context engineering](https://claude.dev/blog/the-new-rules-of-context-engineering-for-claude-5-generation-models/)

## Install

hrns has only been tested on Linux. We expect most people to run it on a Linux virtual machine they can leave on after logging out.

On the VM, install [uv](https://docs.astral.sh/uv/) and a [supported coding agent](#coding-agents). Sign in to the agent as the same user who will run hrns, then install hrns and start its service.

```
uv tool install git+https://github.com/ccollicutt/hrns
hrns server install          # a systemd user service, enabled and lingering
```

The first start writes `~/.config/hrns/config.toml`. Upgrade with `uv tool upgrade hrns && systemctl --user restart hrns`. Agents pick up where they left off.

## Quick start

```
hrns project add shop --repo ~/code/shop
hrns prd add shop checkout.md # queued shop/checkout as PRD 1
hrns status                  # usage, every project, holds, what's next
hrns watch shop              # last 20 events, then live events
hrns log checkout lead       # the lead, as it works
hrns prd show checkout       # the report, when it's done
```

hrns runs a project's PRDs in order. Each starts from the main branch the previous run left behind. You can add PRDs while a run is in progress.

To leave a project working all week, use `--hours none`. hrns then paces it across the week.

### Give agents skills and reliable checks

You may spend most of your setup time writing skills and acceptance checks. A skill can show an agent how to build a test binary and run it on a Windows host. In `.hrns/checker.md`, name the tests that need that host and give the exact commands. Tell the checker to build from the checkout under test, use fresh fixtures and require a passing result. Have it report a setup failure if it can't reach the runner.

### Set up a project for repeatable checks

- Install the test tools and dependencies. If tests run remotely, verify that the hrns host can reach the test machine. Keep credentials in the runner's environment.
- Save the test script in the repo. Have it create and clean up its own fixtures and exit nonzero on failure. Try it from a fresh checkout using the hrns service account.
- Put the exact test command and any remote runner in `.hrns/checker.md` at the project root. Create this file on each hrns host.
- Add the project, queue a PRD, and check the first result with `hrns prd show PRD`.

## How a run works

1. A separate agent writes acceptance tests from the PRD and the project's checker instructions. The builders never see the checks.
2. One lead agent gets a short brief and builds the PRD in your repository. hrns resumes the lead if a turn ends without `hrns done`. After three turns with no progress, hrns marks the PRD as stuck.
3. If the lead wants help, `hrns spawn "TASK"` starts a worker on its own branch and worktree. The lead merges what it wants.
4. A hook shows the agents their limits every few minutes:
   > Elapsed 1h12m of 12h working time · session 64% of 90% cap, resets 03:30 UTC · weekly 31% (on pace for 90% by Mon 14 Dec 09:00 UTC)
5. hrns reads usage every 2 minutes. At a cap it starts nothing new. When the window refills, it resumes the same conversations and tells the agents how long they waited.
6. On `hrns done`, the hidden checks run once on a fresh clone. Failures go back to the lead, for 2 rounds by default. A check that fails and then passes is marked unreliable, and you get a notice.
7. `hrns prd show PRD` gives the report: outcome, time, allowance used, check results, tokens by model, skills loaded and blockers.

If a generated check explicitly reports a setup failure, hrns resumes its original checker once for that round. It reruns the repaired files on the same commit. Owner-supplied suites are maintained by the owner.

The agents share work through git and a sqlite database, `$HRNS_DB`, that they shape themselves. hrns has no messaging between agents.

### Run acceptance checks on another machine

1. Set up the runner on the hrns host and verify that it can reach the test machine. Keep credentials in the runner's environment.
2. In the project repository, create `.hrns/checker.md`. Say which checks require the remote machine and how to call the runner. For Windows, give the path to `win-run` and tell the checker to build from the check's clone, upload the executable and fixtures, and run the Windows assertions there.
3. For an undelivered PRD with checker-written tests that failed during setup, run `hrns prd repair-checks PRD`. The project must have a free PRD slot. hrns unpauses it and resumes the original checker with the updated instructions. Once the checker submits the repair, hrns reruns the checks on the commit that failed.

Watch progress with `hrns status` or `hrns log PRD checker`. The checker also gets these instructions when it first writes a project's checks.

## Pacing the week

All projects share one allowance. With pacing on (the default), hrns aims the account at a weekly target, 90% by the reset, and changes how many agents may run:

- behind the target, it allows `max_agents`;
- ahead of it, it allows fewer, and holds new work if far ahead;
- at the target or the session ceiling, it holds until the reset.

Running agents are never stopped. Your own use of the agent counts too. `hrns pace` shows the last 24 hours.

To work flat out up to a cap instead:

```toml
[account]
weekly_cap = 15        # at most 15% of the week, then wait for the reset

[pacing]
enabled = false
```

## Skills

hrns uses the coding agent's skills to give it instructions and tools for specific tasks. hrns has no plugin system of its own. A skill is a folder with a `SKILL.md` and, often, a script. The agent loads it when the work calls for it.

Use one to give agents knowledge they can't have (your build commands, recent library versions) or a tool (a script that tests on another machine or deploys to staging).

Project skills go in the repository's skills folder, for the lead and workers. User skills go in your user skills folder, for every agent.

The agent finds and chooses its own skills. See where each agent looks in [Coding agents](#coding-agents).

```markdown
---
name: windows-testing
description: Build for Windows and run programs or tests on the Windows test machine. Use when the work has to run on Windows.
---

Build with `cargo build --release --target x86_64-pc-windows-gnu`, then run it there:

    SKILLS/windows-testing/win-run --put target/x86_64-pc-windows-gnu/release/hello.exe -- hello.exe

Exit 125 means the machine side failed, not your program.
```

Tips:

- The description decides when a skill is used. Write it in the words a task would use.
- Leave out general advice the model already knows.
- Pass a command's exit code through, and use 125 for the script's own failures.
- Agents get the service's environment. Put secrets a skill needs in `~/.config/hrns/hrns.env`, never in the repository.

Short facts every agent needs go in the project's instructions file. Rules the project enforces belong in a check. To see if a skill helps, build the same PRD with and without it on `hrns bench`.

## Commands

```
hrns server install | server status | server logs [-f] | server stop
hrns config check | config show | config reload   # the configuration file
hrns account show                      # the caps in force and the latest usage
hrns project add shop --repo ~/shop [--branch main] [--priority N] [--agent NAME]
hrns project list | project pause shop | project resume shop
hrns prd add shop checkout.md [--checks HIDDEN_DIR] [--hours N|none] [--rounds N] [--first]
hrns prd list [shop] | prd show PRD | prd move PRD --before PRD2 | prd stop PRD | prd retry PRD
hrns status                            # account and pace, every project, holds, next PRDs
hrns pace                              # the week's pace: last 24 hours, session cost, changes
hrns watch [shop]                      # last 20 events, then live events
hrns log AGENT_ID | log PRD [ROLE]     # one agent's output, by number or PRD name
hrns bench BENCH --runs 3 --label L    # build a benchmark app and score it
    [--agent codex|pi] [--model M --effort E --worker-model M --worker-effort E] [--seed DIR|none] [--briefs DIR]
hrns help [COMMAND]
```

Use a project name or a unique prefix. Refer to a PRD by number, name, unique prefix, or `project/name`. With a PRD name alone, `hrns log shop/checkout` follows its newest running agent or, if none is running, its latest agent. Add a role to select a lead, checker, or worker.

To remove a project, wait until it has no running PRD, delete its table from the config file, and run `hrns config reload`. The repository and its records are kept.

In an agent's shell, use `hrns help COMMAND` for commands such as `spawn`, `workers`, and `done`.

## Files

| Where | What |
| --- | --- |
| `~/.local/share/hrns/` | The server's database, PRDs, checks, agent logs, reports |
| `~/.config/hrns/config.toml` | Settings |
| `~/.config/hrns/hrns.env` | Environment for the service, including secrets your skills need |
| `DIR/.hrns/` | Per project: `notes.db`, reports, worktrees. Excluded from git |

## Settings

Settings live in `~/.config/hrns/config.toml` (or `$HRNS_CONFIG`). Edit the file, then run `hrns config reload`.

- `hrns config check` checks the file without the server.
- `hrns config show` prints the settings in force and where each came from.
- A file with a bad line is rejected, and the old settings stay.
- New values apply to agents and PRDs started afterward.

On reload, hrns checks the latest attempt for each PRD title in each project. An attempt that ended out of allowance can be queued again if the project now uses a different agent, the effective weekly cap increased, or the configured time limit gives the PRD longer to finish. Startup also checks for a change of agent since the failed attempt. If a weekly hold would still outlast the retry's wall-clock limit, hrns leaves the attempt as it is. Reload reports the retries it queues. A paused project still needs to be resumed before its queue runs.

```toml
[account]
session_cap = 90
weekly_cap = 100                   # used when pacing is off
max_agents = 6
notify = "notify-send Hrns"        # run with each notice's text

[pacing]
enabled = true
target = 90                        # weekly percentage to have used by the reset
session_reserve = 10               # so no session goes past 90%

[defaults]                         # for every project unless it says otherwise
# agent = ...                      # the coding agent; values and default in Coding agents
# model = ...                      # the lead and the check writer; default: the agent's own
# worker_model = ...               # workers; defaults to model
effort = "high"                    # passed to the agent as is
worker_effort = "high"             # defaults to effort
workers = 3
hours = 12                         # or "none": no working-time limit
rounds = 2
on_failure = "pause"               # use "continue" to start the next PRD after a failure

[projects.shop]
repo = "~/code/shop"
branch = "main"
priority = 1
```

Environment variables for the service go in `~/.config/hrns/hrns.env`:

| Variable | Default | Sets |
| --- | --- | --- |
| `HRNS_USAGE_INTERVAL` | 120 s | How often usage is read |
| `HRNS_CHECK_TIMEOUT` | 600 | The timeout for each hidden check |
| `HRNS_HOOK_INTERVAL` | 300 | How often the limits line is shown |
| `HRNS_HOME` | `~/.local/share/hrns` | The server's data directory |
| `HRNS_CLAUDE`, `HRNS_CODEX`, `HRNS_PI` | `claude`, `codex`, `pi` | The agent programs to run |

## Coding agents

Each project runs one of three coding agents, for its lead, workers and check writer alike. Set `agent` in `[defaults]` or a project's table, or pass `--agent` to `hrns project add` or `hrns bench`.

| | Claude Code | Codex CLI | pi |
| --- | --- | --- | --- |
| `agent` setting | `claude` (the default) | `codex` | `pi` |
| Models | Claude, on a Claude subscription | OpenAI's, on a ChatGPT subscription | Any provider's, including one on your own network |
| Sign in | `claude /login` | `codex login` | `pi auth login PROVIDER` |
| Paced by | The session and weekly windows | The windows Codex reports | Not paced (below) |
| Project skills folder | `.claude/skills/` | `.agents/skills/` | `.agents/skills/` |
| User skills folder | `~/.claude/skills/` | `~/.codex/skills/` | `~/.pi/agent/skills/` |
| Instructions file | `CLAUDE.md` | `AGENTS.md` | `AGENTS.md` |

Each agent runs its own default model unless you set `model` (and `worker_model`) in `[defaults]` or a project's table. For pi, name the provider first: `model = "anthropic/claude-sonnet-5-5"`.

hrns tracks usage and applies holds and pacing separately for each agent account. `[pacing]` provides the defaults. Use a `[pacing.codex]` table to override them for Codex.

```toml
[pacing.codex]
target = 50          # aim Codex at half its week
```

pi reports no allowance, so hrns doesn't pace it. Only `max_agents` limits it, and the provider's own spending limits are the only cap.

## What hrns is not

- Coding agents write the code. hrns orchestrates their work by managing the queue, pacing runs against usage limits, and running acceptance checks.
- It isn't sandboxed. Agents run as you, with every permission prompt skipped, so run it somewhere that's acceptable.
- It uses one account per agent per server.
- It isn't a process framework. When a run goes wrong, the fix is usually a better brief, skill or check. Another stage rarely helps.

## An example

A PRD is a Markdown file of numbered requirements. `checkout.md`:

```
# Checkout

1. `cart.py` has `total(items)`, which adds the items' prices and the tax in `tax.py`.
2. An empty cart totals 0.
3. `python -m shop.checkout cart.json` prints the total to two decimal places.
```

Queue it and watch:

```
$ hrns prd add shop checkout.md
queued shop/checkout as PRD 1

$ hrns watch shop
19:36:02 prd_started [shop PRD 1]: PRD 1 checkout started on main at 611ce06728
19:41:40 spawn [shop PRD 1]: worker 3 requested: add tax rates in tax.py
19:54:13 worker_finished [shop PRD 1]: worker 3 finished: Added tax.py with the tax rate.
20:07:55 check_result [shop PRD 1]: check round 1: 5 of 5 passed
20:07:55 prd_ended [shop PRD 1]: PRD 1 checkout ended: delivered (every check passed in round 1)
```

Then `hrns prd show checkout` prints the report. It's also saved in `~/code/shop/.hrns/reports/`.

## Contributing

Pull requests are unlikely to be accepted. I built hrns around how I work, so feel free to fork it and change it to suit you. Report bugs at [github.com/ccollicutt/hrns](https://github.com/ccollicutt/hrns).

## Licence

MIT. See [LICENSE](LICENSE).
