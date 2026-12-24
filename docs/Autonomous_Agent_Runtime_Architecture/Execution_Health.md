# Execution Health, Evidence, and Attention

ATT records health observations for registered executions using signals and timers declared by the Host's executor integration.

This document explains how those observations are ordered, how supported deadlines work, and how health relates to execution facts, owner attention, cancellation, and supervision.

## What an Execution Health Observation Means

Execution state records whether the admitted operation is queued, running, completed, failed, or confirmed cancelled.

Health records observations about that operation through `healthy`, `degraded`, `stalled`, `error`, or `unknown`.

Attention records whether the owner has explicitly handled the information, and uncertainty qualifies what is presently known about the external outcome.

These dimensions can describe different facts at the same time.

| Observed situation | Meaning |
| --- | --- |
| Running with stalled health | A supported observation warrants investigation while no terminal result has been confirmed |
| Running and healthy with required attention | A healthy report followed an earlier problem, whose attention remains unacknowledged |
| Failed with acknowledged attention | The owner handled the failure information without changing the outcome |
| Completed with required attention | The result is accepted and awaits the owner's explicit handling |
| Historical running with an unconfirmed outcome | The last recorded state survives interruption without claiming fresh external verification |

A returned remote job identifier confirms only the operation that the registered executor actually performed.

The Host defines whether that operation covers submission alone or follows the remote job through completion.

## Declaring Supported Signals

`ToolExecutionContract.health_signals` lists the signals an executor can report.

The supported declarations are `heartbeat`, `progress`, and `provider`, with an empty tuple as the default.

Optional `heartbeat_timeout_seconds` and `progress_timeout_seconds` require their corresponding signal and a finite positive duration.

No automatic stall timer is installed when both timeout fields are absent.

A long-running quiet operation therefore has no invented heartbeat requirement merely because it runs for a long time.

The exact declaration fields and a custom binding example appear in [Executor Integration](Executor_Integration.md#health-reports-and-deadlines).

## Accepting a Report

The running binding reports through its `ExecutorCall.report_health` callback, or trusted Host code uses the corresponding manager API for that live execution.

The service validates that the runtime still owns the execution, that it has actually started, and that the signal is declared.

An ordinary executor context cannot report another execution's health by selecting its ID.

Reports accept a health classification, a signal kind, and a small typed evidence object.

| Evidence field | Accepted value |
| --- | --- |
| `sequence` | Nonnegative literal integer |
| `units_completed` | Nonnegative literal integer |
| `provider_status` | `running`, `completed`, `failed`, `stalled`, or `unavailable` |

Unknown keys, booleans used as integer counters, arbitrary narrative, raw arguments, and result bodies are rejected.

These fields retain classified evidence rather than allowing a generic health channel to store private execution content.

A provider report labelled completed still updates health evidence only.

The binding's actual returned result determines the registered execution's terminal outcome.

### Ordered Observation and Notification

Each accepted observation has a positive per-execution `observation_index`.

That sequence determines the latest health projection even when wall-clock timestamps are equal or adjusted.

Nonhealthy observations require owner attention in the execution record.

ATT sends an ordinary execution notice for a nonhealthy observation, confirmed cancellation, or unconfirmed outcome when the execution has already entered the background.

For a foreground execution, ATT records the same evidence and returns the outcome through the waiting invocation when it is available.

Only consecutive identical nonhealthy reports with the same signal and evidence coalesce.

For example, degraded, error, and degraded are three observations even if both degraded reports contain the same payload.

Returning to the earlier state after an intervening transition supplies new evidence that must be preserved.

Healthy reports remain observations and refresh the corresponding live signal sample after acceptance.

They do not implicitly acknowledge previously required attention.

## Heartbeat and Progress Deadlines

Each configured timer starts from actual executor start and uses the runtime monotonic clock.

The monitor runs in a fresh context and uses the execution's recorded identity to publish evidence.

An accepted healthy report refreshes only that signal's sample.

A healthy heartbeat can establish recent worker contact while a separate progress deadline still expires.

The service uses the declared report classification and sample, without inferring progress by parsing tool output or requiring a particular counter increment.

Suppose an operation declares a 30-second heartbeat timeout and a 60-second progress timeout.

1. Actual dispatch anchors both initial deadlines.
2. A healthy heartbeat at 20 seconds moves the heartbeat deadline to 50 seconds.
3. A healthy heartbeat at 45 seconds moves that deadline to 75 seconds.
4. With no accepted healthy progress sample, the progress deadline remains 60 seconds and can produce stalled health then.
5. A later accepted healthy progress report refreshes the progress deadline while preserving the earlier observation and attention history.

These illustrative durations belong to this explicitly configured binding.

The automatic-detachment threshold has a different purpose and remains independently configured.

Crossing a background threshold changes how the owner waits, while a health deadline records supported evidence that attention may be needed.

### Slow Commits and Deadline Races

Accepted samples and timeout decisions share the activity-state protection used for their authoritative transitions.

A timeout computed from an obsolete sample cannot publish over a newer accepted sample after waiting for the writer.

The monitor remembers which signal deadline it has already reported and retains other crossed deadlines across awaited commits.

This prevents a slow heartbeat observation from losing an independently expired progress deadline or repeatedly reporting the same expiration.

Timers wait for an absolute deadline, so delayed scheduling checks the existing elapsed time instead of starting another full timeout interval.

Observer cancellation after a healthy report commits still refreshes its accepted live sample.

## Owner Queries and Handling

`inspect_background_task` reports execution, latest health, attention, uncertainty, cancellation request, and acknowledged suspension separately.

The always-present task summary uses those facts without reading protected results.

A running task can contribute to both a live-execution count and stalled health, so adding the summary counters does not produce a task total.

Stalled health ceases to contribute to its unresolved-attention summary after acknowledgement, while the health observation remains queryable.

Reading an execution notice or a protected result does not acknowledge attention.

Explicit acknowledgement records the owner's handling without changing a failed result, clearing an external block, or replaying the operation.

Ordinary execution notices follow the owner's sleep and suppression preferences, while their source observations remain accepted evidence.

## Cancellation, Shutdown, and Interruption

A health observation supplies no automatic cancellation, restart, or replay authority.

An operation suspected of stalling can still have live external effects, so a stop request needs its declared cancellation protocol and actual acknowledgement.

A returned result retains its local acceptance finalizer and cannot be replaced by an obsolete health timer or an unacknowledged stop request.

Shutdown fences further managed effects and settles accepted observations and outcomes while bounding external waiting.

Restore retains observation order and last-confirmed execution facts without restarting the old monitor or contacting an external provider.

An unfinished execution becomes explicitly unconfirmed according to its interruption evidence, and the same eligible owner can receive a protected recovery notice.

The owner may deliberately investigate later using current bindings and live authority.

## Relationship to Health Supervision

Execution health describes one admitted operation and its declared technical evidence.

Supervisory assessment separately evaluates an admitted subject and evidence under the temporary audit team's contract.

There is no universal health score that converts a long runtime, quiet output, permission denial, or suspected stall into a finding against the Agent.

The configured protocol and argument-error detectors retain their own thresholds and logical observation identities.

Confirmed integrity violations receive immediate trusted protection, while an assessment threshold requests investigation without granting intervention authority.

See [Supervisory Team](../Supervisory_Team.md) for those evidence, aggregation, and incident rules.

## Implementation and Behavioral Evidence

The [execution health service](../../src/ai_team_team/core/manager/executions/health.py) orders reports and timers, and [task queries](../../src/ai_team_team/core/manager/executions/queries.py) derive owner-visible health and summary projections.

The [health-transition tests](../../test/test_att/test_background_tasks/test_health_transitions.py), [deadline tests](../../test/test_att/test_background_tasks/test_health_deadlines.py), and [deadline-wait tests](../../test/test_att/test_background_tasks/test_deadline_waits.py) exercise report coalescing, independent timers, cancellation settlement, and delayed scheduling.
