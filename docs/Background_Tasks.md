# Registered Execution and Background Tasks

ATT allows Agents to run registered tool operations in the background while continuing other personal activity.

This document explains task registration, admission, resource coordination, result access, and execution controls in ATT.

Each task remains owned by the Agent that started it and continues the same registered operation across foreground waiting and background execution.

It does not create another model-driven copy, change personal memory, or decide whether a business objective is complete.

## Why Executions Have an Independent Lifetime

A person may need a long-running export, analysis, or file operation while also reading mail or participating in another conversation.

The execution service keeps ownership of the admitted operation while the person's model activity continues through its usual serial runtime.

When an execution needs the owner's later judgment, it returns accepted information to that runtime so the same person can decide what to do.

An execution captures its original scope and authority references at admission.

The owner can subsequently change personal scope or team memberships, while the execution still acts only under its original scope and applicable live permissions.

This lets personal task ownership remain continuous without treating old team access as a permanent grant.

## Registration and Admission

Every tool declares its effects, required scope, background permission, and applicable mutation safety independently of retry policy and result storage.

Undeclared custom tools remain foreground-only with conservative shared-resource exclusion.

Only an affirmative `ToolExecutionContract(background_allowed=True, ...)` allows explicit background admission or automatic detachment.

The [executor integration reference](Autonomous_Agent_Runtime_Architecture/Executor_Integration.md) lists every contract field, valid combination, binding hook, resource claim, and health-report format, with a custom binding example.

Self-modifying and undeclared effects cannot run in the background, and detachable mutations require a declared safety contract.

Private DocLib writes create work artifacts rather than modifying the owner's identity, instructions, model binding, Working Context, or lifecycle.

The built-in private write, move, and delete tools declare background-eligible artifact effects with managed-lease safety; private ownership, archive protection, path validation, and library/resource locking still apply.

Executor results and later judgments return to the same owner's personal activity rather than allowing a background worker to rewrite that person's model context.

The Host registers executor bindings; models cannot supply arbitrary Python, a callable, an executor, another owner, or policy overrides.

Strict arguments, current scope, authorization, auditors, resource claims, and an execution identity precede actual dispatch.

```python
from ai_team_team.core.activity.contracts import ToolExecutionContract

manager.register_tool(
    inspect_records,
    execution_contract=ToolExecutionContract(
        effects=("read_only",), background_allowed=True, required_scope="personal",
    ),
    resource_resolver=lambda scope, arguments: (),
)
handle = await manager.start_background_task("inspect_records", {}, actor=owner)
```

This fragment assumes an existing `inspect_records` callable and a configured manager; the complete executable example appears below.

An empty resolver is an explicit source-free independence declaration, not a default for tools that access shared files or external state.

## Same Execution, Different Observation

The default automatic-detachment threshold is 120 seconds from actual executor dispatch, including subsequent retry and backoff but excluding initial queue and preflight time.

Explicit background admission returns a handle after its receipt without waiting for an execution result.

An ordinary foreground call returns either its completed observation or one handle when eligible work crosses the threshold.

The operation is never restarted merely to detach, and its original model call does not later receive a second tool reply.

Crossing the detachment threshold is not a failure, cancellation, retry, or execution-deadline expiry.

Later outcomes notify only the same owner, who can deliberately inspect the task and result.

For example, a Native response may request a quick lookup and an eligible slow export together.

The lookup produces its normal observation, while the export produces a task handle if it crosses its actual-start deadline before completion.

The batch can then close with exactly one observation for each issued call.

The export's later result becomes a separately accepted task source, which the owner can inspect during a later request or after an eligible wake.

Queueing and validation time are excluded because they do not establish that the executor has started.

Retry and backoff after start belong to the original execution's elapsed lifetime, so repeated attempts cannot restart the detachment countdown.

Persisted attempt and outcome timestamps respect the order of their execution evidence even if the runtime wall clock moves backward.

Retries and control requests respect the latest accepted execution progress.

Stop and suspend acknowledgements are recorded at or after their control requests, and notifications use the time of the event that generated them.

A handle acknowledges admitted ownership and background visibility while preserving the operation's real queued, running, or terminal state.

## Independent Task Dimensions

| Dimension | Values and meaning |
| --- | --- |
| Execution | `queued`, `running`, `completed`, `failed`, or `cancelled`; describes the registered operation's factual state. |
| Health | `healthy`, `degraded`, `stalled`, `error`, or `unknown`; depends only on declared execution evidence. |
| Attention | `none`, `required`, or `acknowledged`; records the owner's explicit handling independently. |
| Uncertainty | `outcome_unconfirmed=True` retains the last-confirmed execution fact without claiming its current external state is known. |
| Suspension | Acknowledged provider control evidence exposed by `TaskView.suspended`, not a sixth execution state. |

A returned remote job ID confirms only the registered submission operation, not completion of the remote job or business objective.

Descriptions and labels are metadata and do not set execution, health, or attention state.

Lists and searches inspect owner-filtered metadata without scanning protected result bodies.

Reading a result does not acknowledge attention; `acknowledge_background_task()` is a separate explicit operation.

Reading a task notification also does not acknowledge the task's attention state.

Execution health uses declared signals and retained evidence: an unsupported heartbeat or a legitimate lack of intermediate output is not itself a fault.

`unknown` represents insufficient supported evidence, while `stalled` represents suspected lack of progress even when the execution still runs.

A health observation alone does not replay, restart, cancel, or mark an execution failed; actual terminal outcomes and explicit control acknowledgements retain their separate authority.

The [signal and deadline contract](Autonomous_Agent_Runtime_Architecture/Executor_Integration.md#health-reports-and-deadlines) defines optional timers independently of the detachment threshold.

See [Execution Health, Evidence, and Attention](Autonomous_Agent_Runtime_Architecture/Execution_Health.md) for the complete report and timer lifecycle, notification coalescing, and owner handling.

These dimensions describe common situations that one success flag cannot express.

| Situation | Execution | Health | Attention |
| --- | --- | --- | --- |
| An export returned successfully but its owner has not reviewed it. | `completed` | `healthy` | `required` |
| A supported progress deadline expired while the operation remains live. | `running` | `stalled` | `required` |
| The owner acknowledged a terminal error. | `failed` | `error` | `acknowledged` |

Acknowledgement records handling, so a failed operation remains failed after acknowledgement.

An unconfirmed outcome adds another necessary qualification after interruption or an unsupported stop.

The last recorded `running` state then remains historical evidence while inspection explicitly reports that its present external outcome is unknown.

Summary counters distinguish that uncertainty from verified live execution.

## Querying Owned Executions

The task tools list, search, and inspect the same owner's records across personal and team scopes.

Ordinary background listings include explicitly background and detached executions, while quick foreground operations remain outside that default task view.

The Host can explicitly include foreground execution history through its supported list API.

Search uses registered tool names, descriptions, and labels without scanning protected inputs or result bodies.

Metadata selection does not grant another person access, even when several owners acted in the same AT or used the same tool.

Pagination cursors belong to the selected owner and filters, so a cursor from one query cannot be reused to inspect somebody else's task records.

ATT retains a bounded set of recently issued cursors for the current runtime, so start a fresh listing without a cursor if an earlier one is no longer valid.

An acknowledged terminal record remains available to explicit queries even when it no longer contributes to an unresolved-attention count.

Result bodies are retrieved separately through the owner-authorized, version-bound content reader, which applies the configured retained-source policy.

### Host Queries for Retained Execution History

The Host can call `manager.list_agent_execution_history(agent_id)` to query the retained execution records of a retained, archived, or dead Agent by their stable ID.

The method returns a tuple of immutable `ExecutionHistoryEntry` values in creation order, including previously committed records restored from a checkpoint.

The view contains execution IDs, status, timing, outcome uncertainty, and stop evidence.

A stop request without an accepted acknowledgement appears as `stop_status="unconfirmed"` even when a separate result has already established the execution's outcome.

A confirmed stop is retained as separate evidence if the execution completes while the stop hook is still answering.

`stop_requested` and `stop_confirmed` distinguish a recorded request from confirmed stopping.

The query preserves the Agent's lifecycle state, and execution parameters and result bodies remain subject to their respective access rules.

## Model-Visible Task Summary

Every ordinary personal model request includes a lightweight task summary, including when all counts are zero.

It covers the same owner's explicit background and detached executions across personal and team scopes, without including task bodies or creating another personal activity.

Foreground executions enter these counts only if they detach.

| Summary count | Included executions |
| --- | --- |
| Queued or running | Executions in that state with no unconfirmed outcome and no acknowledged suspension. |
| Completed, failed, or cancelled | Terminal executions whose attention is still `required`. |
| Suspended | Executions with an acknowledged suspension whose last execution state remains `running`. |
| Stalled health | Executions whose latest health observation is `stalled` and whose attention is not `acknowledged`. |
| Requiring attention | Executions whose attention is `required`, independently of execution or health state. |
| Unconfirmed outcomes | Executions retaining `outcome_unconfirmed=True`. |

These counts can overlap: one running execution may also have stalled health and require attention.

Adding the counters therefore does not produce a total number of tasks.

Acknowledging a terminal task removes it from the terminal attention count while preserving its history for authorized list, search, inspection, and result access.

Task counts do not read results, acknowledge attention, or decide that business work is complete.

## Resources, Writes, and Retries

Canonical `ResourceClaim` values identify read/write footprints, directory descendants, and actual managed-link targets across owners.

Conflicting operations serialize, while independent operations can proceed concurrently.

Serialized writes may overwrite content read earlier; ATT adds no optimistic write-version requirement or overwrite confirmation for ordinary collaborative writes.

Read-continuation version checks remain necessary to reject stale multi-part reads and do not change that write contract.

Aliases, managed links, current membership, and ACLs are revalidated at applicable attempt, physical access, and result-acceptance boundaries.

Tool effects, `retry_safe`, typed transient failures, retry count, and backoff remain separate declarations.

Permission and business denials do not cause automatic replay, and eligible execution faults may apply the configured per-Agent, per-tool cooldown.

`activity.tool_cooldown_seconds` defaults to 600 seconds; `activity.cooldown_downtime="include"` counts offline time, while `"exclude"` preserves the remaining cooldown.

Later checkpoints and exports reuse an expired cooldown's zero sample until another fault establishes a new cooldown.

Executors holding shared reservations cannot synchronously wait for nested personal model activity; they send addressed information instead.

Suppose two Agents read the same team document, derive different revisions, and later write it.

Resource coordination ensures that their conflicting writes execute serially and use valid live authority.

The later accepted content may still overwrite the earlier revision, since serialization cannot determine whether one person's reasoning incorporated another person's change.

The participants can adopt their own collaborative review or merge process when that matters to their work.

## Protected Results and Stopping

Every background execution uses protected result storage, whether explicitly started or automatically detached.

A tool declared `result_storage="transient"` still uses protected storage when its background result is accepted.

Both storage modes enforce the same result ownership and applicable source checks.

In durable mode, an authorized owner can read a committed background result after the original invocation ends or the manager restarts.

Retrieval uses the accepted record without rebinding the historical tool or executor or rerunning the operation.

`read_background_task_result()` uses the effective model's content-token budget and supports line, character, and file-version continuation.

The tool's foreground observation is transient, and reading a slice leaves the protected source result available for later retrieval.

By default, an owner may read a result lawfully acquired and committed before source permission was later revoked.

Setting `executions.retain_results_after_source_revocation=False` requires current original-source authority without deleting history, borrowing another scope, or rereading an external source automatically.

That policy does not authorize a result whose source access failed at acceptance, and it never overrides transient storage.

A stop request is retained separately from actual acknowledgement; request, timeout, and Python task cancellation alone do not prove an external operation stopped.

Queued work can cancel without dispatch.

For cooperative coroutines, ATT waits within the configured grace period for local cancellation evidence.

Only a declaration of `cancellation="provider"` or `"isolated"` enables a bound stop hook, and only literal `True` confirms external stopping.

An interrupted execution restored without a live binding can record a stop request and its uncertainty without reconnecting to the executor.

Bindings declaring `suspension="provider"` implement `async suspend(execution_id)` and acknowledge only by returning literal `True`.

Unacknowledged suspension falls back to termination, and unconfirmed stopping retains uncertainty with a Host risk event.

External hook waiting is bounded; returned outcomes and accepted local persistence commits settle without an arbitrary flush timeout.

Before capturing retained death, the manager drains already returned local outcomes for that owner while preserving source authorization checks.

New managed effects remain fenced after the owner dies or execution authority is revoked.

Restoration retains interrupted evidence and owner references without replaying, polling, or reconnecting old external work.

### Result Acceptance and Later Source Revocation

Source authority is checked while executing and again before a new result is accepted.

If a source grant disappears before that acceptance, the service rejects the protected content and can publish a constant framework denial without retaining the denied body.

This applies to content embedded in an exception as well as a successful result.

Once the authorized result is committed, the default retention policy lets its owner continue reading that personal record after a later source revocation.

The restrictive Host setting instead rechecks the original source authority when the body is requested.

It uses the execution's original scope and provenance, so a new membership cannot be borrowed to reinterpret an old access.

For a directory listing, retained provenance includes its requested directory and the managed links that supplied visible entries.

A real directory entry depends on the directory itself, so links beneath it do not become sources of that entry.

`read_background_task_result()` references the execution it reads and applies the same retention policy when ATT commits the observation for the model.

In restrictive mode, a revocation that commits before that observation is accepted prevents its delivery.

For example, a peer-message result revalidates membership in the original AgentTeam, while a public-library listing revalidates the visibility of its captured libraries.

An incident result revalidates the owner's authority to observe each captured incident within the original scope.

Opaque external provenance fails closed when current source authority cannot be established, while an explicitly source-free operation has no source grant to revalidate.

### Cancellation and Returned Outcomes

A cancellation request identifies an intended control action, while acknowledgement identifies what the executor actually stopped.

A queued operation can confirm that it never dispatched.

A started coroutine or provider operation requires the capability and evidence described by its binding.

An unresponsive stop hook leaves uncertainty and prevents further managed effects rather than inventing a cancelled terminal result.

If an executor returns a result while cancellation is being requested, local result preparation and its commit finalizer preserve the known outcome and recheck source authority.

Slow persistence at that point does not turn returned work into an outstanding external wait.

Lifecycle transitions and shutdown allow the accepted local finalizer to settle while bounding waits on external work whose outcome has not returned.

After a restart, an old external job identifier supplies evidence for the owner's deliberate investigation.

Starting another operation is a new admission with its own identity and authority checks, keeping the earlier uncertain record available for comparison.

## Complete Offline Example

Run `./venv/bin/python examples/background_tasks.py` from the repository after installation.

The file uses `DemoClient` from the adjacent [personal activity example](../examples/personal_activity.py); save both files together when copying them into another project.

The Host explicitly suppresses ordinary reminders for this example and reads the accepted result itself, so the example needs no provider network calls.

Its async observer runs on the event loop; a synchronous callback runs in a worker thread and must use a thread-safe loop handoff before touching asyncio primitives.

<!-- runnable: examples/background_tasks.py -->

```python
"""Inspect an owner-authorized background result without a network provider."""

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from ai_team_team import ATTConfig, ATTManager, Agent
from ai_team_team.core.activity.contracts import SuppressionPreference, ToolExecutionContract
from personal_activity import DemoClient


async def run_demo(workspace: Path) -> dict[str, Any]:
    workspace.mkdir(parents=True, exist_ok=True)
    client = DemoClient(answer=False)
    owner = Agent("Owner", "Researcher", client)
    async with ATTManager(owner, ATTConfig(workspace_root=str(workspace)),
                          db_path=str(workspace / "tasks.sqlite")) as manager:
        manager.register_llm_client("demo", client)
        # This Host-controlled demo inspects results explicitly instead of
        # waking the owner for ordinary task reminders. Delivery still occurs.
        await manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=owner)
        committed = asyncio.Event()

        async def observe(event: str, metadata: dict[str, Any]) -> None:
            if event == "execution_outcome_committed":
                committed.set()

        manager.on_system_event = observe

        async def count_records() -> str:
            return "The example counted 7 records."

        manager.register_tool(
            count_records,
            execution_contract=ToolExecutionContract(
                effects=("read_only",), background_allowed=True, required_scope="personal",
            ),
            resource_resolver=lambda scope, arguments: (),
        )
        handle = await manager.start_background_task("count_records", {}, actor=owner)
        # This is an observer deadline, not a persistence flush timeout.
        async with asyncio.timeout(30):
            await committed.wait()
        view = manager.inspect_background_task(handle.execution_id, actor=owner)
        result = await manager.read_background_task_result(handle.execution_id, actor=owner)
        assert view.execution_state == "completed"
        assert view.attention_state == "required"
        assert "7 records" in result.content
        assert manager.inspect_background_task(handle.execution_id, actor=owner).attention_state == "required"
        acknowledged = await manager.acknowledge_background_task(handle.execution_id, actor=owner)
        assert client.calls == 0
        await manager.save_state()
    return {"admission": handle.status, "execution": view.execution_state,
            "attention": acknowledged.status, "durability": handle.durability}


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="att-task-example-") as directory:
        result = asyncio.run(run_demo(Path(directory)))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
```

The returned summary distinguishes background admission, factual execution completion, attention acknowledgement, and durability.

See [API Reference](user/API_Reference.md), [Tool System](Tool_System.md), [Personal Activity](Personal_Activity.md), [State Persistence](State_Persistence.md), and the [execution flowchart](flowcharts/Background_Tasks.md).
