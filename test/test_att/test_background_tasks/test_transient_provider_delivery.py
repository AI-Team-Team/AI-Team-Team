"""Check provider entry and persistent evidence after a transient observation."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team_team import LLMResponse
from ai_team_team.core import utils
from ai_team_team.core.adapters import HandlerClientAdapter
from test.test_att.test_agent_activity._support import call, idle

from ._support import BackgroundTestCase, contract

from test.text_replies import tool_reply


class TransientProviderDeliveryTests(BackgroundTestCase):
    async def retained_result(self, text):
        self.manager.config.executions.retain_results_after_source_revocation = True
        self.manager.register_tool("fixture_result", func=lambda: text, execution_contract=contract())
        handle = await self.start("fixture_result")
        await self.finish(handle)
        return handle

    def matches_read(self, message, handle):
        row = self.manager._records.index.get(("executions", (message.get("source_execution_id"),)))
        return row is not None and any(source.get("execution_id") == handle.execution_id
                                       for source in row.values["source_references"])

    def assert_expired_prompt(self, prompt, handle, text):
        (message,) = [message for message in prompt if self.matches_read(message, handle)]
        self.assertEqual(message["content"], "[transient tool result expired before presentation]")
        self.assertNotIn(text, repr(prompt))

    async def test_authority_is_rechecked_in_the_provider_task_in_each_delivery_mode(self):
        activity = self.manager._activity
        original_call = activity.models._call
        for requests in (1, 5):
            with self.subTest(requests=requests):
                self.manager.config.activity.model_requests_per_invocation = requests
                text = f"SYNTHETIC_RETAINED_RESULT_{requests}"
                handle = await self.retained_result(text)

                async def change_authority(client, kwargs, *options):
                    if any(self.matches_read(message, handle) for message in kwargs["prompt"]):
                        self.manager.config.executions.retain_results_after_source_revocation = False
                    return await original_call(client, kwargs, *options)

                self.steps(call("read_background_task_result", {"execution_id": handle.execution_id}), idle())
                with patch.object(activity.models, "_call", change_authority):
                    admission = await self.manager.activate_agent(self.root.agent_id)
                    await self.wait(admission)
                await self.settle()
                self.assert_expired_prompt(self.client.requests[-1].prompt, handle, text)

    async def test_sync_provider_and_handler_recheck_authority_after_thread_admission(self):
        manager = self.manager
        manager.config.activity.model_requests_per_invocation = 1
        invoke_sync = utils._invoke_sync_provider
        loop = asyncio.get_running_loop()
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                text = f"SYNTHETIC_THREAD_RESULT_{wrapped}"
                handle = await self.retained_result(text)
                prompts = []
                responses = iter((call("read_background_task_result", {"execution_id": handle.execution_id}), idle()))

                def generate(prompt, **kwargs):
                    prompts.append(prompt)
                    return next(responses)

                alias = f"thread-fixture-{wrapped}"
                provider = HandlerClientAdapter(alias, generate) if wrapped else SimpleNamespace(generate=generate)
                manager.register_llm_client(alias, provider)
                self.root.llm_client = provider

                async def hold_worker(function, **kwargs):
                    def run():
                        if prompts:
                            changed = threading.Event()

                            def revoke():
                                manager.config.executions.retain_results_after_source_revocation = False
                                changed.set()

                            loop.call_soon_threadsafe(revoke)
                            if not changed.wait(10):
                                raise TimeoutError("Test did not revoke source retention.")
                        return function(**kwargs)

                    return await invoke_sync(run)

                with patch.object(utils, "_invoke_sync_provider", hold_worker):
                    admission = await manager.activate_agent(self.root.agent_id)
                    await self.wait(admission)
                await self.settle()
                self.assertEqual(len(prompts), 2)
                self.assert_expired_prompt(prompts[-1], handle, text)

    async def test_transient_content_can_be_processed_without_persisting_the_arguments(self):
        manager = self.manager
        manager.config.activity.model_requests_per_invocation = 1
        library = manager.libraries[self.root.private_doc_library_id]
        received = []

        async def check_material(sample: str) -> str:
            received.append(sample)
            return "Checked"

        manager.register_tool("check_material", func=check_material, execution_contract=contract())
        for native in (True, False):
            with self.subTest(native=native):
                manager.config.tool_calling_mode = "native" if native else "react"
                text = f"SYNTHETIC_TEMPORARY_INPUT_{native}"
                library.write_file("note.txt", text)
                read = call("read_private_file", {"path": "note.txt"}) if native else LLMResponse(
                    text=tool_reply('read_private_file', path='note.txt'),
                )
                check = call("check_material", {"sample": text}) if native else LLMResponse(
                    text=tool_reply('check_material', sample=text),
                )
                self.steps(read, check, idle(native=native))
                admission = await manager.activate_agent(self.root.agent_id)
                await self.wait(admission)
                await self.settle()
                self.assertEqual(received[-1], text)
                path = str(Path(self.workspace.name) / f"redacted-arguments-{native}.sqlite")
                await manager.save_state(path)
                with closing(sqlite3.connect(path)) as database:
                    for table in ("agent_messages", "system_memory_events", "execution_payloads"):
                        self.assertNotIn(text, repr(database.execute(f"SELECT * FROM {table}").fetchall()), table)

    async def test_redacted_result_read_preserves_only_the_required_source_identity(self):
        handle = await self.retained_result("SYNTHETIC_RESULT_SOURCE")
        self.steps(call("read_background_task_result", {"execution_id": handle.execution_id}),
                   call("read_background_task_result", {"execution_id": handle.execution_id, "start_line": 1}), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        await self.settle()
        (source,) = [row.values["content"] for row in self.records("execution_payloads")
                     if row.values["content_kind"] == "input" and row.values["content"]["transient"]
                     and row.values["content"]["arguments"]]
        self.assertEqual(dict(source["arguments"]["kwargs"]), {"execution_id": handle.execution_id})
        path = str(Path(self.workspace.name) / "source-binding.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=self.manager.root_ai).execution_state,
                         "completed")
