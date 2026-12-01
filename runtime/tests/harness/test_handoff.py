# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from ach_runtime.channels.event import Event
from ach_runtime.harness.handoff import _event_env


def test_event_env_projects_legacy_github_names() -> None:
    event = Event("github-delivery", "github-review", "pull_request", "github",
                  context={"github": {"repo": "team/service", "prNumber": 11}})
    assert _event_env(event) == {"ACH_EVENT_REPO": "team/service", "ACH_EVENT_PR_NUMBER": "11"}


def test_a2a_headers_never_become_event_env() -> None:
    event = Event(event_id="a2a:t", channel="chat", type="a2a", source="a2a",
                  context={"a2a": {"taskId": "t", "contextId": "c"},
                           "headers": {"x-litellm-user-id": "alice"}})
    assert not [k for k in _event_env(event) if "HEADERS" in k or "ALICE" in k.upper()]
    assert "alice" not in _event_env(event).values()
