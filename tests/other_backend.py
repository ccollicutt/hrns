# pyright: basic
"""A test-only backend: Claude Code's, but started with another command and read in another line format.

`fake_other.py` runs the fake `claude` and rewrites each stream-json line as `KIND<TAB>JSON`."""

import json
import sys
from pathlib import Path

from hrns.backends import event
from hrns.backends.claude import Claude

FAKE_OTHER = Path(__file__).resolve().parent / "fake_other.py"


class Other(Claude):
    name = "other"

    def command(self, model, effort, brief, prompt, session=None):
        return [
            sys.executable,
            str(FAKE_OTHER),
            *(["--model", model] if model else []),
            "--effort",
            effort,
            "--brief",
            str(brief),
            *(["--session", session] if session else []),
            "--",
            prompt,
        ]

    def parse(self, line):
        kind, _, data = line.partition("\t")
        if kind not in ("session", "tool", "skill", "text", "usage", "result"):
            return [event("other", line=line.strip())] if line.strip() else []
        return [event(kind, **json.loads(data))]
