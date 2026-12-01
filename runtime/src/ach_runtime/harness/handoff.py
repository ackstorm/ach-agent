# SPDX-License-Identifier: Apache-2.0
"""Validated event metadata as `ACH_EVENT_*` names, for the hooks that run per event."""
from __future__ import annotations

import re
from typing import Any


_PRINTABLE = re.compile(r"[\x20-\x7e]{1,512}")
_REPO_PATH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*(?:/[A-Za-z0-9._][A-Za-z0-9._-]*)*")
_REPO_PATH_KEYS = frozenset({"project_path", "repo"})


def _event_value(key: str, value: Any) -> str | None:
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int | float):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return None
    if not _PRINTABLE.fullmatch(text):
        return None
    if key in _REPO_PATH_KEYS and (
        not _REPO_PATH.fullmatch(text) or ".." in text.split("/")
    ):
        return None
    return text


def _event_env(event: Any) -> dict[str, str]:
    """Project flat legacy context and validated adapter metadata into ACH_EVENT_* names."""
    env: dict[str, str] = {}

    def put(key: str, value: Any, *, name: str | None = None, validation_key: str | None = None) -> None:
        text = _event_value(validation_key or key, value)
        if text is not None:
            env[f"ACH_EVENT_{(name or key).upper()}"] = text

    context = event.context if isinstance(event.context, dict) else {}
    for key, value in context.items():
        if isinstance(key, str):
            put(key, value)

    gitlab = context.get("gitlab")
    if event.source == "gitlab" and isinstance(gitlab, dict):
        mapping = (
            ("projectId", "project_id", "PROJECT_ID"),
            ("projectPath", "project_path", "PROJECT_PATH"),
            ("mergeRequestIid", "mr_iid", "MR_IID"),
            ("issueIid", "issue_iid", "ISSUE_IID"),
            ("headSha", "head_sha", "HEAD_SHA"),
        )
        for key, validation_key, name in mapping:
            if key in gitlab:
                put(validation_key, gitlab[key], name=name, validation_key=validation_key)
        put("kind", event.type, name="KIND")
        if "mergeRequestIid" in gitlab:
            put("target_type", "mr", name="TARGET_TYPE")
        elif "issueIid" in gitlab:
            put("target_type", "issue", name="TARGET_TYPE")

    github = context.get("github")
    if event.source == "github" and isinstance(github, dict):
        if "repo" in github:
            put("repo", github["repo"], name="REPO")
        if "prNumber" in github:
            put("pr_number", github["prNumber"], name="PR_NUMBER")

    return env
