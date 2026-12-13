"""Talking to hrnsd: one JSON request per line on its Unix socket."""

import json
import os
import socket
from collections.abc import Iterator
from typing import Any

from .protocol import Reply, Request, Result
from .store import socket_path


class NotRunning(Exception):
    pass


class Refused(Exception):
    pass


def _connect() -> socket.socket:
    path = socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(path))
    except OSError as error:
        sock.close()
        if not isinstance(error, (FileNotFoundError, ConnectionRefusedError)):
            raise
        raise NotRunning(
            f"hrnsd is not running at {path} ({error.strerror}). Start it with `hrns server install`, or run `hrnsd`."
        ) from None
    return sock


def _send(sock: socket.socket, op: str, args: dict[str, Any] | None) -> None:
    request: Request = {"op": op, "args": args or {}}
    if os.environ.get("HRNS_AGENT"):
        request["agent"] = os.environ["HRNS_AGENT"]
    sock.sendall((json.dumps(request) + "\n").encode())


def request(op: str, args: dict[str, Any] | None = None) -> Result:
    """Send one request and return its result; raises Refused with the server's message."""
    with _connect() as sock:
        _send(sock, op, args)
        with sock.makefile("r", encoding="utf-8") as replies:
            line = replies.readline()
    if not line:
        raise Refused("hrnsd closed the connection without a reply")
    reply: Reply = json.loads(line)
    if not reply.get("ok"):
        raise Refused(reply.get("error", "refused"))
    return reply.get("result") or {}


def stream(op: str, args: dict[str, Any] | None = None) -> Iterator[Reply]:
    """Send a request and yield each reply line (events, then possibly a final result)."""
    with _connect() as sock:
        _send(sock, op, args)
        with sock.makefile("r", encoding="utf-8") as replies:
            for line in replies:
                reply: Reply = json.loads(line)
                if not reply.get("ok", True):
                    raise Refused(reply.get("error", "refused"))
                if reply.get("streaming"):
                    continue
                yield reply
