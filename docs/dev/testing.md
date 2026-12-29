# 🛠️ AI-Team-Team Test Suite Development Guide

The `AI-Team-Team` project has an extensive suite of `unittest` test cases to ensure framework stability.

When modifying or contributing to the framework, ensure all existing tests pass and appropriate coverage is added for new features.

The [line-ending guide](Line_Endings.md) describes the LF convention, index and working-tree inspection, and conversion of existing project text files.

## 1. Running Tests

The test suite is located in the `test/` directory.
You can run all tests using standard module discovery from the project root:

```bash
./venv/bin/python -m unittest discover -s test
```

For an individual test package:

```bash
./venv/bin/python -m unittest discover -s test/test_att/test_state_persistence
```

The repository CI runs the suite on Python 3.11 through 3.13 across Linux, macOS, and Windows.

The Ubuntu/Python 3.13 matrix entry enables branch measurement, enforces the 70 percent total coverage threshold, and uploads HTML/XML reports with a 14-day retention period.

Reports are generated after successful or failed test execution, but not after a failed Coverage installation or a cancelled job.

The quality job runs Ruff and both public mypy contracts, while a separate wheel-smoke job builds, installs, and imports the package and runs the complete offline examples outside the checkout.

CI runs the full suite through `scripts.acceptance` to retain per-test outcomes, identify the source inputs, and reject skips, source edits during execution, root-level DocLib creation, and resource-leak warnings.

Separate required reliability jobs run the extended workloads on Linux, macOS, and Windows with Python 3.13.

The ordinary full-suite matrix continues to cover all nine Python and operating-system combinations.

The [current verification matrix](verification/Verification_Matrix.md) and [behavioral ledger](verification/Verification_Coverage.md) connect implemented requirements to concrete assertions.

Ordinary full-suite discovery includes all five runtime specification scenarios exactly once under `test/test_att/test_runtime_contracts/`.

That package also contains strict value contracts, identity invariants, and deterministic fixtures, while `test/test_att/test_state_integrity/` covers records, receipts, schema integrity, publication, leases, and recovery.

Run either functional package with ordinary discovery or select individual modules and methods; there is no separate phase-only acceptance profile.

The [feature-specific requirements](#8-feature-specific-test-requirements) describe regression scenarios by domain, including [cross-mechanism workloads](#cross-mechanism-regression-workloads).

Use the [performance measurement guide](Performance_Measurement.md) for reproducible timing, SQL counting boundaries, reference-validation comparisons, and CI timeout diagnosis.

Run the same quality checks locally with:

```bash
./venv/bin/ruff check src test typecheck examples scripts
./venv/bin/mypy typecheck/consumer_contract.py typecheck/activity_contract.py
./venv/bin/coverage run -m unittest discover -s test
./venv/bin/coverage html --fail-under=0
./venv/bin/coverage xml --fail-under=0
./venv/bin/coverage report
./venv/bin/python -m build
```

### Reliability Evidence and Extended Workloads

The [verification ledger](verification/Verification_Coverage.md) maps independently reviewable requirements to exact test selectors.

The creation, inbox, and governance regressions use controlled lock or receipt boundaries to exercise concurrent exports, lifecycle changes, and changes of electorate.

Mapping a selector does not establish that it ran or passed; the acceptance reports record those facts separately for their actual source digest and environment.

The source digest covers code, test fixtures, documentation, examples, maintenance scripts, configuration, and CI inputs, including maintained contract manifests and the verification ledger.

Caches and generated package metadata are excluded; historical snapshots live outside the current source areas, and new run artifacts use external evidence directories.

Use empty output directories outside the checkout to preserve previous results and avoid treating generated artifacts as tested source.

Each invocation claims its output directory before writing evidence, and a competing invocation must choose a different directory.

The following POSIX commands use temporary evidence directories; Windows users select equivalent external paths and the virtual environment's `Scripts/python.exe`.

```bash
./venv/bin/python -m scripts.acceptance --coverage --output /tmp/att-acceptance/full
./venv/bin/python -m scripts.acceptance --suite extended --seeds 8 --operations 96 --output /tmp/att-acceptance/extended
./venv/bin/python -m scripts.acceptance.summary --output /tmp/att-acceptance/summary.json /tmp/att-acceptance/full/result.json /tmp/att-acceptance/extended/result.json
```

Use `--workers` to choose how many Python processes can execute the full suite concurrently.

```bash
./venv/bin/python -m scripts.acceptance --suite full --workers 3 --output /tmp/att-acceptance/full-3
```

The default is one worker, and the extended suite uses one worker for its controlled workloads.

Every run starts with supervised discovery in a separate Python process.

The supervisor balances whole unittest modules by discovered test count and keeps suites that share fixture ownership in the same process.

Each worker runs its assigned suites sequentially with its own temporary directory, environment, log, and diagnostics.

Discovery and execution inherit the launcher's interpreter options, including its warning policy.

Workers run in owned POSIX process groups or Windows jobs so cancellation and worker failure can release their subprocesses before the final evidence is assembled.

Acceptance fails when a worker leaves subprocesses running beyond its shutdown grace period.

The supervisor checks each worker's observed test identities against its assignment and reconciles the complete run against the discovery manifest.

A process exit without a complete report, a missing identity, or a duplicate identity fails acceptance even if the executed cases all passed.

The final `result.json` includes the expected identities and records results in discovery order, along with the exit status and duration of each process.

The external evidence directory retains the discovery log under `discovery/` and worker logs under `workers/`, and combines their raw logs into the top-level `unittest.log`.

With `--coverage`, discovery and all workers record branch data independently, and the supervisor checks every input before producing one combined coverage measurement and applying the threshold.

Successful tests keep their Python stdout, stderr, and captured logging output in `unittest.log` without printing it to the console.

Failures display their test identity, captured output, and traceback on stderr, including setup, teardown, cleanup, and subtest failures.

Add `-v` or `--verbose` for per-test progress and durations while successful Python output stays in the log.

Add `-q` or `--quiet` for JSON-only console output, with raw failure details retained in the external log.

CI explicitly runs the full suite with `--suite full --all-output`, and the extended reliability jobs also use `--all-output`.

The all-output mode continuously streams each process's log to stderr, including passing-test stdout and stderr, test progress, warnings, direct log-descriptor diagnostics, coverage reports, and full failure tracebacks, without redaction or truncation.

Capture redirects operating-system descriptors 1 and 2 as well as Python streams, so native writes and inherited subprocess output stay in the raw log and do not corrupt the JSON stdout summary.

The native buffering regression uses a separately owned CRT stream and verifies that capture flushes its data before the stream is closed, without assuming that Windows exports the inline `printf` function.

When a fixture expected to succeed exits unsuccessfully, the failure includes its child report, stdout, stderr, and retained raw log, so temporary-directory cleanup does not discard the underlying error.

The stdout summary and `result.json` retain their payload-free metadata in every mode, while default human-readable stderr can contain the failed test's raw output and exception message.

All modes preserve complete logs for resource-warning checks, so hiding successful output cannot hide acceptance failures.

Worker diagnostics stay active during interpreter exit callbacks and count actual Python warning, unraisable-warning, and standard asyncio exception-handler events.

Context-inheriting Python children receive the same observers through a temporary startup module, including when their supplied environment changes `PYTHONPATH`, while existing `sitecustomize` behavior is preserved.

Children that explicitly remove the diagnostic context or disable Python startup hooks remain outside this event observation; their standard output is still captured without filtering.

Expected warnings captured by a test remain handled observations, and printing warning examples or logging similar wording does not fabricate a resource incident.

For the ordinary unittest command, `./venv/bin/python -m unittest discover -s test -b -v` buffers successful test output and shows per-test progress, but does not generate the acceptance reports or retain discarded successful output.

The extended suite exercises sixteen continuing people, one identity shared across eight teams, eight seeded relationship histories with repeated restore, and four bursts of four slow-writer producers.

The default writer workload retains 1,536 distinct configuration keys and checks two completion handles, exact eventual persistence, event-loop progress, and ownership release during close.

Increase `--seeds` or `--operations` explicitly for larger workloads without changing runtime policies or adding production deadlines.

These are controlled workload sizes rather than a claim that every possible schedule or a fixed wall-clock soak duration has been tested.

Real process exits at execution, SQLite commit, directory-swap, and recovery-notification boundaries also run in ordinary discovery.

Result metadata includes safe operation traces, numeric workload metrics, and failure stack locations without assertion payloads, locals, or tool arguments.

Raw diagnostic logs remain in the external evidence directory, and CI uploads the complete `unittest.log`, typed diagnostic events, and any `coverage.json` measurement alongside each JSON result so aggregation can verify the retained artifacts.

The aggregate gate requires full and extended results for identical source inputs and one environment, including a measured full-suite coverage gate and all five runtime specifications in ordinary discovery.

Aggregation reconciles discovery and worker exit records with the complete test inventory, durations, environment identity, and diagnostic counters, and checks instrumented full runs against the repository's configured coverage threshold.

The measured totals and branch mode in `coverage.json` must reconcile with the run percentage and the artifact hash recorded by the producer; success flags alone cannot establish coverage acceptance.

Skipped, incomplete, stale-source, mixed-environment, and failed results cannot become a passing aggregate.

Diagnostics identify a stalled test and its thread stacks without cancelling accepted local persistence commits.

See [Verification](verification/README.md) for current acceptance requirements and the distinction between local measurements, archived historical results, and platform evidence.

### Documentation and Installed Examples

Run the functional documentation-contract package with:

```bash
./venv/bin/python -m unittest discover -s test/test_att/test_documentation_contracts -t .
```

It checks current configuration defaults, result-model fields, real model-tool signatures, local guide links, documented test selectors, and complete runnable examples.

Engineering-reference checks execute the documented SQL in isolated memory, compare columns/references/checks/indexes with the declared layout, verify the request-state matrix and execution-contract defaults, and resolve each current documentation route against the behavioral ledger.

Heading-link checks cover current Markdown destinations across the guide set, including repeated headings, instead of limiting anchor validation to a selected group of user guides.

Those checks establish consistency and reference integrity; review the actual prose and behavioral assertions before claiming semantic coverage.

A complete Python fence uses an `<!-- runnable: examples/name.py -->` marker and must match the corresponding checked-in source exactly.

Integration fragments without that marker identify their required manager, runtime bindings, actors, and prior objects; they are not executed as standalone scripts.

The complete offline examples run without credentials or network access:

```bash
./venv/bin/python examples/personal_activity.py
./venv/bin/python examples/personal_activity.py --text
./venv/bin/python examples/background_tasks.py
```

Each script owns a temporary workspace and prints a small structured result.

Tests also execute the exact Markdown source and run the scripts from a temporary working directory, requiring explicit idle, stable restored identity, factual task completion, and separate attention acknowledgement.

The wheel-smoke job repeats all three variants with the installed interpreter outside the checkout and verifies that `ai_team_team` resolves inside that interpreter's environment.

Use asynchronous callbacks for observers that operate on asyncio primitives; synchronous callbacks run on background threads and require a thread-safe handoff to the event loop.

The [verification guide](verification/README.md) separates documentation contracts, full-suite behavior, extended reliability, and platform evidence.

## 2. Asynchronous Execution

Tests exercising Manager activity, asynchronous messaging, accepted commits, or shutdown use isolated event loops.

Use `unittest.IsolatedAsyncioTestCase` for those tests and ordinary `unittest.TestCase` for pure value, schema, or static documentation checks.

```python
import asyncio
import tempfile
import unittest

from ai_team_team import ATTConfig, ATTManager, Agent
from test.test_att.test_runtime_contracts._fixtures import ModelStep, ScriptedModelClient


class TestFeature(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_idle_checkpoint(self):
        client = ScriptedModelClient(
            ModelStep('{"type":"tool_call","name":"set_activity_intent","arguments":{"intent":{"kind":"idle"}}}'),
            native=False,
        )
        with tempfile.TemporaryDirectory(prefix="att-test-example-") as workspace:
            async with ATTManager(
                Agent("Person", "Researcher", client),
                ATTConfig(workspace_root=workspace, tool_calling_mode="text_react"),
                persistence_mode="volatile",
            ) as manager:
                manager.register_llm_client("test-idle", client)
                admission = await manager.activate_agent(manager.root_ai.agent_id)
                async with asyncio.timeout(30):
                    checkpoint = await manager.wait_for_activity_checkpoint(admission.admission_id, intent="idle")
                self.assertEqual(checkpoint.intent, "idle")
                self.assertEqual(client.unexpected_requests, 0)
```

This repository-local example uses the real scripted-client fixture and explicitly selects idle rather than relying on queue emptiness or an ordinary answer.

## 3. Pathing and Imports

Install the package into the project's virtual environment before test discovery, matching the CI prerequisite:

```bash
./venv/bin/python -m pip install -e ".[dev]"
```

Import ATT through its installed package and shared test fixtures through their package paths, such as `from ._support import ActivityTestCase` within a test package defining that fixture.

Use the discovery top-level directory required by the selected functional package; the commands in [Running Tests](#1-running-tests) give representative forms.

Do not derive the repository root from one fixed number of `..` components for every test: functional test packages have different nesting depths.

## 4. Test Isolation (Sandbox Environments)

Because `ATTManager` and `DocumentLibrary` dynamically generate directories (e.g. `.att_doc_libs`, `DL-AT-xxx`) and persist SQLite databases, **you must ensure tests run in an isolated sandbox** to prevent polluting the project root.

Directory-based suites may place shared clients and fixture base classes in a package-local `_support.py`.
Keep assertions and behavior-specific setup in the individual test module so changes to one support fixture do not silently alter unrelated test domains.

Give each Manager-based fixture an explicit temporary `workspace_root` and use absolute paths for fixture files and SQLite checkpoints.

The following setup uses an `IsolatedAsyncioTestCase` with a fixture Agent in `self.root_ai`.

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_team_team import ATTConfig, ATTManager


def setUp(self):
    workspace = Path(self.enterContext(TemporaryDirectory(prefix="att-test-")))
    self.manager = ATTManager(
        root_ai=self.root_ai,
        config=ATTConfig(workspace_root=str(workspace)),
        db_path=str(workspace / "state.sqlite"),
        persistence_mode="durable",
    )
    self.addAsyncCleanup(self.manager.close)
```

Register workspace cleanup first and Manager cleanup as soon as construction succeeds, so the writer closes before workspace removal even when later setup fails.

Tests that exercise paths relative to the process working directory can use a subprocess with an explicit `cwd` or a scoped directory change that restores the original directory before removing the temporary workspace.

## 5. Mocking LLM Responses

Production behavior must not detect mock types or contain test-specific branches.

Provide a scripted client implementing `LLMClientProto`, or register a generator handler and bind the test Agent to its registered model alias through the ordinary runtime integration.

Do **NOT** attempt to pass raw `MagicMock` or `AsyncMock` objects expecting the framework to automatically handle them via `isinstance` checks.

### A. Register a Mock Handler Callback

```python
        async def mock_generate(model_name, prompt, system_instruction=None, tools=None,
                                max_output_tokens=None, temperature=0.3, require_json=False):
            return '{"type":"tool_call","name":"set_activity_intent","arguments":{"intent":{"kind":"idle"}}}'

        self.manager.register_generator_handler(mock_generate)
```

This handler fragment targets Text ReAct and assumes the Agent has a handler-backed client binding; registration does not attach a client to an existing Agent whose `llm_client` is `None`.

Native fixtures must return actual `ToolCall` values, and optional indexing fixtures must return the separately requested strict JSON contract.

## 6. Concurrent State Mutations

When writing tests that evaluate `AgentTeam` mutations, respect `team.state_lock` and the task-local `manager.suppress_auto_save()` context.

Save suppression defers and merges ordinary auto-save deltas; it does not disable persistence.

For a durable batching fixture, make a valid state change under its domain lock, leave that lock before outer-scope submission, and await the resulting write before inspecting persisted state:

```python
        async with self.manager.suppress_auto_save():
            async with team.state_lock:
                team.team_progress = "Fixture progress"
            self.manager._auto_save(teams={team.team_id})
        await self.manager.flush_state()
```

Use an explicitly volatile manager or a deliberately replaced writer fixture when a test requires no database I/O throughout; suppression alone is insufficient.

Personal concurrency tests must distinguish the same Agent across teams from different Agents within one team:

- Pause a real provider request for Agent A, deliver another input for A from a different membership, and assert one coalesced admission without overlapping model calls or replacement of its captured scope.
- Admit Agent B while A remains paused and assert B can reach its own checkpoint, even when both belong to the same AgentTeam.
- Use an explicit registration, provider-entry, lock-attempt, or receipt barrier appropriate to the assertion rather than a whole-team session lock.

Current examples are [shared-person admission coalescing](../../test/test_att/test_runtime_contracts/test_personal_activity_contracts.py) and [independent people progressing without a team barrier](../../test/test_att/test_agent_activity/test_admission_and_controls.py).

Release blocking events and cancel and await fixture-owned unfinished observers in `finally`; observer cancellation must not be mistaken for cancellation of accepted personal activity.

`asyncio.sleep(0)` yields an execution opportunity but does not establish that a particular task has reached the protected boundary.

## 7. Persistence & I/O

Persistence tests must await `save_state`, `load_state`, `flush_state`, and `close`.

To test crash recovery, pause the relevant provider or executor at an explicit barrier, freeze a SQLite backup, and restore that fixed checkpoint through a fresh Manager after releasing and closing the original runtime.

Do not read an in-flight detached snapshot, let its original Journal advance, and apply the old snapshot back to the same database; that is a stale-restore rejection case, not an isolated crash checkpoint.

- Use `asyncTearDown` or `async with ATTManager(...)` so writer threads and SQLite engines are released.
- Direct mock clients used by persisted agents must be registered with `manager.register_llm_client(alias, client)` before the first auto-save.
- Close the writer manager before constructing another manager for the same database; tests that intentionally verify contention should assert `DatabaseOwnershipError`.

After saving a file delta and closing the original writer, restore it into a fresh Manager with the required model binding:

```python
restored.register_llm_client("test", self.client)
await restored.load_state(db_path)
restored_team = restored.teams[team.team_id]
self.assertIn(
    "persisted delta",
    restored_team.doc_library.read_file("delta/note.txt"),
)
```

The current schema is 18, and databases using schema 17 or earlier must be rejected before DDL.

### Reliability

Reliability changes should cover:

- Schema preflight without mutation, competing processes, abrupt writer termination, pending-delta coalescing.
- Cancellation, shared-agent context/tool scope.
- Durable UNKNOWN alert states, callback ordering and isolation, and hanging-provider shutdown behavior.

The suite's `test/test_att/test_high_hardening/` package contains reference patterns for these cases.

Tests are grouped by behavior: `test/test_att/test_agent_activity/` covers countdowns, notification suppression, and invocation scope; `test/test_att/test_agent_lifecycle/` covers retained death; `test/test_att/test_background_tasks/` covers provider suspension and owner shutdown; and `test/test_att/test_state_persistence/` covers corruption, crash recovery, and exact publication rollback.

Use the logical clock for finite sleep and timed suppression rather than real waiting, and test affected sleeping owners, never-activated owners, unaffected sleepers, inactive identities, and repeated loads separately.

Lifecycle boundary tests include restore while death waits for a team lock, pre-fence task admission, rejected death across timer expiry, resumed protected arrivals, and successful death without reactivation.

Hold returned personal, team-scoped, and synchronous-thread results at local preparation while death begins, and preserve their factual outcomes without bypassing a concurrent source ACL revocation or waiting for another owner's result.

Release a countdown's activity lock immediately before restore admission to cover the unlocked waiter handoff, and verify sleep, timed suppression, and checkpoint sampling retain ownership until their local work finishes.

Reject or cancel restoration while dormant countdowns expire, and require their original deadlines to resume after rollback with exactly one post-publication activation on success.

Exhaust scheduler capacity before admitting a person, then confirm death settles every checkpoint and personal-interaction observer even when no worker started, including cancelled observers and earlier owned admissions.

Recovery wake tests combine interrupted ownership with both Host-remediation blocks and later provider retry boundaries, including restoration that consumes the saved sleep remainder.

The crash regression terminates a subprocess after the required recovery commit and verifies the exact inverse records and restrictive foreign-key graph before another restore can publish.

### Volatile Relationship History

Volatile relationship tests must exercise:

- Normal member tools, consensual late joins, nested suppression.
- Checkpoint export followed by further changes.
- Unchanged Agent-owned fields and the absence of implicit disk writes.

### Message Withdrawal

Withdrawal tests must cover source-projection consistency in domain merges, direct SQL writes, corrupt and detached checkpoints, while preserving recipient-owned frozen views, read evidence, and captured previews.

### Topology Recovery

Topology recovery tests must keep the Manager and its parent resolver on the same authoritative index across successful restore, failed restore publication, and team creation rollback.

- Exercise save, migrate, restore, and tool-view lookup to reject obsolete parents, then force a parent-cache miss after a new migration to verify that the restored index remains live.

The `test/test_att/test_state_persistence/test_topology_index.py` module covers these parent-index recovery cases.

## 8. Feature-Specific Test Requirements

### Cross-Mechanism Regression Workloads

The following scenarios use the shared isolation, barrier, logical-clock, and exact-receipt patterns described above.

#### Registered Executions and Background Work

Use `./venv/bin/python -m unittest discover -s test/test_att/test_background_tasks -t .` for same-execution detachment, independent-resource concurrency, stop acknowledgement, late fencing, owner-only result reads, source revocation, and no-replay recovery.

Race managed-link changes against both attempt receipts and physical filesystem access, and verify that failed result bodies cannot bypass final source authorization.

Cancel queued and running stop observers during accepted commits, cancel returned outcomes during local preparation, and require shutdown to drain local finalizers without applying the external cancellation grace period to persistence.

Verify cross-owner foreground/background exclusion, actual synchronous-thread reservation lifetime, typed late failures, fatal-error propagation, and health transitions that revisit an earlier state without losing observation order.

Test mixed self-modification contracts against declared background reservations and source revocation, and verify that foreground provider bindings run instead of placeholder callables without losing the original personal Session.

Exercise nested institutional tools from source-free personal coordination, and reject both direct and interaction-based model waits while a shared reservation is held.

Distinguish opaque global claims from explicit empty source-free resolvers, including after save and restore under restrictive retained-result access.

Inject immediate, cancelled-observer, and late synchronous stop-hook framework failures, preserve concurrent factual completion, and require shutdown to propagate the failure without claiming an unconfirmed external stop.

Queue a healthy sample ahead of a timeout at the real activity lock and delay a different signal's stall receipt across its deadline; use the logical clock to verify both absence of stale stalls and rearmed future timers.

Delay the first execution of a detachment or health timer Task until after the logical clock advances, and verify that its absolute deadline is not shifted by Task scheduling.

Keep the immediate clock-advance regressions across supported Python versions, and check remaining-time waits, completion races, cancellation cleanup, and refreshed health deadlines without increasing watchdogs or adding arbitrary sleeps.

Fixtures that deliberately coordinate personal invocation state or cancel parallel personal controls must declare a foreground self-modification contract rather than rely on undeclared shared-resource independence.

#### Personal Admission, Observation, and Validation

Use `./venv/bin/python -m unittest discover -s test/test_att/test_agent_activity -t test` to verify coalescing, continuing activity, batch scope, mail presentation, request/claim settlement, finite timers, late fencing, and scoped audit/index profiles.

Tests needing a finite personal interaction must script the Agent's explicit idle control rather than treat a final answer as a runtime stop.

Wait for real worker registration, commit receipts, and lock-attempt barriers instead of assuming a fixed count of event-loop yields establishes synchronization.

The five-Agent dependency-chain regression uses one 60-second end-to-end watchdog, including final idle settlement, to accommodate slower CI runners without changing runtime safety limits.

Watchdog failures report dependency edges, worker locations, queue sizes, model-call counts, and lock states without including prompts, responses, or tool payloads.

Shared personal-runtime, governance, and parallel-audit observers use `test/async_waits.py` with a bounded 60-second default; explicitly larger scenario budgets remain explicit.

The watchdog emits state versions, accepted-operation counts, queue progress, task locations, and lock states before cancellation, so slow accepted-commit cleanup cannot erase the diagnostic snapshot.

Domain `TimeoutError` exceptions and external cancellation retain their original meaning; an observer deadline is not a production model, governance, or persistence-flush deadline.

`test/test_att/test_incremental_validation/` compares full SQL validation with incremental candidates and covers reverse dependencies, collection constraints, external database mutations, reconnects, unknown triggers, commit failure, late preparation, and cache publication order.

Governance dependency tests touch each mapped input table independently, while SQL-tracking regressions reject misleading FTS literals, comments, CTEs, definitions, and lookalike names and verify transaction rollback without an accepted receipt.

Performance regressions assert bounded SQL work and reuse of unrelated projections rather than relying only on machine-specific elapsed-time limits.

Use the [performance measurement guide](Performance_Measurement.md) for reproducible timing, SQL counting boundaries, reference-validation comparisons, and CI timeout diagnosis.

Personal-runtime regressions include corrupt activity-context restore preflight, Native sibling cancellation, instruction cancellation on both sides of source acceptance, and delayed or duplicate notification dispatch after confirmed presentation.

Exercise do-not-disturb at mail acceptance, queued admission, captured frame dispatch, and after provider entry, and check that each deferred result identifies the committed mail without claiming model presentation.

Exercise suppression during a token reservation and during a prepared sleep wake, including the case where an independent activation coalesces with preparation.

Check that a provider response with invalid tool-call structure still supplies presentation evidence for the original instruction.

Hold a library metadata acknowledgement across a concurrent file save and observer cancellation, then verify public discovery and the restored SQLite values after the acknowledgement settles.

Inject a filesystem writer failure and a SQLite trigger that changes the requested metadata projection to verify error classification and receipt rollback.

Additional transaction regressions queue an explicit save before restore admission, complete same-tool Native faults concurrently, revoke identity and team publication while topology is contended, and retire a mail recipient while ingress waits for the activity lock.

These tests distinguish rejected preparation from a successful receipt followed by observer cancellation, and verify that no unaccepted inbox row, cooldown deadline, identity, or private directory remains.

Run `./venv/bin/mypy typecheck/activity_contract.py` alongside the existing public consumer contract when editing the immutable value contracts.

#### Institutional Authority and Consensual Formation

Institutional regressions require absence of a production discussion engine, exact voluntary case ballots, actual-parent topology and acceptance, bounded resource attempts, and fresh restricted audits on the common runtime.

Use `test/test_att/test_institutional_runtime/` for the focused route, receipt-publication, candidate-source, cooldown, and health-deadline regressions.

Queue incident claims and acknowledgements behind a real parent transition, and verify that the position receipt releases claims whose owners lose their authority and that rejected former-parent operations add no attention events.

Keep a provider stop pending after an Agent's death receipt and verify that another authorized handler can immediately claim the pending incident.

Exercise optional-draft and automatic formation paths after depth-limit or parent-position changes, including a lower limit while the authoritative creation commit waits.

Queue a legitimate creator-membership removal ahead of formation acceptance, and reject the former member without leaving identities, directories, accepted initial mail, or a ghost notification.

Commit an unrelated team, document, or personal mail while another creation is waiting, then reject the waiting creation and require every independently accepted object and file to survive in both volatile and durable modes.

Cancel candidate publication before each admission gate and after its exact receipt, preserving only accepted proposals, automatic creation, and initial-work dispatch, including cleanup after captured tool authority has been revoked.

Queue a full save ahead of another task's pending publication, team creation, or revision, cancel the unaccepted operation, and restore the saved database to verify that no cancelled state or private directory is resurrected.

Cancel revisions, invitation responses, and abandonment before their receipts in both persistence modes; reject a revision after an independent mail delivery and require the accepted message and its notice to survive together.

Publish unrelated proposal changes concurrently and create a new proposal during another candidate's wait, checking that per-entity publication preserves both accepted results.

Queue a draft behind a competing proposal revision and require `STALE_REVISION` with current immutable history rather than a publication conflict or a resurrected candidate.

Remove the initiator's creator-team or intended-parent membership while initial, revision, unchanged-draft, or candidate-preparation commits are waiting, and require final authority checks to reject them.

#### Migration Timing and Audit Admission

Change live Host detachment permission during runtime or record-lock waits, and advance the logical clock beyond 600 seconds before admission to verify a fresh position event and full cooldown rather than an expired interval at publication.

Block record-digest preparation or detached graph validation before migration acceptance, advance the logical clock beyond 600 seconds, and verify the complete cooldown, matching position timestamp, exact receipt digest, and persisted evidence.

Repeat that delay inside SQLite materialization and graph validation, and coalesce the pending transition with unrelated state deltas to verify that its receipt and clock binding survive bounded writer queueing.

Cancel the observer after writer submission, reject a final clock reading, and delay observation after SQL commit; require accepted transitions to survive cancellation, rejected transactions to leave no position, and online elapsed time to count from the actual commit anchor.

Inject temporary filesystem failure partway through audit staging and require continued ordinary activity, retained incident evidence, and complete cleanup without suppressing writer failures.

Freeze runtime clock binding at institutional admission before any worker starts, retain that binding after scoped auditor teardown, and distinguish expected admission closure from actual governance errors in logs.

Behavioral assertions establish these authority boundaries; the completed migration inventory is retained only in the historical archive.

### LLM Mocks and Retries

Successful LLM mocks must accept the arguments used by their selected mode; a mock is native-capable only when `supports_native_tool_calling()` returns the literal boolean `True`.

Provider retry tests use explicit classified transient errors; tool replay tests use `RetryableToolError` and the selected execution policy rather than an error-looking string.

### Callback Dispatch

Callbacks are background observations.

Call `await manager.flush_callbacks()` before asserting their effects.

With the callback appending events to `observed`, emit from a worker thread and check order after flushing:

```python
for index in range(8):
    await asyncio.to_thread(manager._emit_callback, "on_system_event", index, {})
await manager.flush_callbacks()
self.assertEqual(observed, list(range(8)))
self.assertEqual(manager._callbacks.deferred, [])
```

Callback tests must include:

- Worker-thread emissions both before and after the dispatcher starts.
- Mixed thread/event-loop ordering, automatic wake, flush completion, neutral invocation context.
- Observer-raised and task self-cancellation, cancelled flush callers.
- Cancellation-resistant shutdown and late emissions after shutdown.

### Tool Execution and Parsing

Tool execution tests should separately cover argument correction and execution replay.

- Use malformed syntax, unknown tools, strict type mismatches, or JSON Schema violations; assert that the callable was never invoked and a typed observation is retained without terminating other people.
- Use `RetryableToolError` for `max_tool_execution_retries`, select the intended `tool_execution_retry_policy`, and opt into `Tool(retry_safe=True)` when testing the `retry_safe` policy.
- A custom result string beginning with `Error:` is a successful ordinary string unless the callable raises a typed exception.
- Native parallel invalid-call tests must preserve one result per call and classify failures without a removed turn-correction allowance.

With the team, Agent, and imports supplied by the fixture, an error-looking string is still a successful result:

```python
tool = Tool("custom", "Custom string", lambda: "Error: domain text")
result = await ToolExecutor(self.team, self.agent, self.manager).execute(
    "custom", tools={"custom": tool}
)
self.assertIs(result.status, ToolResultStatus.SUCCESS)
self.assertEqual(result.content, "Error: domain text")
```

Text parser tests must include:

- Nested containers, parentheses inside strings, escaped and triple quotes, multiline content.
- Markdown fences, Unicode, truncation, duplicate keywords, expanded arguments, and multiple actions.

### Institutional Activity and Health Assessment

Institutional tests use actual continuing personal activity and explicit tools, never a discussion adapter or synthetic standalone ballot response.

- Governance cases require every frozen voter before strict-majority authority.
- Mail opening, read receipts, model output, and observer cancellation cannot supply a missing vote.
- Accepted ballots remain authoritative after a later personal activity failure.
- Missing or tied choices leave business authority pending, and explicit renewed solicitation preserves the preceding case.
- A denied or failed attachment cannot charge a cooldown or publish a position.

Health tests cover all three operational authority modes, separate health/runtime axes, and none/queue/wake attention.

- Three protocol failures and five same-tool same-category argument failures use a 600-second observation window, with valid-response/success resets.
- Silence, waiting, ordinary denial, and provider unavailability must not become automatic personal-health accusations.
- Semantic detection is disabled without explicit Host enablement and an authorized evidence source.
- Temporary assessment unavailability retains technical evidence without stopping the person, while writer failures still propagate.

### Supervisory Lifecycle

Each assessment must use fresh registered people in a real managed temporary AT on the common scheduler, provider service, ToolExecutor, quota ledger, and writer.

Test concurrent audits, protected active contexts, restricted tool views, explicit complete findings, and cleanup after success, failure, cancellation, and shutdown.

The default 600-second total deadline includes scheduler queueing and provider waits; late responses cannot submit authority.

A full save during assessment excludes temporary identities and DocLibs but retains scoped evidence.

Restore must not replay an interrupted assessment or re-create its people.

Incidents retain stable fingerprints, occurrence generations, first/latest times, explicit claims, and acknowledgement history with no TTL or hard dropping limit.

Failure, cancellation, and restart release claims without acknowledging or deleting evidence.

### Team Creation and Shared Membership

Team creation fault-injection tests should fail before validation, during Agent/DocLib staging, and during final publication, then compare the complete Agent, team, library, parent/child, private-library, dirty-state, and filesystem snapshots.

A successfully committed team must remain registered if later personal activity fails.

Shared-membership tests must use the consensual formation workflow for ordinary APIs or `bootstrap_agent_team()` only in fixtures that explicitly provision topology.

Tests must:

- Assert that every membership in one live graph resolves to the same Agent object, including within the reconstructed graph after restore.
- Across restore, compare the persistent UUID and retained personal fields while expecting a newly reconstructed Python object; reacquire current references before further operations.
- Verify that every Agent-owned field remains unchanged and confirm that removing one membership leaves every other membership, invitation history, Agent inbox, and Private DocLib intact.

`member_configs` is reserved for creating new Agent identities and must reject legacy existing-Agent forms.

With the same Agent added to both teams and `identity_before` captured before joining, check object identity and unchanged Agent-owned state:

```python
self.assertIs(
    next(member for member in team_a.members if member is self.shared), self.shared
)
self.assertIs(
    next(member for member in team_b.members if member is self.shared), self.shared
)
self.assertEqual(self._identity_state(), identity_before)
```

### Consensual Formation

Formation tests must cover:

- All four public invitation attitudes, explicit `None` as externally indistinguishable no-response.
- Exact-revision authorization, material and no-op revisions, renewed consent.
- Optional supplied candidates, exact source invocation, explicit publication, accepted-subset eligibility.
- Zero-invitee automatic creation, confirmed completion, abandonment notifications.
- Optional late joining, initiator self-membership with addressed initial work.
- Per-request concurrency, trusted bootstrap auditing/tool exclusion, Agent inbox persistence, schema corruption, and restore rollback after inbox publication.

### Private Agent DocLib

Private Agent DocLib tests must create agents through `register_agent` or a supported team-creation path.

Cover:

- One-library-per-UUID ownership, shared-agent reuse.
- Missing invocation context, team-ACL/public/link denial, archive read-only behavior.
- Explicit publish collision/overwrite behavior, lifecycle rollback, current-schema corruption, and the absence of private body text from transcripts, callbacks, and message history.

The `test/test_att/test_private_doclib/` package contains the baseline end-to-end cases.

### Selective Episodic Memory

Selective episodic-memory tests must cover:

- Disabled-mode zero indexing/tool exposure, one card per eligible committed personal invocation, interrupted-boundary exclusion.
- Isolated label calls, owner-only search and recall.
- Character- and token-bounded continuation that reconstructs long single lines and Unicode without gaps or duplication, Segment-version mismatch rejection.
- Ephemeral recall cleanup, explicit compact retention, Journal immutability, private/tool-body redaction.
- FTS5 gating, Agent deletion semantics, restore corruption, and membership changes that leave all Agent-owned memory untouched.

The suite's `test/test_att/test_episodic_memory/` package contains the baseline end-to-end cases for this optional mode.

### Incremental Memory Persistence

Incremental memory tests use real SQLite and independently gated member/indexer responses to verify commits before the originating personal activity finishes, both with constructor-bound persistence and after restore.

Cover:

- New nested teams whose identity registration is still batched, segment/card/reference-only deltas.
- Index failure and cancellation, actual recovery of processing index jobs.
- Distinct parent/creator dependencies after migration, immutable source replay, and insert-only dependencies that leave existing Agent, team, and DocLib rows and files unchanged.

### Agent Instructions and Nonblocking Delegation

Personal-runtime tests must assert that persistent Agent `system_instructions` reach Text ReAct, Native, auto-selected Native, and no-tool provider requests together with the invocation-scoped AgentTeam instructions.

Delegation returns creation or consent references without awaiting child business activity; an explicit initial task becomes addressed mail.

Only operations that actually wait for another model introduce wait-graph edges, and those tests must cover arbitrary transitive cycles and one-slot acyclic progress.

Detached tasks that inherit a completed ContextVar chain must not be treated as active dependencies.

### Token-Based File Reading

Token-based file-reading tests must cover:

- Many short lines, extremely long single lines, Unicode, normalized mixed line endings.
- Exact continuation without gaps, range validation, file-version changes.
- Registered/provider/host/conservative/strict counters, failover counter changes.
- Private and team reads, ACL and managed-link checks, decoding failures, and the rule that only returned content counts against `max_read_tokens`.

Invoke model-facing reads through `ToolExecutor` or establish both active Agent and AgentTeam ContextVars; direct `Tool.__call__()` has no model identity from which to resolve a counter.

The suite's `test/test_att/test_file_reading/` package contains the model-context integration cases, while `test/test_gated_reader.py` covers the standalone reader.

### Communication

Communication changes must cover:

- Strict tool context, all three institutions, explicit Root Agent principals, parent deduplication, lineage routes.
- Complete exact-case strict ballots, queue delivery and rejection of unsupported wake, stale successors, directionality, endpoint revocation.
- Idempotent delivery, rollback, restart recovery, and malformed request/approval/agreement combinations.

Use bounded, condition-based waits for detached personal voting and authoritative commits rather than short sleeps or a one-second completion budget.

An ordinary answer returning does not mean a personal ballot has been submitted, and a candidate terminal status is not public until its exact transaction is acknowledged.

Timeout diagnostics should show request and approval states, vote counts, and worker locations without exposing rationale, message bodies, or tool arguments.

Observe background tasks when they are registered and retain their completion outcomes so removed or replaced live entries cannot hide failures in negative-path tests.

Only report an observer timeout when its deadline actually expires, and propagate worker exceptions without relabeling them.

Register asynchronous cleanup as soon as a fixture owns a Manager so failures and cancellations still close every writer before workspace removal.

### Agent and AgentTeam Discovery

Run the focused cases with `./venv/bin/python -m unittest discover -s test/test_att/test_discovery -t .`.

Cover:

- One-based inclusive entity positions, the 30-result default without an explicit-range cap, empty and truncated range metadata.
- Strict integers, type selection, case-insensitive OR substring matching, and deterministic `A, a, B, b` ordering with stable ties.
- Verify active Root, idle, busy, shared, membership-free, and dependency-chain Agents remain discoverable while inactive and audit-scoped identities and teams are excluded.
- Assert the exact public field allowlist, no private-content search, no Agent-owned mutation or depth-cache update, and unchanged consent, communication Agreement, and document ACL checks.
- Capture actual Text ReAct, Native, personal, governance, and formation inputs to reject automatic global directory injection while preserving personal identity and existing memory.
- Check explicit tool observations, unsupported actor or pagination-mode overrides, live-page changes, internally consistent counts under parallel changes, migration freshness, and save/restore without a discovery index.
- Exercise synchronous discovery through the real background callback dispatcher while registering, archiving, reactivating, and deleting Agents.
- Use controlled publication barriers to reject mixed team-status fields, mixed old/new restore registries, failed-restore state, and audit identities exposed during a failed team creation.

### Personal-Inbox Governance

Use normal Text ReAct or Native clients that explicitly invoke `open_agent_mail` and `submit_governance_choice`; standalone synthetic JSON responses must not stand in for Agent ballots.

Cover:

- Continuing personal instructions and history, no automatic private-file injection, read-receipt independence, voluntary unanswered mail.
- Strict choice schemas, immutable idempotent votes, complete participation, ties and explicit new cases.
- Shared-Agent serialization, absence of whole-team barriers, and continuing activity while cases remain pending.

Preserve all four formation attitudes and prove that `None` and `no_response` remain domain semantics rather than email states.

Cover:

- Failover timeout and caller cancellation, late-choice rejection, durable migration progress.
- Submission rollback, schema corruption, exact mailbox-to-case ownership, append-only ballots, and authoritative commits made inside an outer auto-save suppression batch.
- Reject unrecognized decision statuses and derive authoritative communication ballot projections from the accepted case rather than independently supplied summaries.
- Cover interrupted Native submissions and their next ordinary interaction, fatal parallel-tool cleanup before invocation-lock release, and admission checks after waiting for a lock during shutdown or restore.
- Verify multi-principal `PROCESSING` consistency, exact sibling-order rollback after failed migration commits, and rejection of non-finite governance timestamps without changing the live manager.

The `test/test_att/test_personal_governance/` package contains focused integration cases.

The membership voting cases in `test/test_att/test_institutional_runtime/` exercise the ordinary inbox in Native and Text activity, independent live and final visibility, owner-only private ballots, final tallies, and the effect of a member leaving before closure.

They also cover staged mail rollback, cross-team query denial, durable and volatile membership joins, and contradictory final tallies on restore.

The mail read transaction cases exercise overlapping formation snapshots, revoked execution authority, and cancellation on both sides of SQLite acceptance.

### Personal Activity Lifecycle Boundaries

The `test/test_att/test_agent_activity/` package includes real-client and SQLite regression cases for restore finalization, synchronous interaction dependencies, answer observation, and revocable foreground execution authority.

Cover post-publication cancellation and commit failure, admission attempts during reconstruction, and close while recovery still owns accepted local work.

Exercise self-dependencies, longer identity cycles, parallel nested observers, one-slot acyclic progress, and cancellation without waiting for a downstream provider.

Verify that technical model/tool budgets and scope checkpoints do not produce empty completed answers, while an explicit idle or sleep choice remains observable.

Test both asynchronous and synchronous cancellation-resistant tools, inherited child contexts, rejected new managed writes after a later admission, and successful settlement of a file operation accepted before cancellation.

### Team Conversations and Personal Direct Chat

Run `./venv/bin/python -m unittest discover -s test/test_att/test_conversations -t .` for authoritative conversations and personal relationships.

Exercise actual Text and Native personal invocations, including repeated provider call IDs in distinct requests, without using ordinary model answers as publications.

Serialize joining, leaving, sending, edits, withdrawal, and archive closure with deterministic lock and writer barriers.

Race full saves, queued proposal snapshots, cancellation, and real writer failures with off-registry membership staging; require atomic proposal and identity publication, unique reserved names, complete cleanup, and successful retry after restore.

Verify complete personal views, frozen departure projections, rejoin gap exclusion, current-team author authority, metadata filtering, independent reply access, source-version changes during token counting, and read failures without false receipts.

Verify that Text and Native reads acknowledge only actual checkpointed observations, cancelled Native siblings leave prepared bodies unread, and cancellation after observation acceptance retains both body and read fact in SQLite.

Cancel Host reads before returning their bodies and require exact restoration of earlier read watermarks and explicit unread overrides; reject forged or stale compensation proofs in both runtime and SQL, and preserve proof scope during delta coalescing.

Race personal detail changes with retirement in both lock orders and require active-identity revalidation and lifecycle serialization.

Check 1,200-second withdrawal windows, committed-edit deadline renewal, persistent personal deletion, retained unread previews, unchanged read facts, and detail/count separation.

Test directional fourth-message rejection, both block owners, explicit refusal lifting, crossed requests, immutable accepted historical requests, final-unblock generations, failed-write refunds, and restart-safe exact delivery receipts.

Inject corrupt source, view, interval, preview, request, operation, and owner references into real SQLite databases and require original runtime objects and DocLib files to remain unchanged.

Test nonpublication receipt command/status mismatches, missing or foreign message and revision references, wrong friendship principals and generations, and valid historical replay after later edits, withdrawal, relationship resets, and personal-control changes.

Use staging and real writer barriers to race archive finalization with child creation, migration, cancellation, and restore; require reservation cleanup after failure and reject dissolved parents in SQL as well as runtime admission.

Reject schema 12 before DDL and test that later queued team metadata cannot replace accepted interval-derived membership.

Use [Personal Conversations](../Personal_Conversations.md) and [Recovery and Publication](../Database/Recovery_and_Publication.md) for archive-finalization and publication boundaries.
