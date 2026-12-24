"""A closed writer has terminal request and quota evidence for interrupted indexing."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_team_team import ATTConfig, ATTManager, Agent, LLMResponse, StatePersistenceError, StateRestoreError
from test.async_waits import wait_for_runtime
from test.personal_activity import interact_and_idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier

from ._support import ScriptedMemoryClient


class IndexingShutdownSettlementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="att-index-shutdown-")
        self.addCleanup(workspace.cleanup)
        self.path = str(Path(workspace.name) / "state.sqlite")
        self.client = ScriptedMemoryClient()
        self.agent = Agent("Root", "Researcher", self.client)
        self.manager = ATTManager(self.agent, ATTConfig(workspace_root=workspace.name,
            episodic_memory={"enabled": True, "index_worker_count": 1},
            model_token_limits={"index-test": 100_000}), db_path=self.path)
        self.addAsyncCleanup(self.manager.close)
        self.manager.register_llm_client("index-test", self.client)
        self.manager.register_token_counter("index-test", len)

    async def start_indexing(self, provider):
        generate = self.client.generate

        async def scripted(*args, **kwargs):
            if kwargs.get("require_json"):
                return await provider()
            return await generate(*args, **kwargs)

        self.client.generate = scripted
        await interact_and_idle(self.manager, self.agent, "Remember one personal result.")

    def stored_index(self):
        with closing(sqlite3.connect(self.path)) as database:
            row, = database.execute("""
                SELECT r.dispatch_state, r.outcome, c.settlement, c.actual_usage, s.status
                FROM memory_index_requests AS r
                JOIN model_token_claims AS c ON c.index_request_id = r.request_id
                JOIN agent_memory_segments AS s ON s.segment_id = r.segment_id
            """).fetchall()
        return row

    async def test_close_drains_the_claim_even_if_cancellation_arrives_during_settlement(self):
        provider, settlement = AsyncBarrier(), AsyncBarrier()
        await self.start_indexing(provider.pause)
        await provider.wait_entered()
        lifecycle = self.manager._activity
        close_activity = lifecycle.close
        close_memory = self.manager._memory.close
        memory_closing = asyncio.Event()
        settle_claim = self.manager.token_budget.settle_claim

        async def settle_interrupted_index(*args, **kwargs):
            await settlement.pause()
            return await settle_claim(*args, **kwargs)

        async def close_after_settlement_starts():
            await close_activity()
            await settlement.wait_entered()

        async def observe_memory_close():
            memory_closing.set()
            await close_memory()

        with (patch.object(lifecycle, "close", close_after_settlement_starts),
              patch.object(self.manager._memory, "close", observe_memory_close),
              patch.object(self.manager.token_budget, "settle_claim", settle_interrupted_index)):
            workers = tuple(self.manager._memory._workers)
            stop = asyncio.create_task(self.manager.close())
            try:
                await wait_for_runtime(self.manager, memory_closing.wait(), timeout=5)
                # The observer's cancellation must not abandon the local receipt.
                stop.cancel()
                await asyncio.sleep(0)
                stop.cancel()
            finally:
                settlement.release()
            with self.assertRaises(asyncio.CancelledError):
                await wait_for_runtime(self.manager, stop)
        self.assertTrue(all(worker.done() for worker in workers))
        self.assertEqual(settlement.cancellations, 0)
        self.assertEqual(self.stored_index(), ("unknown_sent", "cancelled", "unknown_sent", None, "pending"))

    async def test_close_preserves_provider_confirmation_that_no_request_was_sent(self):
        provider = AsyncBarrier()

        async def confirmed_unsent():
            try:
                await provider.pause()
            except asyncio.CancelledError as error:
                error.request_sent = False
                raise

        await self.start_indexing(confirmed_unsent)
        await provider.wait_entered()
        await self.manager.close()
        self.assertEqual(self.stored_index(), ("confirmed_unsent", "cancelled", "confirmed_unsent", None, "pending"))

    async def test_close_retains_usage_from_a_response_returned_on_cancellation(self):
        provider = AsyncBarrier()

        async def returned_label():
            try:
                await provider.pause()
            except asyncio.CancelledError:
                return LLMResponse(text=json.dumps(self.client.labels), usage={"total_tokens": 17})

        await self.start_indexing(returned_label)
        await provider.wait_entered()
        await self.manager.close()
        self.assertEqual(self.stored_index(), ("sent", "cancelled", "known_usage", 17, "pending"))
        self.assertFalse(self.manager._memory.cards)

    async def test_close_settles_a_reservation_waiting_for_provider_capacity(self):
        capacity = AsyncBarrier()
        acquire_slot = self.manager._activity.models.acquire_slot

        async def hold_indexing_slot(agent_id):
            if agent_id.startswith("index:"):
                await capacity.pause()
            await acquire_slot(agent_id)

        async def unexpected_provider():
            self.fail("The index reservation must not be dispatched.")

        with patch.object(self.manager._activity.models, "acquire_slot", hold_indexing_slot):
            await self.start_indexing(unexpected_provider)
            await capacity.wait_entered()
            self.assertEqual(self.stored_index()[:3], ("unsent", "pending", "reserved"))
            try:
                await self.manager.close()
            finally:
                capacity.release()
        self.assertEqual(self.stored_index(), ("confirmed_unsent", "cancelled", "confirmed_unsent", None, "pending"))

    async def test_close_can_leave_an_unresponsive_provider_without_leaving_a_local_claim(self):
        provider = AsyncBarrier()
        finished = asyncio.Event()

        async def ignore_cancellation():
            try:
                while not provider.released.is_set():
                    try:
                        await provider.pause()
                    except asyncio.CancelledError:
                        continue
                return LLMResponse(text=json.dumps(self.client.labels), usage={"total_tokens": 19})
            finally:
                finished.set()

        await self.start_indexing(ignore_cancellation)
        await provider.wait_entered()
        stop = asyncio.create_task(self.manager.close())
        try:
            await wait_for_runtime(self.manager, asyncio.shield(stop), timeout=5, label="Unresponsive index provider shutdown")
            self.assertFalse(finished.is_set())
            expected = ("unknown_sent", "cancelled", "unknown_sent", None, "pending")
            self.assertEqual(self.stored_index(), expected)
        finally:
            provider.release()
            await stop
            await wait_for_runtime(self.manager, finished.wait())
        self.assertEqual(self.stored_index(), expected)
        self.assertFalse(self.manager._memory.cards)

    async def test_restore_rejects_a_local_index_settlement_waiting_without_a_provider(self):
        settlement = AsyncBarrier()
        settle_claim = self.manager.token_budget.settle_claim

        async def settle_index(claim_id, **kwargs):
            claim = self.manager._records.index[("model_token_claims", (claim_id,))]
            if claim.values["index_request_id"]:
                await settlement.pause()
            return await settle_claim(claim_id, **kwargs)

        async def returned_label():
            return LLMResponse(text=json.dumps(self.client.labels), usage={"total_tokens": 23})

        with patch.object(self.manager.token_budget, "settle_claim", settle_index):
            try:
                await self.start_indexing(returned_label)
                await settlement.wait_entered()
                if self.manager._activity.workers:
                    await asyncio.gather(*tuple(self.manager._activity.workers))
                self.assertFalse(self.manager._activity.models.tasks)
                with self.assertRaisesRegex(StateRestoreError, "memory indexing"):
                    await wait_for_runtime(self.manager, self.manager.load_state(self.path), timeout=5)
            finally:
                settlement.release()
            await self.manager.flush_memory_indexing()
            await self.manager.close()
        self.assertEqual(self.stored_index(), ("sent", "completed", "known_usage", 23, "indexed"))

    async def test_close_propagates_a_failed_index_settlement(self):
        provider = AsyncBarrier()
        await self.start_indexing(provider.pause)
        await provider.wait_entered()
        commit = self.manager._records.commit

        async def fail_settlement(records, **kwargs):
            if any(row.table_name == "model_token_claims" and row.values["index_request_id"]
                    and row.values["settlement"] != "reserved" for row in records):
                raise StatePersistenceError("Index settlement failed.")
            return await commit(records, **kwargs)

        with patch.object(self.manager._records, "commit", fail_settlement):
            with self.assertRaisesRegex(StatePersistenceError, "Index settlement failed"):
                await self.manager.close()
        self.assertTrue(self.manager._closed)
