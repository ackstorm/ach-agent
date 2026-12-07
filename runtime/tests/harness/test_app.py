from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from ach_runtime.config.schema import WebhookAuthBlock
from ach_runtime.config.schema import ChannelConfig
from ach_runtime.harness.admission import Admission, ChannelRateLimit
from ach_runtime.harness.app import create_app


@pytest.fixture
def invalid_event_app():
    channel = SimpleNamespace(
        name="gitlab", type="webhook", source="gitlab",
        webhook=SimpleNamespace(
            auth=WebhookAuthBlock(type="none"), gitlab_events=None,
            bot_username=None, trigger_users=None, merge_requests_only=False,
        ),
    )
    config = SimpleNamespace(channels=[channel], agent=SimpleNamespace(name="test-agent"),
                             identity_environment="test-env")
    admission = Admission(
        namespace="ns", agent_uid="3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77",
        max_concurrent_invocations=1, max_queued_total=4, idempotency_window_seconds=1,
        max_invocation_seconds=20, workspace_max_concurrent_sessions=1,
        channel_concurrency={"gitlab": 1}, clock=lambda: datetime.now(timezone.utc), runner=_runner,
    )
    control = SimpleNamespace(config=config, admission=admission, _stopping=False)
    return create_app(control), admission


async def _runner(event, ticket):
    ticket.mark_started()


async def test_invalid_gitlab_payload_is_rejected_before_admission(invalid_event_app) -> None:
    app, admission = invalid_event_app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        not_ready = await client.post("/channels/gitlab/events", content=b"{}")
        app.state.ready = True
        response = await client.post(
            "/channels/gitlab/events",
            headers={"X-Gitlab-Event-UUID": "delivery-1"},
            json={"object_kind": "merge_request", "object_attributes": {}},
        )
        unknown = await client.post("/channels/missing/events", content=b"{}")
        oversized = await client.post("/channels/gitlab/events", content=b"x" * (1024 * 1024 + 1))
    assert not_ready.status_code == 503
    assert response.status_code == 422
    assert unknown.status_code == 404
    assert oversized.status_code == 413
    assert admission.queued_total == 0
    await admission.close()


async def test_metrics_is_mounted_with_static_process_identity() -> None:
    from ach_runtime.observability.metrics import TURNS_TOTAL

    TURNS_TOTAL.labels(model="metrics-model", channel="webhook").inc()
    control = SimpleNamespace(
        config=SimpleNamespace(
            channels=[],
            agent=SimpleNamespace(name="metrics-agent"),
            identity_environment="metrics-env",
        ),
        admission=SimpleNamespace(),
        _stopping=False,
    )
    app = create_app(control)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        response = await client.get("/metrics/")
    assert response.status_code == 200
    assert ('ach_agent_turns_total{agent="metrics-agent",channel="webhook",'
            'environment="metrics-env",model="metrics-model"} 1.0') in response.text
    assert 'agent="metrics-agent"' in response.text
    assert 'environment="metrics-env"' in response.text


async def test_metrics_is_mounted_without_an_ach_block() -> None:
    control = SimpleNamespace(
        config=SimpleNamespace(
            channels=[], agent=SimpleNamespace(name="metrics-agent"), identity_environment="team-ns"
        ),
        admission=SimpleNamespace(),
        _stopping=False,
    )
    transport = httpx.ASGITransport(app=create_app(control))
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        response = await client.get("/metrics/")
    assert response.status_code == 200
    assert 'environment="team-ns"' in response.text


@pytest.mark.parametrize("payload", [
    ("Merge Request Hook", {"object_kind": "merge_request", "project": {"id": 7},
                             "object_attributes": {"iid": 4}, "user": ["x"]}),
    ("Note Hook", {"object_kind": "note", "project": {"id": 7},
                    "object_attributes": ["x"], "user": {"username": "alice"}}),
])
async def test_malformed_nested_gitlab_objects_return_422_without_admission(invalid_event_app, payload) -> None:
    app, admission = invalid_event_app
    app.state.ready = True
    event_name, body = payload
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        response = await client.post(
            "/channels/gitlab/events",
            headers={"X-Gitlab-Event-UUID": "delivery-1", "X-Gitlab-Event": event_name}, json=body,
        )
    assert response.status_code == 422
    assert admission.queued_total == 0
    await admission.close()


async def test_create_app_initialises_metrics_for_configured_channels(monkeypatch) -> None:
    from ach_runtime.harness import app as app_module

    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "initialise_metrics", lambda channels: seen.append(list(channels)))
    control = SimpleNamespace(
        config=SimpleNamespace(
            channels=[SimpleNamespace(name="presence-ch", type="webhook")],
            agent=SimpleNamespace(name="presence-agent"),
            identity_environment="presence-env",
        ),
        admission=SimpleNamespace(),
        _stopping=False,
    )
    create_app(control)
    assert seen == [["presence-ch"]]


async def test_readyz_follows_the_ach_credential() -> None:
    state = {"ready": True}
    control = SimpleNamespace(
        config=SimpleNamespace(channels=[], agent=SimpleNamespace(name="a"), identity_environment="e"),
        admission=SimpleNamespace(), _stopping=False, ach_key=SimpleNamespace(ready=lambda: state["ready"]),
    )
    app = create_app(control)
    app.state.ready = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://control") as client:
        assert (await client.get("/readyz")).status_code == 200
        state["ready"] = False
        assert (await client.get("/readyz")).status_code == 503


@pytest.fixture
def generic_app():
    channel = ChannelConfig.model_validate({
        "name": "hook",
        "type": "webhook",
        "source": "generic",
        "routing": {"sessionKey": "{{ payload.ticket_id }}"},
        "rateLimit": {"perKey": [{"key": "{{ payload.ticket_id }}", "maxPerHour": 1}]},
        "webhook": {"auth": {"type": "none"}},
    })
    config = SimpleNamespace(channels=[channel], agent=SimpleNamespace(name="test-agent"),
                             identity_environment="test-env")
    admission = Admission(
        namespace="ns", agent_uid="3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77",
        max_concurrent_invocations=1, max_queued_total=4, idempotency_window_seconds=1,
        max_invocation_seconds=20, workspace_max_concurrent_sessions=1,
        channel_concurrency={"hook": 1},
        rate_limits={"hook": ChannelRateLimit(max_per_hour=None, per_key=(1,))},
        clock=lambda: datetime.now(timezone.utc), runner=_runner,
    )
    control = SimpleNamespace(config=config, admission=admission, _stopping=False)
    return create_app(control), admission


async def test_generic_webhook_over_rate_limit_is_429(generic_app) -> None:
    app, admission = generic_app
    app.state.ready = True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        first = await client.post("/channels/hook/events", headers={"x-request-id": "d1"},
                                  json={"ticket_id": "#1"})
        second = await client.post("/channels/hook/events", headers={"x-request-id": "d2"},
                                   json={"ticket_id": "#1"})
    assert first.status_code == 202
    assert second.status_code == 429
    assert second.json() == {"detail": "rateLimit.perKey[0] (1/h) reached"}
    await admission.close()


async def test_generic_webhook_routing_failure_says_why(generic_app) -> None:
    app, admission = generic_app
    app.state.ready = True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        response = await client.post("/channels/hook/events", headers={"x-request-id": "d1"},
                                     json={"hi": "yes"})
    assert response.status_code == 422
    assert response.json()["detail"].startswith("invalid webhook event: routing.sessionKey: ")
    assert admission.queued_total == 0
    await admission.close()


class _Journal:
    def __init__(self) -> None:
        self.records: list[str] = []

    async def record(self, invocation_id, *, event, routed, accepted_at=None) -> None:
        self.records.append(invocation_id)

    async def forget(self, invocation_id) -> None:
        pass


async def test_a_webhook_event_is_journaled_before_its_202(generic_app) -> None:
    app, admission = generic_app
    app.state.ready = True
    admission.journal = journal = _Journal()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://control") as client:
        response = await client.post("/channels/hook/events", headers={"x-request-id": "d1"},
                                     json={"ticket_id": "#1"})
    assert response.status_code == 202
    assert journal.records == [response.json()["task_id"]]
    await admission.close()


async def test_a_push_reaches_the_registrar_webhook_channel_routed_per_project() -> None:
    channel = ChannelConfig.model_validate({
        "name": "gitlab-register-hook", "type": "webhook", "source": "gitlab",
        "routing": {"sessionKey": "register"},
        "webhook": {"auth": {"type": "none"}, "gitlabEvents": ["push", "merge_request"]},
        "hooks": {"runStart": {"control": {"script": "echo registered", "on": {"0": "answer"}}}},
    })
    seen: list = []

    async def runner(event, ticket):
        seen.append(event)
        ticket.mark_started()

    config = SimpleNamespace(channels=[channel], agent=SimpleNamespace(name="test-agent"),
                             identity_environment="test-env")
    admission = Admission(
        namespace="ns", agent_uid="3fa0b3b2-9c7a-4e1d-8a2f-6d1c0e9b4a77",
        max_concurrent_invocations=1, max_queued_total=4, idempotency_window_seconds=1,
        max_invocation_seconds=20, workspace_max_concurrent_sessions=1,
        channel_concurrency={"gitlab-register-hook": 1}, clock=lambda: datetime.now(timezone.utc), runner=runner,
    )
    app = create_app(SimpleNamespace(config=config, admission=admission, _stopping=False))
    app.state.ready = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://control") as client:
        response = await client.post(
            "/channels/gitlab-register-hook/events", headers={"X-Gitlab-Event-UUID": "push-1"},
            json={"object_kind": "push", "project_id": 42,
                  "project": {"id": 42, "path_with_namespace": "team/service"}, "user_username": "alice"},
        )
    assert response.status_code == 202
    await asyncio.wait_for(next(iter(admission._tickets.values())).completed, 2)
    [routed] = seen
    assert (routed.event.type, routed.workspace_key, routed.session_key) == (
        "push", "gitlab:gitlab-register-hook:42", "register")
    await admission.close()
