# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, timedelta, timezone
import asyncio

from fakes import FakeS3Client
from ach_runtime.storage.s3 import S3Storage
from ach_runtime.channels.event import Event, RoutedEvent
from ach_runtime.execution.wire import RunStatus
from ach_runtime.harness.journal import EventJournal


def _journal(client=None):
    return EventJournal(S3Storage(bucket="b", prefix="p", client=client or FakeS3Client()), agent="rev/iew")


EVENT = Event(event_id="e1", channel="hook", type="merge_request", source="gitlab",
              payload={"a": 1}, context={"gitlab": {"x": 2}}, actor="bob")
ROUTED = RoutedEvent(event=EVENT, workspace_key="w", session_key="s", rate_keys=("k",))


def test_record_then_pending_round_trips_the_routed_event():
    async def scenario():
        j = _journal()
        await j.record("inv1", kind="agent", event=EVENT, routed=ROUTED)
        [entry] = await j.pending()
        assert entry.invocation_id == "inv1" and entry.kind == "agent"
        assert entry.routed_event == ROUTED
        assert entry.accepted_at.tzinfo is not None
    asyncio.run(scenario())


def test_record_keeps_a_given_accept_time():
    async def scenario():
        j = _journal()
        t = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        await j.record("inv1", kind="agent", event=EVENT, routed=ROUTED, accepted_at=t)
        [entry] = await j.pending()
        assert entry.accepted_at == t
    asyncio.run(scenario())


def test_one_unreadable_record_does_not_stop_pending():
    async def scenario():
        storage = S3Storage(bucket="b", prefix="p", client=FakeS3Client())
        j = EventJournal(storage, agent="rev/iew")
        await j.record("good", kind="agent", event=EVENT, routed=ROUTED)
        await j.record("bad", kind="agent", event=EVENT, routed=ROUTED)
        real = storage.get_record

        async def get_record(name):
            if "bad" in name:
                raise OSError("down")
            return await real(name)

        storage.get_record = get_record
        assert [e.invocation_id for e in await j.pending()] == ["good"]
    asyncio.run(scenario())


def test_forget_removes_the_entry_and_is_idempotent():
    async def scenario():
        j = _journal()
        await j.record("inv1", kind="agent", event=EVENT, routed=ROUTED)
        await j.forget("inv1")
        await j.forget("inv1")
        assert await j.pending() == []
    asyncio.run(scenario())


def test_script_entries_keep_the_event_without_routing():
    async def scenario():
        j = _journal()
        await j.record("inv2", kind="script", event=EVENT, routed=None)
        [entry] = await j.pending()
        assert entry.kind == "script" and entry.event == EVENT
    asyncio.run(scenario())


def test_unparseable_record_is_deleted_not_returned():
    async def scenario():
        storage = S3Storage(bucket="b", prefix="p", client=FakeS3Client())
        j = EventJournal(storage, agent="rev/iew")
        await storage.put_record("journal/rev%2Fiew/bad.json", b"{not json")
        assert await j.pending() == []
        assert await storage.get_record("journal/rev%2Fiew/bad.json") is None
    asyncio.run(scenario())


def test_entries_are_scoped_per_agent():
    async def scenario():
        client = FakeS3Client()
        a = EventJournal(S3Storage(bucket="b", prefix="p", client=client), agent="a")
        b = EventJournal(S3Storage(bucket="b", prefix="p", client=client), agent="b")
        await a.record("inv1", kind="agent", event=EVENT, routed=ROUTED)
        assert await b.pending() == []
    asyncio.run(scenario())


def test_last_tick_round_trip():
    async def scenario():
        j = _journal()
        assert await j.last_tick("tick") is None
        t = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
        await j.record_tick("tick", t)
        assert await j.last_tick("tick") == t
    asyncio.run(scenario())


def _status(invocation_id: str) -> RunStatus:
    return RunStatus(
        invocationId=invocation_id, channel="hook", workspaceRef="w" * 64, sessionRef="s" * 64, runId=None,
        configVersion="c" * 64, deadlineAt=datetime(2030, 1, 1, tzinfo=timezone.utc), state="completed",
        result={"text": "registered", "source": "hook"}, observed=True,
    )


def test_a_recorded_result_is_read_back_until_it_expires():
    async def scenario():
        storage = S3Storage(bucket="b", prefix="p", client=FakeS3Client())
        j = EventJournal(storage, agent="rev/iew")
        assert await j.result("inv1") is None
        now = datetime.now(timezone.utc)
        await j.record_result("inv1", _status("inv1"), expires_at=now + timedelta(hours=1))
        assert await j.result("inv1") == _status("inv1")
        await j.record_result("inv2", _status("inv2"), expires_at=now - timedelta(seconds=1))
        assert await j.result("inv2") is None
        assert await storage.get_record("results/rev%2Fiew/inv2.json") is None
        assert await j.pending() == []  # a result is not a journal entry
    asyncio.run(scenario())


def test_recording_a_result_deletes_results_older_than_its_lifetime():
    async def scenario():
        client = FakeS3Client()
        storage = S3Storage(bucket="b", prefix="p", client=client)
        now = datetime.now(timezone.utc)
        await EventJournal(storage, agent="a").record_result("old", _status("old"), expires_at=now + timedelta(hours=1))
        for item in client.objects.values():
            item.last_modified = now - timedelta(hours=2)
        await EventJournal(storage, agent="a").record_result("new", _status("new"), expires_at=now + timedelta(hours=1))
        assert await storage.get_record("results/a/old.json") is None
        assert await storage.get_record("results/a/new.json") is not None
    asyncio.run(scenario())
