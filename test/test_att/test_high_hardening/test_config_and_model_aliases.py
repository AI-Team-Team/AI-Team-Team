import asyncio
import multiprocessing
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ai_team_team import (
    AmbiguousTeamContextError,
    ATTConfig,
    ATTException,
    ATTManager,
    Agent,
    AuditResult,
    AuditStatus,
    DatabaseOwnershipError,
    LLMGenerationError,
    StateRestoreError,
)
from ai_team_team.core.utils import generate_with_retry
from ai_team_team.database.persistence import (
    DatabaseStore,
    PersistenceCoordinator,
)
from ai_team_team.tool import get_default_tools

from test.text_replies import answer_reply


class EchoClient:
    async def generate(self, prompt, system_instruction=None, **kwargs):
        return answer_reply('complete')


def _write_and_hold(db_path, workspace, ready, release):
    import warnings

    warnings.filterwarnings("ignore", category=ResourceWarning)

    async def run():
        client = EchoClient()
        manager = ATTManager(
            Agent("ProcessRoot", "Architect", client),
            ATTConfig(workspace_root=workspace),
            db_path=db_path,
            persistence_mode=("durable" if (db_path) else "volatile"),
        )
        manager.register_llm_client("process-model", client)
        team = manager.create_agent_team(manager.root_ai, parent=manager.root_ai)
        await manager.save_state()
        ready.put(team.team_id)
        release.wait(10)

    asyncio.run(run())

class TestHighHardening(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="att_high_")
        self.client = EchoClient()

    async def asyncTearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_numeric_config_validation_applies_to_mutation(self):
        for field in ("working_context_message_limit", "max_delegation_depth", "parent_failover_timeout_seconds"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                ATTConfig(**{field: 0})
        config = ATTConfig(max_tool_execution_retries=0, tool_execution_retry_backoff_factor=0,
                           model_token_limits={"disabled": 0}, activity={"llm": {"max_retries": 0, "backoff_base_seconds": 0}})
        with self.assertRaises(ValueError):
            config.working_context_message_limit = 0
        with self.assertRaises(ValueError):
            config.model_token_limits["bad"] = -1
        with self.assertRaises(ValueError):
            config.model_max_output_tokens.update({"bad": 0})
        self.assertFalse(hasattr(config, "strict_state_persistence"))

    def test_config_mappings_reject_blank_keys_and_preserve_exact_spelling(self):
        for field, value in {
            "model_registry": " provider model ",
            "model_token_limits": 0,
            "model_max_output_tokens": 1,
            "model_tokenizer_configs": " tokenizers/model.json ",
            "tool_prompt_modes": "compact",
        }.items():
            with self.subTest(field=field):
                valid = {" exact name ": value}
                blank = {" \t\n ": value}
                config = ATTConfig(**{field: valid})
                mapping = getattr(config, field)
                with self.assertRaisesRegex(ValueError, "nonblank"):
                    ATTConfig(**{field: blank})
                with self.assertRaisesRegex(ValueError, "nonblank"):
                    setattr(config, field, blank)
                with self.assertRaisesRegex(ValueError, "nonblank"):
                    mapping.update(blank)
                self.assertEqual(getattr(config, field), valid)

    def test_config_string_mappings_reject_blank_values(self):
        for field in ("model_registry", "model_tokenizer_configs"):
            with self.subTest(field=field):
                config = ATTConfig()
                mapping = getattr(config, field)
                with self.assertRaisesRegex(ValueError, "nonblank"):
                    ATTConfig(**{field: {"alias": " \t "}})
                with self.assertRaisesRegex(ValueError, "nonblank"):
                    mapping["alias"] = " \t "
                self.assertEqual(mapping, {})

    def test_invalid_tool_prompt_modes_raise_value_error_on_runtime_mutation(self):
        config = ATTConfig(tool_prompt_modes={"read_file": "compact"})
        for value in (["compact"], {"mode": "compact"}, "unsupported"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Prompt mode"):
                    config.tool_prompt_modes["read_file"] = value
                with self.assertRaisesRegex(ValueError, "Prompt mode"):
                    config.tool_prompt_modes.update({"read_file": "full", "another_tool": value})
                self.assertEqual(config.tool_prompt_modes, {"read_file": "compact"})

    async def test_runtime_execution_scales_are_validated(self):
        config = ATTConfig(workspace_root=self.tmpdir)
        for field in ("model_requests_per_invocation", "tool_batches_per_invocation", "notification_frame_limit"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                setattr(config.activity, field, 0)
        self.assertFalse(hasattr(config, "subagent_discussion_rounds"))
        self.assertFalse(hasattr(config, "turn_failure_policy"))

    async def test_save_lists_every_agent_without_stable_alias(self):
        root_client = EchoClient()
        manager = ATTManager(
            Agent("Root", "Architect", root_client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        team = manager.create_agent_team(manager.root_ai, parent=manager.root_ai)
        team.members[0].llm_client = EchoClient()
        path = os.path.join(self.tmpdir, "aliases.db")
        with self.assertRaisesRegex(ValueError, "Root") as raised:
            await manager.save_state(path)
        self.assertIn(team.members[0].name, str(raised.exception))
        await manager.close()
    async def test_model_name_is_not_alias_without_identity_binding(self):
        client = EchoClient()
        client.model_name = "claimed-name"
        manager = ATTManager(
            Agent("Root", "Architect", client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        with self.assertRaises(ValueError):
            await manager.save_state(os.path.join(self.tmpdir, "model-name.db"))
        manager.register_llm_client("claimed-name", client)
        await manager.save_state(os.path.join(self.tmpdir, "model-name.db"))
        await manager.close()
