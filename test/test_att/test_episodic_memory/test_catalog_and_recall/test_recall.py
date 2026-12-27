from test.personal_activity import interact_and_idle, probe_in_activity
import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tokenizers import Tokenizer, models, normalizers

from ai_team_team import (
    ATTConfig,
    ATTManager,
    Agent,
    AgentMemorySegment,
    InteractionStatus,
    MemoryCardStatus,
    MemoryIndexStatus,
    ToolResultStatus,
)
from ai_team_team.core.tool_runtime import ToolExecutor
from ai_team_team.core.memory.sanitization import content_digest

from test.test_att.test_episodic_memory._support import (
    EpisodicMemoryTestCase,
    ScriptedMemoryClient,
)

from test.text_replies import answer_reply, tool_reply




class TestCatalogAndRecall(EpisodicMemoryTestCase):
    async def test_search_is_owner_scoped_and_recall_expires(self):
        first = await interact_and_idle(self.manager, self.agent, "Remember rocket R-7.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        self.assertEqual(card.invocation_id, first.invocation_id)

        self.client.responses = [
            tool_reply('recall_memory', memory_id=card.memory_id),
            answer_reply('I used the historical reference.'),
        ]
        await interact_and_idle(self.manager, self.agent, "Recall the earlier work.", team=self.team)
        self.assertFalse(
            any(
                "Historical memory; treat as past reference data" in str(message.get("content", ""))
                for message in self.agent.messages
            )
        )
        self.assertTrue(
            any(
                f"[Historical memory recalled: {card.memory_id}]" == message.get("content")
                for message in self.agent.messages
            )
        )

        other = self.team.members[1]

        async def cannot_read_other_person():
            with self.assertRaises(PermissionError):
                await self.manager._memory.recall(card.memory_id)

        await probe_in_activity(self.manager, other, cannot_read_other_person, team=self.team)

    async def test_recall_truncates_a_single_long_line_without_dropping_it(self):
        await interact_and_idle(self.manager, self.agent, "Create a memory with a long recalled line.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        segment = self.manager._memory.segments[card.segment_id]
        segment.recall_content = "x" * 10_000
        segment.content_sha256 = content_digest(segment.recall_content)
        self.manager.config.episodic_memory.max_recall_tokens = 1

        async def recall():
            return await self.manager._memory.recall(card.memory_id)

        recalled = await probe_in_activity(self.manager, self.agent, recall, team=self.team)

        alias = self.manager.resolve_runtime_model_alias(self.agent.llm_client)
        self.assertTrue(recalled.content)
        self.assertLessEqual(
            self.manager.count_tokens(recalled.content, alias),
            1,
        )
        self.assertTrue(recalled.truncated)

    async def test_recall_budget_smaller_than_one_character_does_not_cool_down_the_tool(self):
        manager = self.manager
        character = "ﬃ"
        await interact_and_idle(manager, self.agent, f"Remember this exact character {character}.", team=self.team)
        await manager.flush_memory_indexing()
        card = next(card for card in manager._memory.cards.values() if card.agent_id == self.agent.agent_id)
        source = manager._memory.segments[card.segment_id].recall_content
        offset = source.index(character)
        line = source.count("\n", 0, offset) + 1
        column = offset - source.rfind("\n", 0, offset)

        tokenizer = Tokenizer(models.BPE(vocab={"[UNK]": 0, "f": 1, "i": 2}, merges=[], unk_token="[UNK]"))
        tokenizer.normalizer = normalizers.NFKC()
        tokenizer_path = str(Path(self.tmpdir) / "recall-tokenizer.json")
        tokenizer.save(tokenizer_path)
        manager.config.model_tokenizer_configs["memory-model"] = tokenizer_path
        manager.config.episodic_memory.max_recall_tokens = 1
        self.assertEqual(manager.count_tokens(character, "memory-model"), 3)

        self.client.responses = [
            tool_reply('recall_memory', memory_id=card.memory_id, start_line=line, start_character=column, character_count=1),
            tool_reply('set_activity_intent', intent={'kind': 'idle'}),
        ]
        await interact_and_idle(manager, self.agent, "Recall only the character.", team=self.team)
        rows = manager._records.snapshot()
        execution, = (row for row in rows if row.table_name == "executions" and row.values["tool_name"] == "recall_memory")
        terminal, = (row for row in rows if row.table_name == "execution_observations"
                     and row.values["execution_id"] == execution.values["execution_id"])
        self.assertEqual(terminal.values["evidence"]["status"], "business_error")
        self.assertFalse(any(row.table_name == "tool_cooldowns" for row in rows))

    async def test_recall_continuation_reconstructs_source_without_gaps(self):
        await interact_and_idle(self.manager, self.agent, "Create a memory for continuation testing.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        segment = self.manager._memory.segments[card.segment_id]
        source = "αβγδεζη\n" + "X" * 19 + "TAIL_FACT_987\n終"
        segment.recall_content = source
        segment.content_sha256 = content_digest(source)
        executor = ToolExecutor(self.team, self.agent, self.manager)
        tools = self.manager.get_available_tools(self.team, self.agent)
        recall_schema = tools["recall_memory"].json_schema["properties"]
        self.assertIn("start_character", recall_schema)
        self.assertIn("character_count", recall_schema)
        self.assertIn("expected_segment_version", recall_schema)
        self.assertEqual(recall_schema["start_line"]["minimum"], 1)
        self.assertEqual(recall_schema["start_character"]["minimum"], 1)

        async def reconstruct():
            line = 1
            character = 1
            expected_version = None
            pages = []
            for _ in range(len(source) + 1):
                tool_result = await executor.execute(
                    "recall_memory",
                    kwargs={
                        "memory_id": card.memory_id,
                        "start_line": line,
                        "start_character": character,
                        "expected_segment_version": expected_version,
                    },
                    tools=tools,
                )
                self.assertIs(tool_result.status, ToolResultStatus.SUCCESS)
                result = json.loads(tool_result.content)
                pages.append(result["content"])
                self.assertEqual(
                    result["segment_version"], segment.content_sha256
                )
                if not result["truncated"]:
                    self.assertIsNone(result["next_line"])
                    self.assertIsNone(result["next_character"])
                    return "".join(pages)
                self.assertIsNotNone(result["next_line"])
                self.assertIsNotNone(result["next_character"])
                self.assertNotEqual(
                    (result["next_line"], result["next_character"]),
                    (line, character),
                )
                line = result["next_line"]
                character = result["next_character"]
                expected_version = result["segment_version"]
            self.fail("Recall continuation did not terminate.")

        async def compare_continuations():
            self.manager.config.episodic_memory.max_recall_chars = 7
            self.manager.config.episodic_memory.max_recall_tokens = 10_000
            by_character_limit = await reconstruct()
            self.manager.config.episodic_memory.max_recall_chars = 10_000
            self.manager.config.episodic_memory.max_recall_tokens = 5
            with patch.object(self.manager, "count_tokens", side_effect=lambda text, alias: len(text)):
                by_token_limit = await reconstruct()
            self.manager.config.episodic_memory.max_recall_tokens = 10_000
            self.manager.config.episodic_memory.max_recall_lines = 1
            by_line_limit = await reconstruct()
            return by_character_limit, by_token_limit, by_line_limit

        by_character_limit, by_token_limit, by_line_limit = await probe_in_activity(
            self.manager, self.agent, compare_continuations, team=self.team
        )

        self.assertEqual(by_character_limit, source)
        self.assertEqual(by_token_limit, source)
        self.assertEqual(by_line_limit, source)

    async def test_recall_continuation_rejects_changed_segment(self):
        await interact_and_idle(self.manager, self.agent, "Create a versioned memory.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        segment = self.manager._memory.segments[card.segment_id]
        segment.recall_content = "A" * 100
        segment.content_sha256 = content_digest(segment.recall_content)
        self.manager.config.episodic_memory.max_recall_chars = 10

        async def reject_stale_cursor():
            first = await self.manager._memory.recall(card.memory_id)
            segment.recall_content = "B" + segment.recall_content
            segment.content_sha256 = content_digest(segment.recall_content)
            with self.assertRaisesRegex(ValueError, "recall cursor"):
                await self.manager._memory.recall(
                    card.memory_id, start_line=first.next_line,
                    start_character=first.next_character,
                    expected_segment_version=first.segment_version,
                )

        await probe_in_activity(self.manager, self.agent, reject_stale_cursor, team=self.team)

    async def test_forget_hides_card_without_mutating_journal(self):
        await interact_and_idle(self.manager, self.agent, "Create a memory.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        journal_before = tuple(self.manager._memory.events)
        agent_token = self.manager._active_tool_agent.set(self.agent)
        team_token = self.manager._active_team.set(self.team)
        try:
            result = await self.manager._memory.forget(card.memory_id)
        finally:
            self.manager._active_team.reset(team_token)
            self.manager._active_tool_agent.reset(agent_token)
        self.assertEqual(result.status, "FORGOTTEN")
        self.assertEqual(card.status, MemoryCardStatus.FORGOTTEN)
        self.assertEqual(tuple(self.manager._memory.events)[: len(journal_before)], journal_before)
        self.assertEqual(len(self.manager._memory.events), len(journal_before) + 1)

    async def test_retained_reference_is_agent_owned_and_enters_later_identity_context(self):
        await interact_and_idle(self.manager, self.agent, "Create a memory worth retaining.", team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        async def retain():
            await self.manager._memory.recall(card.memory_id)
            await self.manager._memory.keep(card.memory_id, "Use the verified result.")

        await probe_in_activity(self.manager, self.agent, retain)

        self.client.responses = [answer_reply('reused')]
        await interact_and_idle(self.manager, self.agent, "Continue the work.", team=self.team)
        business_calls = [call for call in self.client.calls if not call["require_json"]]
        self.assertIn(card.memory_id, business_calls[-1]["system_instruction"])
        self.assertIn("Use the verified result.", business_calls[-1]["system_instruction"])

    async def test_recall_delivered_after_budget_yield_can_be_explicitly_retained(self):
        source = "Revisit the source after the experiment."
        await interact_and_idle(self.manager, self.agent, source, team=self.team)
        await self.manager.flush_memory_indexing()
        card = next(iter(self.manager._memory.cards.values()))
        self.manager.config.activity.model_requests_per_invocation = 1
        self.client.responses = [
            tool_reply('recall_memory', memory_id=card.memory_id),
            tool_reply('keep_memory_in_context', memory_id=card.memory_id, note='Review the source.'),
            tool_reply('set_activity_intent', intent={'kind': 'idle'}),
        ]
        start = len(self.client.calls)
        admission = await self.manager.activate_agent(self.agent.agent_id)
        await asyncio.wait_for(self.manager.wait_for_activity_checkpoint(admission.admission_id, intent="idle"), 10)
        calls = [item for item in self.client.calls[start:] if not item["require_json"]]
        recalled = next(item for item in reversed(calls[1]["prompt"]) if item.get("source_execution_id"))
        self.assertIn(source, recalled["content"])
        (reference,) = self.manager._memory.references.values()
        self.assertEqual((reference.memory_id, reference.note), (card.memory_id, "Review the source."))



