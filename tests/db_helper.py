"""Point the agent's SQLite database at a fresh temp file for one test."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch


def use_temp_db(test) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / "agent.db"
    p = patch.dict(os.environ, {"MY_AGENT_DB": str(path)})
    p.start()
    test.addCleanup(p.stop)
    return path
