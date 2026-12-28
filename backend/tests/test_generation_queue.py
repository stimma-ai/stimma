"""
Unit tests for GenerationQueue internal state management.

Tests the queue's internal mechanisms: pending counter management,
forever mode slot filling, client cleanup, and cancellation behavior.
These complement test_generation.py (which tests via HTTP API).
"""

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from asset_service import create_asset_from_media
from database import Asset, GenerationJob, MediaItem
from generation_queue import preserve_remote_output_suffix, resolve_recorded_seed
from tests.helpers.generation import create_generation_job
from tests.helpers.media import create_media_item


# =============================================================================
# Helpers
# =============================================================================


def _reset_queue_state(queue):
    """Reset queue's internal forever mode and pending state between tests."""
    queue._forever_mode_clients.clear()
    queue._pending_work_requests.clear()
    queue._pending_work_requests_per_client.clear()
    queue._work_reservations.clear()
    queue._expired_reservations.clear()
    queue._last_served_client.clear()
    if hasattr(queue, "_finalizing_per_client"):
        queue._finalizing_per_client.clear()


def _make_timestamps(n: int) -> list[float]:
    """Create n fresh monotonic timestamps for pending request lists."""
    return [time.monotonic() for _ in range(n)]


def _reserve(queue, client: str, backend: str, n: int) -> list[float]:
    """Create n outstanding work requests the way the scheduler does: one
    reservation per request, with matching pending entries."""
    import uuid

    stamps = []
    for _ in range(n):
        now = time.monotonic()
        stamps.append(now)
        queue._work_reservations[str(uuid.uuid4())] = {
            'created_at': now, 'generator_instance_id': client, 'backend_name': backend,
        }
        queue._pending_work_requests.setdefault(backend, []).append(now)
        queue._pending_work_requests_per_client.setdefault(client, []).append(now)
    return stamps


def test_resolve_recorded_seed_falls_back_to_requested_when_provider_reports_none():
    assert resolve_recorded_seed(12345, None) == 12345
    assert resolve_recorded_seed(12345, 67890) == 67890


def test_preserve_remote_output_suffix_for_audio_and_documents():
    assert preserve_remote_output_suffix(
        "/tmp/generated.flac", {"_output_asset_id": "result123.mp3"}
    ) == "/tmp/generated.mp3"
    assert preserve_remote_output_suffix(
        "/tmp/generated.png", {"_output_asset_id": "result123.json"}
    ) == "/tmp/generated.json"
    assert preserve_remote_output_suffix(
        "/tmp/generated.png", {"_output_asset_id": "../../bad.exe"}
    ) == "/tmp/generated.png"


# =============================================================================
# Pending Counter Management (BUG-2, BUG-3, MOD-1)
# =============================================================================


class TestPendingCounterManagement:
    """Tests that pending work request counters stay consistent."""

    async def test_submit_job_decrements_pending_counter(
        self, generation_queue, mock_ws, output_folder
    ):
        """After submit_job, both global and per-client pending counters decrement."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        backend = "test"
        client = "test-client-1"

        # Simulate _fill_available_slots having appended timestamps
        _reserve(generation_queue, client, backend, 1)

        await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "counter test", "steps": 5, "seed": 1},
            generator_instance_id=client,
            backend_name=backend,
            tool_id="test:text-to-image:test-model",
        )

        assert len(generation_queue._pending_work_requests.get(backend, [])) == 0
        assert len(generation_queue._pending_work_requests_per_client.get(client, [])) == 0

    async def test_submit_job_retains_asset_input_before_queueing(
        self, generation_queue, generation_db_session, output_folder
    ):
        """The shared queue boundary covers Tool View, agent, and internal submits."""
        async with generation_db_session() as session:
            media = await create_media_item(session, file_path="/tmp/queue-input.png")
            asset = await create_asset_from_media(session, media_id=media.id)
            deadline = datetime.utcnow() + timedelta(minutes=1)
            asset.expires_at = deadline
            media.auto_delete_at = deadline
            asset_id = asset.id
            media_id = media.id
            await session.commit()

        job_id = await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={
                "prompt": "retain this input",
                "input_media_ids": [media_id],
            },
            backend_name="test",
            tool_id="test:text-to-image:test-model",
            consume_pending_request=False,
        )

        async with generation_db_session() as session:
            assert (await session.get(Asset, asset_id)).expires_at is None
            assert (await session.get(MediaItem, media_id)).auto_delete_at is None
        await generation_queue.cancel_job(job_id)

    async def test_submit_job_ignores_client_folder_and_decrements_pending(
        self, generation_queue, generation_db_session
    ):
        """A worker reservation is consumed while placement stays server-owned."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-bug3"

        # Simulate pending from _fill_available_slots
        _reserve(generation_queue, client, backend, 2)

        requested_folder = "/nonexistent/folder/that/must/not/be/used"
        job_id = await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=requested_folder,
            parameters={"prompt": "placement test", "steps": 5, "seed": 1},
            generator_instance_id=client,
            backend_name=backend,
            tool_id="test:text-to-image:test-model",
        )

        async with generation_db_session() as session:
            job = await session.get(GenerationJob, job_id)
            assert job.folder_path != requested_folder
            assert Path(job.folder_path).parts[-2:] == ("staging", "generated")

        assert len(generation_queue._pending_work_requests[backend]) == 1
        assert len(generation_queue._pending_work_requests_per_client[client]) == 1
        await generation_queue.cancel_job(job_id)

    async def test_submit_job_tool_resolution_failure_still_decrements_pending(
        self, generation_queue, output_folder
    ):
        """Even failures before DB validation consume the owned reservation."""
        _reset_queue_state(generation_queue)

        backend = "missing"
        client = "test-client-invalid-tool"
        _reserve(generation_queue, client, backend, 1)

        with pytest.raises(ValueError, match="Tool not found"):
            await generation_queue.submit_job(
                generator_name="missing",
                model_name="missing-tool",
                folder_path=output_folder,
                parameters={"prompt": "invalid tool", "steps": 5, "seed": 1},
                generator_instance_id=client,
                backend_name=backend,
                tool_id="missing:tool",
            )

        assert len(generation_queue._pending_work_requests[backend]) == 0
        assert len(generation_queue._pending_work_requests_per_client[client]) == 0

    async def test_submit_job_can_skip_pending_consumption(
        self, generation_queue, output_folder
    ):
        """Manual/local submits must not consume an unrelated reserved slot."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-manual"
        _reserve(generation_queue, client, backend, 1)

        await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "manual submit", "steps": 5, "seed": 1},
            generator_instance_id=client,
            backend_name=backend,
            tool_id="test:text-to-image:test-model",
            consume_pending_request=False,
        )

        assert len(generation_queue._pending_work_requests[backend]) == 1
        assert len(generation_queue._pending_work_requests_per_client[client]) == 1

    async def test_submit_batch_job_ignores_client_folder_and_decrements_pending(
        self, generation_queue, generation_db_session
    ):
        """Batch output placement is private and consumes its reservation."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-batch-bug3"

        _reserve(generation_queue, client, backend, 1)

        requested_folder = "/bad/client-selected/folder"
        job_id = await generation_queue.submit_batch_job(
            generator_name="test",
            model_name="test-model",
            folder_path=requested_folder,
            parameters={"prompt": "batch placement", "steps": 5, "seed": 1},
            batch_id="test-batch-1",
            batch_total=3,
            generator_instance_id=client,
            backend_name=backend,
            tool_id="test:text-to-image:test-model",
        )

        async with generation_db_session() as session:
            job = await session.get(GenerationJob, job_id)
            assert job.folder_path != requested_folder
            assert Path(job.folder_path).parts[-2:] == ("staging", "generated")

        assert len(generation_queue._pending_work_requests[backend]) == 0
        assert len(generation_queue._pending_work_requests_per_client[client]) == 0
        await generation_queue.cancel_job(job_id)

    async def test_cleanup_disconnected_client_releases_all_pending(
        self, generation_queue
    ):
        """BUG-2: Disconnecting a client with N pending releases N (not 1) from global counter."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-bug2"

        # Register forever mode
        generation_queue._forever_mode_clients[backend] = {client: 3}
        # Client has 3 pending work requests
        _reserve(generation_queue, client, backend, 3)

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()

        # All 3 should be released, not just 1
        assert len(generation_queue._pending_work_requests.get(backend, [])) == 0
        assert client not in generation_queue._pending_work_requests_per_client
        assert client not in generation_queue._forever_mode_clients.get(backend, {})

    async def test_cleanup_disconnected_client_no_underflow(
        self, generation_queue
    ):
        """Pending counter never goes below 0."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-underflow"

        # Client thinks it has 5 pending but global only has 2 (three were
        # already consumed by a legacy count-based path)
        generation_queue._forever_mode_clients[backend] = {client: 0}
        stamps = _reserve(generation_queue, client, backend, 5)
        generation_queue._pending_work_requests[backend] = stamps[:2]

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()

        assert len(generation_queue._pending_work_requests.get(backend, [])) == 0  # 2 - 5 entries removed = empty

    async def test_unregister_forever_mode_releases_pending(
        self, generation_queue
    ):
        """MOD-1: Graceful unregister releases pending from global counter."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-mod1"

        generation_queue._forever_mode_clients[backend] = {client: 2}
        _reserve(generation_queue, client, backend, 2)

        await generation_queue.unregister_forever_mode(client, backend)

        assert len(generation_queue._pending_work_requests.get(backend, [])) == 0
        assert client not in generation_queue._pending_work_requests_per_client
        assert client not in generation_queue._forever_mode_clients.get(backend, {})

    async def test_unregister_with_zero_pending_is_safe(
        self, generation_queue
    ):
        """Unregistering a client with 0 pending doesn't corrupt counters."""
        _reset_queue_state(generation_queue)

        backend = "test"
        client = "test-client-zero"

        generation_queue._forever_mode_clients[backend] = {client: 2}
        # No pending
        generation_queue._pending_work_requests[backend] = []

        await generation_queue.unregister_forever_mode(client, backend)

        assert len(generation_queue._pending_work_requests.get(backend, [])) == 0


# =============================================================================
# Forever Mode Slot Filling (BUG-4)
# =============================================================================


def _age_work_requests(queue, seconds: float) -> None:
    """Make every outstanding work request look `seconds` older, keeping each
    reservation and its pending entries matched by value."""
    for reservation in queue._work_reservations.values():
        reservation['created_at'] -= seconds
    for lists in (queue._pending_work_requests, queue._pending_work_requests_per_client):
        for key, stamps in lists.items():
            lists[key] = [t - seconds for t in stamps]


class TestForeverModeSlotFilling:
    """Tests for _fill_available_slots and cancel_job interaction."""

    async def test_register_forever_mode_sends_work_requests(
        self, generation_queue, mock_ws
    ):
        """Registering a forever mode client triggers work request broadcasts."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        client = "test-forever-register"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=2)

        # Should have sent work requests (up to backend capacity)
        work_requests = mock_ws.get_broadcasts("generation_request_work")
        assert len(work_requests) > 0
        assert all(d["generator_instance_id"] == client for _, d in work_requests)

        # Clean up
        await generation_queue.unregister_forever_mode(client, "test")

    async def test_max_concurrency_limits_work_requests(
        self, generation_queue, mock_ws
    ):
        """Client with max_concurrency=1 only gets 1 work request."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        client = "test-forever-concurrency"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)

        work_requests = mock_ws.get_broadcasts("generation_request_work")
        client_requests = [d for _, d in work_requests if d["generator_instance_id"] == client]
        assert len(client_requests) == 1

        # Clean up
        await generation_queue.unregister_forever_mode(client, "test")

    async def test_work_reservation_can_only_be_claimed_once(
        self, generation_queue, mock_ws
    ):
        """Two renderers answering one request cannot create two jobs."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-single-use-reservation"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        request = mock_ws.get_broadcasts("generation_request_work")[0][1]
        reservation_id = request["reservation_id"]

        assert await generation_queue.claim_work_reservation(
            reservation_id, client, "test"
        ) is True
        assert await generation_queue.claim_work_reservation(
            reservation_id, client, "test"
        ) is False
        assert generation_queue._pending_work_requests["test"] == []
        assert generation_queue._pending_work_requests_per_client[client] == []

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_work_reservation_rejects_wrong_client_or_backend(
        self, generation_queue, mock_ws
    ):
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-bound-reservation"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        reservation_id = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]

        assert await generation_queue.claim_work_reservation(
            reservation_id, "another-client", "test"
        ) is False
        assert await generation_queue.claim_work_reservation(
            reservation_id, client, "another-backend"
        ) is False
        assert await generation_queue.claim_work_reservation(
            reservation_id, client, "test"
        ) is True

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_late_claim_is_honored_when_the_client_still_has_room(
        self, generation_queue, mock_ws
    ):
        """Reading a Fluent prompt (or a slow enhance) can outlast the request
        TTL. The submit that finally arrives must still run: rejecting it lost
        the slot for good, leaving forever mode waiting with the GPU idle."""
        from generation_queue import PENDING_REQUEST_TTL

        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-late-claim"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        reservation_id = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]
        _age_work_requests(generation_queue, PENDING_REQUEST_TTL + 1)

        assert await generation_queue.claim_work_reservation(reservation_id, client, "test") is True
        # Single use, late or not.
        assert await generation_queue.claim_work_reservation(reservation_id, client, "test") is False

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_late_claim_is_refused_once_the_slot_was_offered_again(
        self, generation_queue, mock_ws
    ):
        """If the expired slot was already re-offered, honoring the late claim
        would run more jobs than the client asked for."""
        from generation_queue import PENDING_REQUEST_TTL

        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-late-claim-reoffered"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        stale = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]
        _age_work_requests(generation_queue, PENDING_REQUEST_TTL + 1)
        mock_ws.clear()

        await generation_queue._fill_available_slots("test")
        fresh = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]

        assert await generation_queue.claim_work_reservation(stale, client, "test") is False
        assert await generation_queue.claim_work_reservation(fresh, client, "test") is True

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_declining_an_expired_reservation_offers_the_slot_again(
        self, generation_queue, mock_ws
    ):
        """A client that gives up on an expired request (e.g. reading the prompt
        failed) must get its slot back; nothing else would re-offer it."""
        from generation_queue import PENDING_REQUEST_TTL

        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-decline-expired"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        reservation_id = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]
        _age_work_requests(generation_queue, PENDING_REQUEST_TTL + 1)
        mock_ws.clear()

        assert await generation_queue.decline_work_reservation(reservation_id, client, "test") is True

        refill = mock_ws.get_broadcasts("generation_request_work")
        assert [d["generator_instance_id"] for _, d in refill] == [client]
        assert refill[0][1]["reservation_id"] != reservation_id

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_undelivered_work_request_releases_reservation_and_refills(
        self, generation_queue, mock_ws
    ):
        """A queued request whose socket closed before it was written must not
        hold its slot: the reservation is released and the slot re-offered."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-undelivered-request"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        first = mock_ws.get_broadcasts("generation_request_work")[0][1]
        on_undelivered = mock_ws.undelivered_callback_for(first)
        assert on_undelivered is not None
        mock_ws.clear()

        # e.g. the request was stranded on a socket the page already replaced
        await on_undelivered()
        await generation_queue.wait_for_scheduled_refills()

        assert first["reservation_id"] not in generation_queue._work_reservations
        refill = mock_ws.get_broadcasts("generation_request_work")
        assert len(refill) == 1
        assert refill[0][1]["reservation_id"] != first["reservation_id"]
        assert list(generation_queue._work_reservations) == [refill[0][1]["reservation_id"]]
        assert len(generation_queue._pending_work_requests["test"]) == 1

        await generation_queue.unregister_forever_mode(client, "test")

    async def test_undelivered_request_after_disconnect_cleanup_is_harmless(
        self, generation_queue, mock_ws
    ):
        """Disconnect cleanup already released the instance; the late callback
        must not double-release or revive the departed instance."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-undelivered-after-cleanup"

        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        first = mock_ws.get_broadcasts("generation_request_work")[0][1]
        on_undelivered = mock_ws.undelivered_callback_for(first)
        mock_ws.clear()

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()
        await on_undelivered()
        await generation_queue.wait_for_scheduled_refills()

        assert generation_queue._work_reservations == {}
        assert generation_queue._pending_work_requests.get("test", []) == []
        assert mock_ws.get_broadcasts("generation_request_work") == []

    async def test_cancel_job_refills_forever_mode_slots(
        self, generation_queue, generation_db_session, mock_ws, output_folder
    ):
        """BUG-4: Cancelling a job in forever mode triggers slot refill."""
        _reset_queue_state(generation_queue)

        client = "test-forever-cancel"

        # Submit a job first
        job_id = await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "cancel refill test", "steps": 5, "seed": 42},
            generator_instance_id=client,
            backend_name="test",
            tool_id="test:text-to-image:test-model",
        )

        # Register forever mode (this sends initial work requests)
        await generation_queue.register_forever_mode(client, "test", max_concurrency=2)
        mock_ws.clear()

        # Cancel the job
        await generation_queue.cancel_job(job_id)

        # Should have called _fill_available_slots, which sends work requests
        work_requests = mock_ws.get_broadcasts("generation_request_work")
        assert len(work_requests) > 0, "cancel_job should trigger slot refill"

        # Clean up
        await generation_queue.unregister_forever_mode(client, "test")

    async def test_fill_slots_round_robin_fairness(
        self, generation_queue, mock_ws
    ):
        """Multiple clients get work distributed via round-robin."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        client_a = "test-rr-a"
        client_b = "test-rr-b"

        # Register both clients with unlimited concurrency
        generation_queue._forever_mode_clients["test"] = {
            client_a: 0,  # unlimited
            client_b: 0,  # unlimited
        }

        await generation_queue._fill_available_slots("test")

        work_requests = mock_ws.get_broadcasts("generation_request_work")
        recipients = [d["generator_instance_id"] for _, d in work_requests]

        # Both clients should receive at least one request
        assert client_a in recipients, "Client A should get work"
        assert client_b in recipients, "Client B should get work"

        # Clean up
        _reset_queue_state(generation_queue)

    async def test_finalizing_jobs_do_not_block_work_requests(
        self, generation_queue, mock_ws
    ):
        """Regression: a job whose GPU work is done but whose post-processing tail
        is still running stays 'processing' in the DB. It must NOT count against the
        client's concurrency, otherwise forever mode dispatches one batch and stalls.
        """
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        client = "test-finalizing"
        generation_queue._forever_mode_clients["test"] = {client: 2}

        # DB still reports 2 active ('processing') jobs for this client ...
        async def _two_active(client_id):
            return 2

        generation_queue._get_client_active_jobs = _two_active

        # ... but both have finished on the GPU and are only finalizing (detached
        # post-processing tail), so they occupy no slot.
        generation_queue._finalizing_per_client[client] = 2

        # Isolate from any queued jobs left in the shared DB by other tests so the
        # backend capacity math is deterministic (queued_count = 0).
        orig_get_all_jobs_dbs = generation_queue._get_all_jobs_dbs
        generation_queue._get_all_jobs_dbs = lambda: []

        class _BackendRegistryStub:
            async def list_backends(self):
                return {"test": {"max_concurrent": 2, "current_jobs": 0}}

        try:
            with patch("backend_registry.get_backend_registry", return_value=_BackendRegistryStub()):
                await generation_queue._fill_available_slots("test")
        finally:
            generation_queue._get_all_jobs_dbs = orig_get_all_jobs_dbs

        work_requests = mock_ws.get_broadcasts("generation_request_work")
        client_requests = [d for _, d in work_requests if d["generator_instance_id"] == client]
        assert len(client_requests) == 2, (
            "finalizing jobs must free client capacity so forever mode keeps dispatching"
        )

        _reset_queue_state(generation_queue)

    async def test_fill_slots_handles_unregister_during_iteration(
        self, generation_queue, mock_ws
    ):
        """Concurrent unregister during slot-fill should not crash with dict-size errors."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        client_a = "test-race-a"
        client_b = "test-race-b"
        generation_queue._forever_mode_clients["test"] = {
            client_a: 0,
            client_b: 0,
        }

        call_count = 0

        async def _active_jobs_with_unregister(client_id):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await generation_queue.unregister_forever_mode(client_b, "test")
            return 0

        generation_queue._get_client_active_jobs = _active_jobs_with_unregister

        class _BackendRegistryStub:
            async def list_backends(self):
                return {"test": {"max_concurrent": 2, "current_jobs": 0}}

        with patch("backend_registry.get_backend_registry", return_value=_BackendRegistryStub()):
            await generation_queue._fill_available_slots("test")


# =============================================================================
# Client Cleanup (STRUCT-2)
# =============================================================================


class TestClientCleanup:
    """Tests for cleanup_disconnected_client and cancel_queued_jobs_for_instance."""

    async def test_cleanup_cancels_queued_jobs(
        self, generation_queue, generation_db_session, mock_ws
    ):
        """cleanup_disconnected_client cancels all queued jobs for the instance."""
        _reset_queue_state(generation_queue)

        client = "test-cleanup-jobs"

        # Create some queued jobs for this client directly in DB
        async with generation_db_session() as session:
            job1 = await create_generation_job(session, generator_instance_id=client, status="queued")
            job2 = await create_generation_job(session, generator_instance_id=client, status="queued")
            job1_id = job1.id
            job2_id = job2.id

        mock_ws.clear()

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()

        # Verify jobs are cancelled
        async with generation_db_session() as session:
            from sqlalchemy import select
            for jid in [job1_id, job2_id]:
                result = await session.execute(
                    select(GenerationJob).where(GenerationJob.id == jid)
                )
                job = result.scalar_one()
                assert job.status == "cancelled"
                assert job.error == "Client disconnected"

        # Verify cancellation events were broadcast
        cancel_events = mock_ws.get_broadcasts("generation_job_cancelled")
        cancelled_ids = {d["job"]["id"] for _, d in cancel_events}
        assert job1_id in cancelled_ids
        assert job2_id in cancelled_ids

    async def test_cleanup_unregisters_from_all_backends(
        self, generation_queue
    ):
        """cleanup_disconnected_client removes client from ALL backends' forever mode."""
        _reset_queue_state(generation_queue)

        client = "test-cleanup-multi-backend"

        # Register on multiple backends
        generation_queue._forever_mode_clients["backend-a"] = {client: 2}
        generation_queue._forever_mode_clients["backend-b"] = {client: 3}

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()

        assert client not in generation_queue._forever_mode_clients.get("backend-a", {})
        assert client not in generation_queue._forever_mode_clients.get("backend-b", {})

    async def test_cleanup_for_a_re_registered_instance_is_a_no_op(
        self, generation_queue, generation_db_session
    ):
        """An older connection's cleanup must not touch the session that has
        since re-registered the same instance ID."""
        _reset_queue_state(generation_queue)
        client = "test-cleanup-superseded"
        generation_queue._forever_mode_clients["test"] = {client: 1}
        async with generation_db_session() as session:
            job = await create_generation_job(session, generator_instance_id=client, status="queued")
            job_id = job.id

        await generation_queue.cleanup_disconnected_client(client, still_abandoned=lambda: False)

        assert generation_queue._forever_mode_clients["test"] == {client: 1}
        async with generation_db_session() as session:
            assert (await session.get(GenerationJob, job_id)).status == "queued"
        await generation_queue.unregister_forever_mode(client, "test")

    async def test_cleanup_never_cancels_jobs_submitted_after_the_disconnect(
        self, generation_queue, generation_db_session, mock_ws
    ):
        """The page can re-register and submit while an older cleanup is still
        cancelling; only the departed connection's jobs are cancelled, and the
        new session's warm pool is left alone."""
        _reset_queue_state(generation_queue)
        client = "test-cleanup-reregistered-midway"
        async with generation_db_session() as session:
            old = await create_generation_job(session, generator_instance_id=client, status="queued")
            new = await create_generation_job(session, generator_instance_id=client, status="queued")
            new.created_at = datetime.utcnow() + timedelta(minutes=1)
            await session.commit()
            old_id, new_id = old.id, new.id

        checks = iter([True, False])  # re-registered while jobs were cancelled
        with patch.object(generation_queue, "teardown_prompt_warm_pool") as teardown:
            await generation_queue.cleanup_disconnected_client(
                client, still_abandoned=lambda: next(checks)
            )
        teardown.assert_not_called()

        async with generation_db_session() as session:
            assert (await session.get(GenerationJob, old_id)).status == "cancelled"
            assert (await session.get(GenerationJob, new_id)).status == "queued"
            await generation_queue.cancel_queued_jobs_for_instance(client)

    async def test_cleanup_refills_released_slots_for_remaining_clients(
        self, generation_queue, mock_ws
    ):
        """Disconnect cleanup releases the departed client's reservations and
        offers those slots to clients still connected, in one batch."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        departed, remaining = "test-refill-departed", "test-refill-remaining"
        await generation_queue.register_forever_mode(departed, "test", max_concurrency=1)
        reservation = mock_ws.get_broadcasts("generation_request_work")[0][1]["reservation_id"]
        on_undelivered = mock_ws.undelivered_callback_for(
            mock_ws.get_broadcasts("generation_request_work")[0][1]
        )
        generation_queue._forever_mode_clients["test"][remaining] = 1
        mock_ws.clear()

        await generation_queue.cleanup_disconnected_client(departed)
        await generation_queue.wait_for_scheduled_refills()
        refills = mock_ws.get_broadcasts("generation_request_work")
        assert reservation not in generation_queue._work_reservations
        assert [d["generator_instance_id"] for _, d in refills] == [remaining]

        # The unwritten request's late callback finds nothing to release and
        # must not request a second refill.
        mock_ws.clear()
        await on_undelivered()
        await generation_queue.wait_for_scheduled_refills()
        assert mock_ws.get_broadcasts("generation_request_work") == []
        await generation_queue.unregister_forever_mode(remaining, "test")

    async def test_claimed_reservation_is_not_refilled_by_a_late_callback(
        self, generation_queue, mock_ws
    ):
        """The frame was written (transport still draining), the client claimed
        its reservation, then the socket was torn down: nothing to re-offer."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        client = "test-claimed-then-dropped"
        await generation_queue.register_forever_mode(client, "test", max_concurrency=1)
        request = mock_ws.get_broadcasts("generation_request_work")[0][1]
        on_undelivered = mock_ws.undelivered_callback_for(request)
        assert await generation_queue.claim_work_reservation(
            request["reservation_id"], client, "test"
        ) is True
        mock_ws.clear()

        await on_undelivered()
        await generation_queue.wait_for_scheduled_refills()

        assert mock_ws.get_broadcasts("generation_request_work") == []
        await generation_queue.unregister_forever_mode(client, "test")

    async def test_legacy_decline_then_disconnect_never_over_dispatches(
        self, generation_queue
    ):
        """A decline without a reservation id releases the decliner's own
        request, never an older one held by another client; its later
        disconnect then has nothing of the other client's left to remove."""
        _reset_queue_state(generation_queue)
        backend = "test"
        healthy, departing = "test-legacy-healthy", "test-legacy-departing"
        generation_queue._forever_mode_clients[backend] = {healthy: 1, departing: 1}
        [healthy_ts] = _reserve(generation_queue, healthy, backend, 1)  # oldest
        _reserve(generation_queue, departing, backend, 1)

        with patch.object(generation_queue, "_fill_available_slots", AsyncMock()):
            await generation_queue.decline_work_request(departing, backend)
            assert generation_queue._pending_work_requests[backend] == [healthy_ts]
            assert [r["generator_instance_id"] for r in generation_queue._work_reservations.values()] == [healthy]

            await generation_queue.cleanup_disconnected_client(departing)
            await generation_queue.wait_for_scheduled_refills()

        # The pending count still matches the one valid reservation.
        assert generation_queue._pending_work_requests[backend] == [healthy_ts]
        assert generation_queue._pending_work_requests_per_client[healthy] == [healthy_ts]
        assert len(generation_queue._work_reservations) == 1

        # A legacy decline from a client with nothing outstanding is a no-op.
        with patch.object(generation_queue, "_fill_available_slots", AsyncMock()):
            await generation_queue.decline_work_request("test-legacy-nobody", backend)
        assert generation_queue._pending_work_requests[backend] == [healthy_ts]
        _reset_queue_state(generation_queue)

    async def test_stop_workers_cancels_refills_and_admits_no_new_ones(self):
        """Scheduled refills must not outlive shutdown."""
        from generation_queue import GenerationQueue

        queue = GenerationQueue()
        started = asyncio.Event()

        async def slow_fill(backend_name):
            started.set()
            await asyncio.Event().wait()

        with patch.object(queue, "_fill_available_slots", slow_fill):
            queue._schedule_refill("test")
            [task] = list(queue._refill_tasks)
            await started.wait()

            await asyncio.wait_for(queue.stop_workers(), 5)

            assert task.cancelled()
            assert not queue._refill_tasks
            queue._schedule_refill("test")
            assert not queue._refill_tasks

    async def test_multi_backend_cleanup_keeps_other_clients_reservations(
        self, generation_queue, mock_ws
    ):
        """Cleanup releases exactly the departed client's entries per backend;
        a healthy client's outstanding request is neither erased nor
        double-dispatched by the refill."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()
        departed, healthy = "test-mb-departed", "test-mb-healthy"
        # The departed client holds requests on two backends; the healthy one
        # holds the single slot's request on backend-a.
        now = time.monotonic()
        generation_queue._forever_mode_clients["backend-a"] = {departed: 1, healthy: 1}
        generation_queue._forever_mode_clients["backend-b"] = {departed: 1}
        for rid, client, backend, t in (
            ("r-dep-a", departed, "backend-a", now),
            ("r-dep-b", departed, "backend-b", now + 0.001),
            ("r-healthy-a", healthy, "backend-a", now + 0.002),
        ):
            generation_queue._work_reservations[rid] = {
                "created_at": t, "generator_instance_id": client, "backend_name": backend,
            }
            generation_queue._pending_work_requests.setdefault(backend, []).append(t)
            generation_queue._pending_work_requests_per_client.setdefault(client, []).append(t)

        with patch.object(generation_queue, "_fill_available_slots", AsyncMock()) as refill:
            await generation_queue.cleanup_disconnected_client(departed)
            await generation_queue.wait_for_scheduled_refills()

        assert list(generation_queue._work_reservations) == ["r-healthy-a"]
        assert generation_queue._pending_work_requests["backend-a"] == [now + 0.002]
        assert generation_queue._pending_work_requests["backend-b"] == []
        assert generation_queue._pending_work_requests_per_client[healthy] == [now + 0.002]
        assert departed not in generation_queue._pending_work_requests_per_client
        assert sorted(call.args[0] for call in refill.await_args_list) == ["backend-a", "backend-b"]
        _reset_queue_state(generation_queue)

    async def test_detached_socket_cannot_wedge_the_scheduler(
        self, generation_queue, mock_ws
    ):
        """Disconnect paused in job cancellation, the same socket re-registers
        and a work request is attempted: nothing may write to the detached
        socket or re-enter the scheduler lock, so forever mode keeps going."""
        from utils.websocket import WebSocketManager

        _reset_queue_state(generation_queue)
        manager = WebSocketManager()
        manager.set_on_generator_disconnect(generation_queue.cleanup_disconnected_client)
        client = "test-detached-wedge"

        class FailingSocket:
            def __init__(self):
                self.sent = []

            async def send_text(self, message):
                self.sent.append(message)
                raise RuntimeError("socket is gone")

            async def close(self, code=1000):
                pass

        socket = FailingSocket()
        gate = asyncio.Event()
        original_cancel = generation_queue.cancel_queued_jobs_for_instance

        paused = asyncio.Event()

        async def paused_cancel(*args, **kwargs):
            paused.set()
            await gate.wait()
            return await original_cancel(*args, **kwargs)

        generation_queue.set_websocket_manager(manager)
        try:
            manager.attach(socket)
            assert manager.register_generator_instance(socket, client) is True
            with patch.object(generation_queue, "cancel_queued_jobs_for_instance", paused_cancel):
                disconnect = asyncio.create_task(manager.disconnect(socket))
                await asyncio.wait_for(paused.wait(), 2)  # paused inside job cancellation

                # The receive loop processes one more registration on that socket.
                assert manager.register_generator_instance(socket, client) is False
                sent_before = len(socket.sent)
                generation_queue._forever_mode_clients["test"] = {client: 1}
                await asyncio.wait_for(generation_queue._fill_available_slots("test"), 2)
                assert len(socket.sent) == sent_before
                assert await manager.send_to(socket, "generator_instance_registered", {}) is False

                gate.set()
                await asyncio.wait_for(disconnect, 2)
                await asyncio.wait_for(generation_queue.wait_for_scheduled_refills(), 2)
            assert not generation_queue._forever_mode_lock.locked()
            await asyncio.wait_for(generation_queue._fill_available_slots("test"), 2)
        finally:
            generation_queue.set_websocket_manager(mock_ws)
            _reset_queue_state(generation_queue)

    async def test_cancel_queued_jobs_returns_count(
        self, generation_queue, generation_db_session, mock_ws
    ):
        """cancel_queued_jobs_for_instance returns the count of cancelled jobs."""
        _reset_queue_state(generation_queue)

        client = "test-cancel-count"

        async with generation_db_session() as session:
            await create_generation_job(session, generator_instance_id=client, status="queued")
            await create_generation_job(session, generator_instance_id=client, status="queued")
            await create_generation_job(session, generator_instance_id=client, status="queued")

        mock_ws.clear()

        count = await generation_queue.cancel_queued_jobs_for_instance(client)
        assert count == 3


# =============================================================================
# Prompt Warm Pool
# =============================================================================


def _clear_warm_pool(queue):
    queue._prompt_warm_intent.clear()
    queue._prompt_warm_ready.clear()
    queue._prompt_warm_tasks.clear()


async def _await_warm_tasks(queue, generator_instance_id):
    """Let a generator instance's in-flight refill tasks finish."""
    tasks = list(queue._prompt_warm_tasks.get(generator_instance_id, ()))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


class TestPromptWarmPool:
    """Tests for the server-owned generate-forever prompt warm pool."""

    async def _update(self, queue, client, prompt="a cat", concurrency=2, **overrides):
        kwargs = dict(
            tool_id="test:text-to-image:test-model",
            prompt=prompt,
            instructions=None,
            model="test-model",
            is_video=False,
            is_audio=False,
            input_image_count=0,
            audio_conditioned=False,
            prompt_sources_signature="sig-1",
            concurrency=concurrency,
            profile_id="default",
        )
        kwargs.update(overrides)
        await queue.update_prompt_warm_pool(client, **kwargs)

    async def test_refill_uses_lora_context_and_entries_carry_its_signature(
        self, generation_queue, generation_db_session
    ):
        from types import SimpleNamespace
        from lora_notes import lora_context_signature
        import routes.prompt_enhancement as pe

        _clear_warm_pool(generation_queue)
        client = "warm-lora"
        context = [{"name": "mara", "trigger_words": ["ohwx mara"], "notes": ""}]
        improve = AsyncMock(return_value=pe.ImprovePromptResponse(improved_prompt="ohwx mara reads"))
        with (
            patch("prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])),
            patch.object(generation_queue, "_get_db", return_value=SimpleNamespace(
                async_session_maker=generation_db_session
            )),
            patch.object(pe, "improve_prompt", improve),
        ):
            await self._update(generation_queue, client, concurrency=1, lora_context=context)
            await _await_warm_tasks(generation_queue, client)
        assert improve.await_args.args[0].lora_context == context
        entry = generation_queue._prompt_warm_ready[client][0]
        assert entry["loraContextSignature"] == lora_context_signature(context)
        _clear_warm_pool(generation_queue)

    async def test_invalid_enhancement_never_enters_warm_pool(
        self, generation_queue, generation_db_session
    ):
        from types import SimpleNamespace
        import routes.prompt_enhancement as pe

        _clear_warm_pool(generation_queue)
        client = "warm-invalid"
        improve = AsyncMock(return_value=pe.ImprovePromptResponse(improved_prompt="dropped protected text"))
        with (
            patch("prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])),
            patch.object(generation_queue, "_get_db", return_value=SimpleNamespace(
                async_session_maker=generation_db_session
            )),
            patch.object(pe, "improve_prompt", improve),
        ):
            await self._update(generation_queue, client, prompt="[exact text]", concurrency=1)
            await _await_warm_tasks(generation_queue, client)
        assert improve.await_count == 3
        assert generation_queue.consume_prompt_warm_pool(client) is None
        _clear_warm_pool(generation_queue)

    async def test_update_spawns_refills_and_consume_returns_ready_entry(self, generation_queue):
        _clear_warm_pool(generation_queue)
        client = "warm-basic"

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", autospec=True, return_value="an improved cat"
        ):
            await self._update(generation_queue, client, concurrency=2)
            await _await_warm_tasks(generation_queue, client)

        assert len(generation_queue._prompt_warm_ready[client]) == 2

        entry = generation_queue.consume_prompt_warm_pool(client)
        assert entry is not None
        assert entry["improvedPrompt"] == "an improved cat"
        assert entry["originalPrompt"] == "a cat"
        assert entry["promptSourcesSignature"] == "sig-1"
        # Consuming one triggers a refill to top back up to capacity.
        assert len(generation_queue._prompt_warm_ready[client]) + len(
            generation_queue._prompt_warm_tasks.get(client, ())
        ) == 2

    async def test_project_id_reaches_enhancement_and_is_part_of_the_snapshot(
        self, generation_queue, generation_client
    ):
        """Pre-enhancement uses the tool's project so its AI model override applies."""
        _clear_warm_pool(generation_queue)
        client = "warm-project"
        improve = AsyncMock(return_value="improved in project")
        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch("prompt_pipeline._improve_with_verbatim_protection", improve):
            response = await generation_client.post(
                "/api/generate/prompt-warm-pool/update",
                json={
                    "generator_instance_id": client,
                    "tool_id": "test:text-to-image:test-model",
                    "prompt": "a cat",
                    "concurrency": 1,
                    "project_id": 7,
                },
            )
            assert response.status_code == 200
            await _await_warm_tasks(generation_queue, client)
            assert improve.await_args.kwargs["project_id"] == 7
            assert len(generation_queue._prompt_warm_ready[client]) == 1

            # Another project is a different enhancement: the pool starts over.
            await self._update(generation_queue, client, concurrency=1, project_id=8)
            assert generation_queue._prompt_warm_ready[client] == []
            await _await_warm_tasks(generation_queue, client)
            assert improve.await_args.kwargs["project_id"] == 8
        _clear_warm_pool(generation_queue)

    async def test_consume_returns_none_when_pool_empty(self, generation_queue):
        _clear_warm_pool(generation_queue)
        assert generation_queue.consume_prompt_warm_pool("no-such-instance") is None

    async def test_consume_refreshes_ttl_so_a_steady_run_never_expires(self, generation_queue):
        """A successful consume must prove liveness even with no new update
        ping - otherwise a steady forever-mode run with an unchanging prompt
        silently loses its warm pool ~TTL seconds after the last edit, even
        while jobs keep consuming it fine in the meantime."""
        _clear_warm_pool(generation_queue)
        client = "warm-ttl-refresh"

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved")
        ):
            await self._update(generation_queue, client, concurrency=1)
            await _await_warm_tasks(generation_queue, client)

        from generation_queue import PROMPT_WARM_POOL_TTL
        # Backdate close to (but not past) the TTL, as if this is a steady run
        # a while after the last explicit update ping.
        generation_queue._prompt_warm_intent[client]["updated_at"] -= (PROMPT_WARM_POOL_TTL - 1)

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved 2")
        ):
            entry = generation_queue.consume_prompt_warm_pool(client)
            assert entry is not None  # still alive - not yet past TTL
            await _await_warm_tasks(generation_queue, client)

        # If consuming didn't refresh the clock, this second backdate-by-most-
        # of-the-TTL would now push it over the edge relative to the ORIGINAL
        # ping. It shouldn't, because the first consume just reset the clock.
        generation_queue._prompt_warm_intent[client]["updated_at"] -= (PROMPT_WARM_POOL_TTL - 1)
        assert generation_queue.consume_prompt_warm_pool(client) is not None

    async def test_consume_returns_none_and_tears_down_when_stale(self, generation_queue):
        _clear_warm_pool(generation_queue)
        client = "warm-stale"

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved")
        ):
            await self._update(generation_queue, client, concurrency=1)
            await _await_warm_tasks(generation_queue, client)

        assert generation_queue._prompt_warm_ready[client]  # sanity: something is ready

        # Backdate the intent past the TTL to simulate an abandoned instance.
        from generation_queue import PROMPT_WARM_POOL_TTL
        generation_queue._prompt_warm_intent[client]["updated_at"] -= (PROMPT_WARM_POOL_TTL + 1)

        assert generation_queue.consume_prompt_warm_pool(client) is None
        assert client not in generation_queue._prompt_warm_intent
        assert client not in generation_queue._prompt_warm_ready

    async def test_signature_change_discards_stale_work(self, generation_queue):
        _clear_warm_pool(generation_queue)
        client = "warm-change"

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved A")
        ):
            await self._update(generation_queue, client, prompt="prompt A", concurrency=1)
            await _await_warm_tasks(generation_queue, client)

        assert len(generation_queue._prompt_warm_ready[client]) == 1

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved B")
        ):
            # Changing the prompt (without awaiting) must immediately clear the
            # ready list for the old signature - stale work is discarded, not served.
            await self._update(generation_queue, client, prompt="prompt B", concurrency=1)
            assert generation_queue._prompt_warm_ready[client] == []
            await _await_warm_tasks(generation_queue, client)

        entry = generation_queue.consume_prompt_warm_pool(client)
        assert entry["originalPrompt"] == "prompt B"
        assert entry["improvedPrompt"] == "improved B"

    async def test_profile_change_discards_stale_work(self, generation_queue):
        """GenerationQueue is a process-wide singleton serving multiple profiles.
        A profile switch for the same generator instance must be treated as a
        signature change even when every other field is identical - otherwise
        an entry enhanced under one profile's DB/wildcards could be served to
        a submit under a different profile."""
        _clear_warm_pool(generation_queue)
        client = "warm-profile-change"

        # _get_db routes to a real per-profile registry lookup - stub it here
        # since this test is only about the signature comparison, not actual
        # per-profile DB routing (which is exercised elsewhere).
        with patch.object(
            generation_queue.__class__, "_get_db", lambda self, profile_id=None: None
        ), patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved for A")
        ):
            await self._update(generation_queue, client, concurrency=1, profile_id="profile-A")
            await _await_warm_tasks(generation_queue, client)

        assert len(generation_queue._prompt_warm_ready[client]) == 1

        with patch.object(
            generation_queue.__class__, "_get_db", lambda self, profile_id=None: None
        ), patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved for B")
        ):
            # Same prompt/tool/model/signature - only profile_id differs.
            await self._update(generation_queue, client, concurrency=1, profile_id="profile-B")
            assert generation_queue._prompt_warm_ready[client] == []
            await _await_warm_tasks(generation_queue, client)

        entry = generation_queue.consume_prompt_warm_pool(client)
        assert entry["improvedPrompt"] == "improved for B"

    async def test_concurrency_zero_clears_pool(self, generation_queue):
        _clear_warm_pool(generation_queue)
        client = "warm-zero"

        with patch(
            "prompt_pipeline._profile_wildcards_and_segments", return_value=([], [])
        ), patch(
            "prompt_pipeline._improve_with_verbatim_protection", AsyncMock(return_value="improved")
        ):
            await self._update(generation_queue, client, concurrency=1)
            await _await_warm_tasks(generation_queue, client)

        await self._update(generation_queue, client, concurrency=0)

        assert generation_queue.consume_prompt_warm_pool(client) is None
        assert client not in generation_queue._prompt_warm_ready
        # concurrency=0 is a full teardown, not just a cleared ready list -
        # no zombie intent should linger in memory.
        assert client not in generation_queue._prompt_warm_intent

    async def test_unregister_forever_mode_tears_down_warm_pool(self, generation_queue):
        _clear_warm_pool(generation_queue)
        _reset_queue_state(generation_queue)
        client = "warm-unregister"
        backend = "test"

        generation_queue._forever_mode_clients[backend] = {client: 1}
        generation_queue._prompt_warm_intent[client] = {
            "tool_id": "t", "prompt": "p", "instructions": None, "model": None,
            "is_video": False, "is_audio": False, "input_image_count": 0,
            "audio_conditioned": False, "prompt_sources_signature": "s", "concurrency": 1,
            "profile_id": "default", "updated_at": time.monotonic(),
        }
        generation_queue._prompt_warm_ready[client] = [{"improvedPrompt": "x"}]

        await generation_queue.unregister_forever_mode(client, backend)

        assert client not in generation_queue._prompt_warm_intent
        assert client not in generation_queue._prompt_warm_ready

    async def test_disconnect_tears_down_warm_pool(self, generation_queue):
        _clear_warm_pool(generation_queue)
        _reset_queue_state(generation_queue)
        client = "warm-disconnect"

        generation_queue._prompt_warm_intent[client] = {
            "tool_id": "t", "prompt": "p", "instructions": None, "model": None,
            "is_video": False, "is_audio": False, "input_image_count": 0,
            "audio_conditioned": False, "prompt_sources_signature": "s", "concurrency": 1,
            "profile_id": "default", "updated_at": time.monotonic(),
        }
        generation_queue._prompt_warm_ready[client] = [{"improvedPrompt": "x"}]

        await generation_queue.cleanup_disconnected_client(client)
        await generation_queue.wait_for_scheduled_refills()

        assert client not in generation_queue._prompt_warm_intent
        assert client not in generation_queue._prompt_warm_ready

    async def test_cancel_queued_jobs_uses_custom_error_message(
        self, generation_queue, generation_db_session, mock_ws
    ):
        """cancel_queued_jobs_for_instance accepts a custom error message."""
        _reset_queue_state(generation_queue)

        client = "test-cancel-msg"

        async with generation_db_session() as session:
            job = await create_generation_job(session, generator_instance_id=client, status="queued")
            job_id = job.id

        mock_ws.clear()

        await generation_queue.cancel_queued_jobs_for_instance(client, error_message="Custom reason")

        async with generation_db_session() as session:
            from sqlalchemy import select
            result = await session.execute(
                select(GenerationJob).where(GenerationJob.id == job_id)
            )
            job = result.scalar_one()
            assert job.error == "Custom reason"

    async def test_cancel_skips_non_queued_jobs(
        self, generation_queue, generation_db_session, mock_ws
    ):
        """cancel_queued_jobs_for_instance only cancels queued jobs, not processing/completed."""
        _reset_queue_state(generation_queue)

        client = "test-cancel-selective"

        async with generation_db_session() as session:
            queued_job = await create_generation_job(
                session, generator_instance_id=client, status="queued"
            )
            processing_job = await create_generation_job(
                session, generator_instance_id=client, status="processing"
            )
            queued_id = queued_job.id
            processing_id = processing_job.id

        mock_ws.clear()

        count = await generation_queue.cancel_queued_jobs_for_instance(client)
        assert count == 1  # Only the queued job

        async with generation_db_session() as session:
            from sqlalchemy import select
            # Processing job should be untouched
            result = await session.execute(
                select(GenerationJob).where(GenerationJob.id == processing_id)
            )
            job = result.scalar_one()
            assert job.status == "processing"


# =============================================================================
# Job Submission Consolidation (STRUCT-1)
# =============================================================================


class TestJobSubmissionConsolidation:
    """Tests that both submit_job and submit_batch_job work through _create_job."""

    async def test_submit_job_creates_queued_job(
        self, generation_queue, generation_db_session, mock_ws, output_folder
    ):
        """submit_job creates a job with status='queued' and broadcasts."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        job_id = await generation_queue.submit_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "consolidation test", "steps": 5, "seed": 99},
            generator_instance_id="test-struct1",
            backend_name="test",
            tool_id="test:text-to-image:test-model",
        )

        assert job_id > 0

        # Verify broadcast
        mock_ws.assert_broadcast("generation_job_queued")

        # Verify DB state
        job = await generation_queue.get_job(job_id)
        assert job["status"] == "queued"
        assert job["tool_id"] == "test:text-to-image:test-model"
        assert "batch_id" not in job or job.get("batch_id") is None

    async def test_submit_batch_job_includes_batch_fields(
        self, generation_queue, generation_db_session, mock_ws, output_folder
    ):
        """submit_batch_job creates a job with batch_id and batch_total."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        job_id = await generation_queue.submit_batch_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "batch consolidation test", "steps": 5, "seed": 100},
            batch_id="struct1-batch-abc",
            batch_total=5,
            generator_instance_id="test-struct1-batch",
            backend_name="test",
            tool_id="test:text-to-image:test-model",
        )

        assert job_id > 0

        # Verify broadcast includes batch_id
        batch_broadcasts = [
            d for _, d in mock_ws.get_broadcasts("generation_job_queued")
            if d.get("batch_id") == "struct1-batch-abc"
        ]
        assert len(batch_broadcasts) == 1

        # Verify DB state
        job = await generation_queue.get_job(job_id)
        assert job["batch_id"] == "struct1-batch-abc"
        assert job["batch_total"] == 5

    async def test_submit_batch_stores_metadata_in_input(
        self, generation_queue, generation_db_session, mock_ws, output_folder
    ):
        """submit_batch_job stores batch_output_title in the flat parameters dict."""
        _reset_queue_state(generation_queue)
        mock_ws.clear()

        job_id = await generation_queue.submit_batch_job(
            generator_name="test",
            model_name="test-model",
            folder_path=output_folder,
            parameters={"prompt": "batch meta test", "steps": 5, "seed": 101},
            batch_id="meta-batch-abc",
            batch_total=3,
            batch_output_title="My Batch Output",
            batch_input_set_ids=[10, 20],
            generator_instance_id="test-struct1-meta",
            backend_name="test",
            tool_id="test:text-to-image:test-model",
        )

        import json
        job = await generation_queue.get_job(job_id)
        params = json.loads(job["parameters"])
        assert params["_batch_output_title"] == "My Batch Output"
        assert params["_batch_input_set_ids"] == [10, 20]

    async def test_batch_output_set_emits_system_actor(
        self, generation_queue, generation_db_session, output_folder, monkeypatch
    ):
        telemetry_client = MagicMock()
        monkeypatch.setattr(
            "telemetry.get_telemetry_client", lambda: telemetry_client
        )

        async with generation_db_session() as session:
            media_item = await create_media_item(
                session,
                file_path=Path(output_folder) / "batch-result.png",
                file_format="png",
            )
            job = GenerationJob(
                status="completed",
                task_type="text-to-image",
                generator_type="test",
                generator_name="test",
                backend_name="test",
                model_name="test-model",
                parameters=json.dumps({"_batch_output_title": "System Batch"}),
                folder_path=output_folder,
                generator_instance_id="system-batch",
                tool_id="test:text-to-image:test-model",
                batch_id="system-actor-batch",
                batch_total=2,
                result_media_id=media_item.id,
                completed_at=datetime.utcnow(),
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)

        await generation_queue._handle_batch_job_completion(
            job=job, media_item=media_item, profile_id="default"
        )

        telemetry_client.track.assert_called_once_with(
            "set_created", {"count": 2, "actor": "system"}, category="library"
        )


# =============================================================================
# Stale Job Cleanup
# =============================================================================


class TestStaleJobCleanup:
    """Tests for cleanup_stale_jobs (backend restart recovery)."""

    async def test_cleanup_interrupts_queued_jobs(
        self, generation_queue, generation_db_session
    ):
        """A new process cannot resume jobs that depended on in-memory inputs."""
        _reset_queue_state(generation_queue)

        async with generation_db_session() as session:
            job = await create_generation_job(
                session, generator_instance_id="stale-queued", status="queued"
            )
            job_id = job.id

        await generation_queue.cleanup_stale_jobs()

        result = await generation_queue.get_job(job_id)
        assert result['status'] == 'failed'
        assert 'restart' in result['error']
        assert json.loads(result['parameters']) == {'_scrubbed': True}

    async def test_cleanup_fails_processing_jobs(
        self, generation_queue, generation_db_session
    ):
        """cleanup_stale_jobs marks processing/assigned jobs as failed."""
        _reset_queue_state(generation_queue)

        async with generation_db_session() as session:
            job = await create_generation_job(
                session, generator_instance_id="stale-processing", status="processing"
            )
            job_id = job.id

        await generation_queue.cleanup_stale_jobs()

        result = await generation_queue.get_job(job_id)
        assert result["status"] == "failed"
        assert "restart" in result["error"].lower()

    async def test_cleanup_ignores_completed_jobs(
        self, generation_queue, generation_db_session
    ):
        """cleanup_stale_jobs does not touch completed/failed/cancelled jobs."""
        _reset_queue_state(generation_queue)

        async with generation_db_session() as session:
            job = await create_generation_job(
                session, generator_instance_id="stale-complete", status="completed"
            )
            job_id = job.id

        await generation_queue.cleanup_stale_jobs()

        result = await generation_queue.get_job(job_id)
        assert result["status"] == "completed"


# =============================================================================
# Fixtures for this test file
# =============================================================================


@pytest.fixture(autouse=True)
def clean_queue_state(generation_queue):
    """Reset queue internal state before each test."""
    _reset_queue_state(generation_queue)
    yield
    _reset_queue_state(generation_queue)


@pytest.mark.asyncio
async def test_multi_output_finalization_preserves_independent_companions_and_retry(
    generation_queue, generation_db_session, tmp_path, monkeypatch,
):
    from io import BytesIO
    from PIL import Image
    from types import SimpleNamespace
    from sqlalchemy import select
    from database import MediaSidecar
    from providers.base import ExecutionResult, OutputAsset, OutputSidecar
    payloads = []
    for color in ("red", "blue"):
        raw = BytesIO()
        Image.new("RGB", (32, 32), color).save(raw, format="PNG")
        payloads.append(raw.getvalue())
    path = tmp_path / "multi.png"
    path.write_bytes(payloads[0])
    outputs = [OutputAsset(f"render{i}.png", "image", "primary", raw,
        [OutputSidecar({"format": f"opaque.{i}", "format_version": i+1, "descriptor": {"index": i}}, f"state{i}".encode())])
        for i, raw in enumerate(payloads)]
    result = ExecutionResult(success=True, output_data=payloads[0], outputs=outputs, metadata={})
    async with generation_db_session() as session:
        job = await create_generation_job(session, status="processing", output_disposition="asset")
        await session.commit()
    monkeypatch.setattr(generation_queue, "_update_grid_with_media_id", AsyncMock())
    for _ in range(2):
        await generation_queue._finalize_job(job, "default", result, str(path), {}, "text-to-image", {}, result,
                                             SimpleNamespace(provider_id="test"), datetime.utcnow())
    async with generation_db_session() as session:
        saved = await session.get(GenerationJob, job.id)
        ids = json.loads(saved.result_media_ids)
        assert len(ids) == len(set(ids)) == 2
        assert saved.result_media_id == ids[0]
        rows = list(await session.scalars(select(MediaSidecar).where(MediaSidecar.media_id.in_(ids))))
        assert {(r.format, json.loads(r.descriptor_json)["index"]) for r in rows} == {("opaque.0", 0), ("opaque.1", 1)}
        assert len(rows) == 2


async def test_source_deleted_while_running_cannot_return_in_output_history(
    generation_queue, generation_db_session, tmp_path, monkeypatch,
):
    from types import SimpleNamespace
    from PIL import Image
    from database import MediaLineage
    from delete_operations import _batch_scrub_references
    from providers.base import ExecutionResult
    from sqlalchemy import select

    path = tmp_path / "finished.png"
    Image.new("RGB", (16, 16), "green").save(path)
    result = ExecutionResult(success=True, output_data=path.read_bytes(), metadata={})
    async with generation_db_session() as session:
        source = await create_media_item(session, file_path=tmp_path / "removed-source.png")
        job = await create_generation_job(session, status="processing")
        params = {"input_images": [source.id], "inspired_by_media_id": source.id, "prompt": "new output"}
        job.parameters = json.dumps(params)
        await session.commit()
    lineage = await generation_queue._resolve_lineage(params, "image-to-image", "default")
    assert "removed-source" in str(lineage)
    # A video probe can take time after the job was read, before the insert
    # takes the write lock. Let permanent delete win in that window.
    insert = generation_queue._insert_generated_file

    async def delete_before_insert(*args, **kwargs):
        async with generation_db_session() as session:
            await _batch_scrub_references(session, [source.id])
            await session.delete(await session.get(MediaItem, source.id))
            await session.commit()
        return await insert(*args, **kwargs)

    monkeypatch.setattr(generation_queue, "_insert_generated_file", delete_before_insert)
    monkeypatch.setattr(generation_queue, "_update_grid_with_media_id", AsyncMock())
    await generation_queue._finalize_job(job, "default", result, str(path), params, "image-to-image", lineage,
                                         result, SimpleNamespace(provider_id="test"), datetime.utcnow())
    async with generation_db_session() as session:
        saved = await session.get(GenerationJob, job.id)
        assert saved.status == "completed"
        assert json.loads(saved.parameters)["input_images"] == []
        assert json.loads(saved.parameters)["inspired_by_media_id"] is None
        media = await session.get(MediaItem, saved.result_media_id)
        assert "removed-source" not in media.generation_metadata
        meta = json.loads(media.generation_metadata)
        assert meta["source_inputs"] == [{"deleted": True, "role": "input_image"}]
        assert meta["lineage_trace"][0]["deleted"] and meta["inspired_by"]["deleted"]
        edge = await session.scalar(select(MediaLineage).where(MediaLineage.media_id == media.id))
        assert edge.source_media_id is None and edge.source_file_path is None


async def test_completed_job_parameters_follow_the_original_outputs(generation_db_session):
    from delete_operations import _scrub_generation_jobs
    from generation_metadata import compact_job_parameters
    from generation_queue import projected_job_parameters

    request = {
        "prompt": "requested", "prompt_program": {"template": "source"},
        "seed": -1, "width": 512, "steps": 20, "_batch_index": 2,
    }
    meta = {"prompt": request["prompt"], "prompt_program": request["prompt_program"],
            "parameters": {"seed": 321, "width": 640, "steps": 20}}
    async with generation_db_session() as session:
        a, b = [await create_media_item(session, generation_metadata=json.dumps(meta)) for _ in range(2)]
        final = await create_media_item(session, generation_metadata=json.dumps({"prompt": "filter"}))
        job = await create_generation_job(session, status="completed", result_media_id=final.id)
        job.result_media_ids = json.dumps([a.id, b.id])
        job.parameters = compact_job_parameters(request, meta)
        legacy = await create_generation_job(session, status="completed", prompt="_result_keys")
        await session.flush()
        assert "requested" not in job.parameters and "source" not in job.parameters
        result = await projected_job_parameters(session, [job, legacy], [final])
        assert json.loads(result[job.id]) == request
        assert result[legacy.id] == legacy.parameters
        await _scrub_generation_jobs(session, {a.id}, set())
        assert json.loads((await projected_job_parameters(session, [job]))[job.id]) == request
        await _scrub_generation_jobs(session, {b.id}, set())
        kept = json.loads((await projected_job_parameters(session, [job]))[job.id])
        assert kept == {"seed": -1, "width": 512, "_batch_index": 2}


# =============================================================================
# Profile scoping, wake-ups, and batch settlement
# =============================================================================


async def _batch_job(session, batch_id, *, status="queued", total=None, **fields):
    job = await create_generation_job(session, status=status, **fields)
    job.batch_id = batch_id
    job.batch_total = total
    job.parameters = json.dumps({**json.loads(job.parameters or "{}"), "_batch_index": job.id})
    await session.commit()
    await session.refresh(job)
    return job


async def _media(session, folder, name):
    from tests.helpers.media import generate_test_image
    path = Path(folder) / name
    file_hash = generate_test_image(path, width=16, height=16)
    media = await create_media_item(session, file_path=path, file_hash=file_hash, file_format="png")
    await session.commit()
    return media


def _batch_completed(mock_ws, batch_id):
    return [d for _, d in mock_ws.get_broadcasts("batch_completed") if d["batch_id"] == batch_id]


@pytest.mark.asyncio
async def test_job_routes_pass_the_request_profile(generation_queue, generation_client, monkeypatch):
    calls = {}

    async def record(name, result):
        async def fn(*args, **kwargs):
            calls[name] = (args, kwargs)
            return result
        return fn

    monkeypatch.setattr(generation_queue, "get_job", await record("get", {"id": 1}))
    monkeypatch.setattr(generation_queue, "cancel_job", await record("cancel", True))
    monkeypatch.setattr(generation_queue, "delete_job", await record("delete", True))
    assert (await generation_client.get("/api/generate/jobs/1")).status_code == 200
    assert (await generation_client.delete("/api/generate/jobs/1")).status_code == 200
    assert (await generation_client.delete("/api/generate/jobs/1?hard_delete=true")).status_code == 200
    assert calls["get"][1]["profile_id"] == "default"
    assert calls["cancel"][1]["profile_id"] == "default"
    assert calls["delete"][0][1:] == ("default",)


@pytest.mark.asyncio
async def test_delete_job_is_profile_scoped_and_keeps_batch_rows(generation_queue, generation_db_session):
    async with generation_db_session() as session:
        plain = await create_generation_job(session, status="failed")
        batched = await _batch_job(session, "keep-rows", status="failed", total=2)
    assert await generation_queue.delete_job(plain.id, "no-such-profile") is False
    assert await generation_queue.delete_job(batched.id, "default") is False
    assert await generation_queue.delete_job(plain.id, "default") is True


@pytest.mark.asyncio
async def test_retry_wakes_workers(generation_queue, generation_client, generation_db_session):
    async with generation_db_session() as session:
        job = await create_generation_job(session, status="failed")
    generation_queue._job_submitted_event.clear()
    resp = await generation_client.post(f"/api/generate/jobs/{job.id}/retry")
    assert resp.status_code == 200, resp.text
    assert generation_queue._job_submitted_event.is_set()
    await generation_queue.cancel_job(job.id, profile_id="default")


@pytest.mark.asyncio
async def test_backend_slots_are_profile_scoped():
    from backend_registry import BackendRegistry
    registry = BackendRegistry()
    await registry.register_backend("slots", max_concurrent=2)
    assert await registry.assign_job("slots", 1, "p1")
    assert await registry.assign_job("slots", 1, "p2")
    assert (await registry.get_backend_state("slots")).available_slots == 0
    await registry.release_job("slots", 1, "p1")
    assert (await registry.get_backend_state("slots")).available_slots == 1


@pytest.mark.asyncio
async def test_disconnect_cancel_settles_the_batch(generation_queue, generation_db_session, mock_ws):
    async with generation_db_session() as session:
        await _batch_job(session, "disc-batch", total=2, generator_instance_id="disc-client")
        await _batch_job(session, "disc-batch", generator_instance_id="disc-client")
    mock_ws.clear()
    assert await generation_queue.cancel_queued_jobs_for_instance("disc-client") == 2
    done = _batch_completed(mock_ws, "disc-batch")
    assert len(done) == 1 and done[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_finalizer_failure_settles_batch_and_keeps_completed(generation_queue, generation_db_session, mock_ws, monkeypatch):
    async with generation_db_session() as session:
        job = await _batch_job(session, "fin-fail", status="processing", total=1)
        done_job = await create_generation_job(session, status="completed")
    monkeypatch.setattr(generation_queue, "_finalize_job", AsyncMock(side_effect=RuntimeError("boom")))
    mock_ws.clear()
    await generation_queue._finalize_job_safe(job, "default", None, None, {}, "text-to-image", {}, None, None, datetime.utcnow())
    await generation_queue._finalize_job_safe(done_job, "default", None, None, {}, "text-to-image", {}, None, None, datetime.utcnow())
    async with generation_db_session() as session:
        assert (await session.get(GenerationJob, job.id)).status == "failed"
        assert (await session.get(GenerationJob, done_job.id)).status == "completed"
    done = _batch_completed(mock_ws, "fin-fail")
    assert len(done) == 1 and done[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_concurrent_batch_results_share_one_output_set(generation_queue, generation_db_session, output_folder, mock_ws):
    async with generation_db_session() as session:
        first = await _batch_job(session, "race-batch", status="completed", total=2, folder_path=output_folder)
        second = await _batch_job(session, "race-batch", status="completed", folder_path=output_folder)
        m1 = await _media(session, output_folder, "race1.png")
        m2 = await _media(session, output_folder, "race2.png")
    await asyncio.gather(
        generation_queue._handle_batch_job_completion(first, m1, "default"),
        generation_queue._handle_batch_job_completion(second, m2, "default"),
    )
    from sqlalchemy import select
    async with generation_db_session() as session:
        set_ids = set(await session.scalars(
            select(GenerationJob.batch_output_set_id).where(GenerationJob.batch_id == "race-batch")))
    assert len(set_ids) == 1 and None not in set_ids
    done = [d for _, d in mock_ws.get_broadcasts("batch_job_completed") if d["batch_id"] == "race-batch"]
    assert {d["output_set_id"] for d in done} == set_ids


@pytest.mark.asyncio
async def test_project_batch_first_result_attaches_output_set(generation_queue, generation_db_session, output_folder):
    from database import Project
    async with generation_db_session() as session:
        project = Project(name="Batch project")
        session.add(project)
        await session.commit()
        job = await _batch_job(session, "proj-batch", status="completed", total=2, folder_path=output_folder)
        job.project_id = project.id
        await session.commit()
        media = await _media(session, output_folder, "proj1.png")
    await asyncio.wait_for(generation_queue._handle_batch_job_completion(job, media, "default"), 10)
    async with generation_db_session() as session:
        assert (await session.get(GenerationJob, job.id)).batch_output_set_id is not None


@pytest.mark.asyncio
async def test_cancel_during_finalization_wins(generation_queue, generation_db_session, tmp_path, monkeypatch):
    from io import BytesIO
    from PIL import Image
    from types import SimpleNamespace
    from providers.base import ExecutionResult
    raw = BytesIO()
    Image.new("RGB", (16, 16), "green").save(raw, format="PNG")
    path = tmp_path / "cancelled.png"
    path.write_bytes(raw.getvalue())
    result = ExecutionResult(success=True, output_data=raw.getvalue(), metadata={})
    async with generation_db_session() as session:
        job = await create_generation_job(session, status="processing", output_disposition="asset")
    monkeypatch.setattr(generation_queue, "_update_grid_with_media_id", AsyncMock())
    assert await generation_queue.cancel_job(job.id, profile_id="default")
    await generation_queue._finalize_job(job, "default", result, str(path), {}, "text-to-image", {}, result,
                                         SimpleNamespace(provider_id="test"), datetime.utcnow())
    async with generation_db_session() as session:
        saved = await session.get(GenerationJob, job.id)
        assert saved.status == "cancelled"
        assert saved.result_media_id is None


@pytest.mark.asyncio
async def test_finalize_records_a_plain_note_when_stored_state_was_skipped(
    generation_queue, generation_db_session, tmp_path, monkeypatch,
):
    """The generation still lands; its metadata carries the note the info panel and the
    agent show when a pinned input fell back to its pixels for a reason nobody chose."""
    from io import BytesIO
    from PIL import Image
    from types import SimpleNamespace
    from database import MediaItem
    from providers.base import ExecutionResult
    raw = BytesIO()
    Image.new("RGB", (16, 16), "green").save(raw, format="PNG")
    path = tmp_path / "fallback.png"
    path.write_bytes(raw.getvalue())
    usage = [{"source": "native_latent"}, {"source": "rendered_video", "reason": "upload_failed"}]
    result = ExecutionResult(success=True, output_data=raw.getvalue(), metadata={"input_usage": usage})
    async with generation_db_session() as session:
        job = await create_generation_job(session, status="processing", output_disposition="asset")
        await session.commit()
    monkeypatch.setattr(generation_queue, "_update_grid_with_media_id", AsyncMock())
    await generation_queue._finalize_job(job, "default", result, str(path), {}, "text-to-image", {}, result,
                                         SimpleNamespace(provider_id="test"), datetime.utcnow())
    async with generation_db_session() as session:
        saved = await session.get(GenerationJob, job.id)
        assert saved.status == "completed"
        meta = json.loads((await session.get(MediaItem, saved.result_media_id)).generation_metadata)
    assert meta["input_usage"] == usage
    assert meta["input_usage_note"] == (
        "Stored generation state wasn't used for keyframe 2 (upload failed), so it was re-encoded from the video.")


async def test_recover_committed_batch_before_output_set(
    generation_queue, generation_db_session, output_folder, mock_ws
):
    async with generation_db_session() as session:
        media = await _media(session, output_folder, "committed.png")
        job = await _batch_job(session, "recover-output", status="completed", total=1,
                               folder_path=output_folder, result_media_id=media.id)
        job.parameters = json.dumps({"_batch_pending_settlement": True})
        await session.commit()

    await generation_queue.cleanup_stale_jobs()
    async with generation_db_session() as session:
        saved = await session.get(GenerationJob, job.id)
        assert saved.batch_output_set_id and saved.result_asset_id
        assert not json.loads(saved.parameters)["_batch_pending_settlement"]
    assert len(_batch_completed(mock_ws, job.batch_id)) == 1


@pytest.mark.parametrize("survives", [True, False])
async def test_batch_worker_reconciles_deleted_result(
    generation_queue, generation_db_session, tmp_path, monkeypatch, mock_ws, survives
):
    from types import SimpleNamespace
    from generation_queue import scrub_batch_output
    from providers.base import ExecutionResult
    from tests.helpers.media import generate_test_image

    path = tmp_path / "primary.png"
    generate_test_image(path, width=16, height=16)
    result = ExecutionResult(success=True, output_data=path.read_bytes(), metadata={})
    async with generation_db_session() as session:
        job = await _batch_job(session, f"delete-in-worker-{survives}", total=1,
                               status="processing", output_disposition="asset")
        job.parameters = json.dumps({"_batch_presentation_only": True, "_batch_pending_settlement": True})
        await session.commit()

    async def remove_primary(job_id, media_id, **kwargs):
        async with generation_db_session() as session:
            saved = await session.get(GenerationJob, job_id)
            (await session.get(MediaItem, media_id)).deleted_at = datetime.utcnow()
            if survives:
                other = await _media(session, tmp_path, "other.png")
                saved.result_media_id = other.id
                saved.result_media_ids = json.dumps([other.id])
            else:
                scrub_batch_output(saved)
            await session.commit()

    monkeypatch.setattr(generation_queue, "_update_grid_with_media_id", remove_primary)
    await generation_queue._finalize_job(job, "default", result, str(path), {}, "text-to-image", {}, result,
                                         SimpleNamespace(provider_id="test"), datetime.utcnow())
    if survives:
        current = await generation_queue.get_job(job.id, "default")
        assert current["result_media_id"]
        assert any(data["job"]["result_media_id"] == current["result_media_id"]
                   for _, data in mock_ws.get_broadcasts("generation_job_completed"))
    else:
        assert any(data["job_id"] == job.id for _, data in mock_ws.get_broadcasts("generation_job_deleted"))
    assert len(_batch_completed(mock_ws, job.batch_id)) == 1
