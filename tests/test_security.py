# pyright: basic
"""The two security fixes: column names are checked before they reach SQL, and HRNS_USAGE_URL is https or local."""

import json
import os
import re
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Harness  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns.backends import UsageError  # noqa: E402
from hrns.backends.claude import Claude, usage_url  # noqa: E402

URL_MESSAGE = "HRNS_USAGE_URL must be https, or http to localhost"


class Security(Harness):
    def test_column_names_are_checked(self):
        self.start_server()
        self.project("shop")
        self.hrns_ok("project", "pause", "shop")
        prd = self.add_prd("shop", "a")
        self.stop_server()
        database = self.home / "hrns.db"

        def dump():
            db = sqlite3.connect(str(database))
            try:
                return list(db.iterdump())
            finally:
                db.close()

        environment = {key: self.env[key] for key in ("HRNS_HOME", "HRNS_SOCKET", "HRNS_CONFIG")}
        with mock.patch.dict(os.environ, environment):
            from hrns.server import Server

            server = Server()
            before = dump()
            with self.assertRaises(ValueError):
                server.set_prd(prd, **{"state=1; --": "x"})
            with self.assertRaises(ValueError):
                server.set_agent(1, **{"state='x' WHERE 1=1; --": "y"})
            self.assertEqual(dump(), before, "the database is unchanged")
            server.set_prd(prd, title="renamed")
            self.assertEqual(server.db.execute("SELECT title FROM prds WHERE id=?", (prd,)).fetchone()[0], "renamed")
            server.db.close()

    def test_usage_url_is_checked(self):
        body = {
            "five_hour": {"utilization": 33, "resets_at": time.time() + 3600},
            "seven_day": {"utilization": 44, "resets_at": time.time() + 86400},
        }
        local = self.tmp / "usage.json"
        local.write_text(json.dumps(body))
        self.start_server({"HRNS_USAGE_URL": f"file://{local}"})
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM usage WHERE error IS NOT NULL").fetchone())
        rows = self.db().execute("SELECT * FROM usage").fetchall()
        self.assertTrue(rows)
        self.assertEqual({row["error"] for row in rows}, {URL_MESSAGE}, "every reading failed with the message")
        self.assertEqual(self.usage.requests, [], "nothing went to the real endpoint either")
        self.assertIn(URL_MESSAGE, self.hrns_ok("status"))
        self.stop_server()

        self.start_server()  # the tests' http://127.0.0.1:PORT endpoint
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM usage WHERE percent=10 AND error IS NULL").fetchone())
        self.assertTrue(self.usage.requests)

        with (
            mock.patch.dict(
                os.environ, {"HRNS_USAGE_URL": "file:///etc/passwd", "CLAUDE_CONFIG_DIR": str(self.config)}
            ),
            self.assertRaisesRegex(UsageError, re.escape(URL_MESSAGE)),
        ):
            Claude().allowance()
        for url in ("https://api.anthropic.com/api/oauth/usage", "http://127.0.0.1:8123/usage", "http://localhost/u"):
            with mock.patch.dict(os.environ, {"HRNS_USAGE_URL": url}):
                self.assertEqual(usage_url(), url)
        for url in ("file:///etc/passwd", "http://example.com/usage", "ftp://127.0.0.1/x", "http://127.0.0.2.x/u"):
            with mock.patch.dict(os.environ, {"HRNS_USAGE_URL": url}), self.assertRaises(UsageError):
                usage_url()


if __name__ == "__main__":
    unittest.main()
