"""Route socket operations after the daemon has checked the agent token."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from ..protocol import Result
from ..store import AgentRow
from . import agent, owner
from .support import Refused

if TYPE_CHECKING:
    from .daemon import Server

# These keys preserve the socket's historical normalization of dots and hyphens.
OWNER: dict[str, Callable[["Server", dict[str, Any]], Result | Coroutine[Any, Any, Result]]] = {
    "ping": owner.op_ping,
    "shutdown": owner.op_shutdown,
    "account_show": owner.op_account_show,
    "config_reload": owner.op_config_reload,
    "config_show": owner.op_config_show,
    "project_add": owner.op_project_add,
    "project_list": owner.op_project_list,
    "project_pause": owner.op_project_pause,
    "project_resume": owner.op_project_resume,
    "project_remove": owner.op_project_remove,
    "prd_add": owner.op_prd_add,
    "prd_list": owner.op_prd_list,
    "prd_show": owner.op_prd_show,
    "prd_preview": owner.op_prd_preview,
    "prd_move": owner.op_prd_move,
    "prd_remove": owner.op_prd_remove,
    "prd_stop": owner.op_prd_stop,
    "prd_retry": owner.op_prd_retry,
    "prd_repair_checks": owner.op_prd_repair_checks,
    "status": owner.op_status,
    "pace": owner.op_pace,
    "log": owner.op_log,
}
AGENT: dict[str, Callable[["Server", dict[str, Any], AgentRow], Result]] = {
    "spawn": agent.op_spawn,
    "workers": agent.op_workers,
    "check_output": agent.op_check_output,
    "done": agent.op_done,
    "report": agent.op_report,
    "limits": agent.op_limits,
    "checks_ready": agent.op_checks_ready,
}


async def dispatch(server: "Server", op: str, args: dict[str, Any], caller: AgentRow | None) -> Result:
    key = op.replace(".", "_").replace("-", "_")
    if (agent_handler := AGENT.get(key)) is not None:
        if caller is None:
            # Preserve the error returned to clients sending an agent operation without a token.
            raise TypeError(f"{agent_handler.__name__}() missing 1 required positional argument: 'agent'")
        return agent_handler(server, args, caller)
    if (owner_handler := OWNER.get(key)) is not None:
        result = owner_handler(server, args)
        if asyncio.iscoroutine(result):
            return await result
        return result
    raise Refused(f"unknown request {op}")
