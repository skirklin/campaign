"""Which code is running: the commit it was built from, and when this process started.

The image bakes the commit in at build time (CAMPAIGN_COMMIT, from the
Dockerfile's COMMIT build argument). Run from a checkout, it's read from git,
with "-dirty" when there are uncommitted changes.
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Any

STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


@cache
def commit() -> str | None:
    """The full commit hash this code was built from, or None when nothing says."""
    if baked := os.environ.get("CAMPAIGN_COMMIT", "").strip():
        return baked
    try:
        out = subprocess.run(
            ["git", "describe", "--always", "--dirty", "--abbrev=40"],
            cwd=Path(__file__).parent, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def version_info(schema_version: int) -> dict[str, Any]:
    """What's running, for /healthz and the MCP server_version tool."""
    return {"commit": commit(), "schema_version": schema_version, "started_at": STARTED_AT}
