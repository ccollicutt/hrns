# pyright: basic
"""hrnsd with the test-only backend registered, for PRD-08 acceptance check 4. The server code is unchanged."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from other_backend import Other  # noqa: E402

from hrns import backends  # noqa: E402

backends.BACKENDS["other"] = Other()

from hrns.server import main  # noqa: E402

sys.exit(main())
