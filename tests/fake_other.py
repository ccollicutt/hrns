#!/usr/bin/env python3
# pyright: basic
"""The other agent for PRD-08's test backend: runs the fake `claude` and prints its stream in another format."""

import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
prompt = args[args.index("--") + 1]
options = dict(zip(args[: args.index("--")][::2], args[: args.index("--")][1::2], strict=True))
claude = [
    sys.executable,
    str(Path(__file__).resolve().parent / "fake_claude.py"),
    "-p",
    "--output-format",
    "stream-json",
    "--verbose",
    *(["--model", options["--model"]] if "--model" in options else []),
    "--effort",
    options["--effort"],
    "--append-system-prompt-file",
    options["--brief"],
    "--permission-mode",
    "bypassPermissions",
    *(["--resume", options["--session"]] if "--session" in options else []),
    prompt,
]
with open(os.environ["FAKE_LOG"] + ".other", "a") as log:
    log.write(json.dumps({"args": args}) + "\n")
process = subprocess.Popen(claude, stdout=subprocess.PIPE, text=True)
for line in process.stdout or []:
    try:
        data = json.loads(line)
    except ValueError:
        print(line, end="", flush=True)
        continue
    if data.get("session_id"):
        print("session\t" + json.dumps({"id": data["session_id"]}), flush=True)
    if data.get("type") == "assistant":
        for block in data["message"].get("content", []):
            if block.get("type") == "tool_use":
                print("tool\t" + json.dumps({"name": block["name"]}), flush=True)
            elif block.get("type") == "text":
                print("text\t" + json.dumps({"text": block["text"]}), flush=True)
        usage = data["message"].get("usage", {})
        print(
            "usage\t"
            + json.dumps(
                {
                    "input": usage.get("input_tokens", 0),
                    "output": usage.get("output_tokens", 0),
                    "cache_read": 0,
                    "cache_write": 0,
                }
            ),
            flush=True,
        )
    elif data.get("type") == "result":
        usage = data.get("usage", {})
        print(
            "result\t"
            + json.dumps(
                {
                    "text": data["result"],
                    "is_error": data["is_error"],
                    "usage": {
                        "input": usage.get("input_tokens", 0),
                        "output": usage.get("output_tokens", 0),
                        "cache_read": usage.get("cache_read_input_tokens", 0),
                        "cache_write": 0,
                    },
                }
            ),
            flush=True,
        )
sys.exit(process.wait())
