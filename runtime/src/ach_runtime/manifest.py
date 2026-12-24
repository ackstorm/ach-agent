# SPDX-License-Identifier: Apache-2.0
"""What `run` shares with the dev page: the local names, the TUI channel and the `dev.skills` folders."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

KEY_ENV = "ACH_KEY"
KEY_FILE_ENV = "ACH_KEY_FILE"  # set by the launcher, which keeps the file fresh
URL_ENV = "ACH_URL"
LOCAL_NAMESPACE = "local"
TUI_CHANNEL = "tui"
TUI_WORKSPACE = "tui"
TUI_SESSION = "tui"
TUI_TOKEN_ENV = "ACH_SECRET_TUI"
_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# The control looks a channel up when it runs an invocation, so `run`'s in-process warm-up
# needs this entry. Its webhook token is random per run and never leaves the process.
_TUI_CHANNEL: dict[str, Any] = {
    "name": TUI_CHANNEL,
    "type": "webhook",
    "source": "generic",
    "routing": {"workspaceKey": TUI_WORKSPACE, "sessionKey": TUI_SESSION},
    "webhook": {"auth": {"type": "header_token", "env": TUI_TOKEN_ENV, "header": "x-tui-token"}},
}


class ManifestError(ValueError):
    """A `dev.skills` entry is invalid."""


def local_skill_dirs(entries: list[dict[str, Any]], base_dir: Path) -> dict[str, Path]:
    """The `dev.skills` folders (`{name, path}`): copied into the context on every run.
    They never reach the wire config; production gets its skills elsewhere."""
    found: dict[str, Path] = {}
    for entry in entries:
        name = entry["name"]
        if not _SKILL_NAME.fullmatch(name):
            raise ManifestError(f"skills {name!r}: a lowercase name is required")
        if name in found:
            raise ManifestError(f"skills {name!r}: listed twice")
        path = (base_dir / entry["path"]).resolve()
        if not (path / "SKILL.md").is_file():
            raise ManifestError(f"skills {name!r}: no SKILL.md in {path}")
        found[name] = path
    return found
