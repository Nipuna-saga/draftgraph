"""Tests for the in-process pub/sub used to push job updates over WebSocket."""

from __future__ import annotations

from backend import events


class TestEvents:
    def test_publish_before_subscribe_is_a_noop(self):
        # No subscriber yet — must not raise or queue anything nobody reads.
        events.publish("job-1", {"type": "checkpoint"})

    async def test_subscriber_receives_published_payload(self):
        q = events.subscribe("job-1")
        events.publish("job-1", {"type": "checkpoint", "job_status": "running"})
        payload = await q.get()
        assert payload == {"type": "checkpoint", "job_status": "running"}
        events.unsubscribe("job-1", q)

    async def test_multiple_subscribers_each_get_their_own_copy(self):
        q1 = events.subscribe("job-2")
        q2 = events.subscribe("job-2")
        events.publish("job-2", {"type": "done"})
        assert await q1.get() == {"type": "done"}
        assert await q2.get() == {"type": "done"}
        events.unsubscribe("job-2", q1)
        events.unsubscribe("job-2", q2)

    async def test_events_do_not_cross_jobs(self):
        q_a = events.subscribe("job-a")
        q_b = events.subscribe("job-b")
        events.publish("job-a", {"type": "checkpoint"})
        assert await q_a.get() == {"type": "checkpoint"}
        assert q_b.empty()
        events.unsubscribe("job-a", q_a)
        events.unsubscribe("job-b", q_b)

    def test_unsubscribe_is_idempotent_and_cleans_up_empty_entries(self):
        q = events.subscribe("job-3")
        events.unsubscribe("job-3", q)
        events.unsubscribe("job-3", q)  # must not raise
        assert "job-3" not in events._subscribers

    def test_unsubscribe_unknown_job_is_a_noop(self):
        import asyncio

        events.unsubscribe("ghost-job", asyncio.Queue())
