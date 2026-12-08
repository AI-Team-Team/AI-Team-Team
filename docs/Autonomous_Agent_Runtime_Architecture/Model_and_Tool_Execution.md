# Model, Tool, and Executor Coordination

ATT coordinates provider requests and registered operations through common admission, ownership, accounting, and acceptance boundaries.

Provider generation advances the person's interpretation of its context, while a registered tool performs an explicitly admitted operation.

Each needs its own identity and factual evidence because its lifetime can extend beyond the wait that originally observed it.

The common services preserve those facts across retries, cancelled observers, background detachment, and recovery.

## Provider Requests

Ordinary activity, temporary audit participants, and optional indexing share bounded model dispatch and atomic alias-based quota accounting.

Their trusted lifecycle profiles retain distinct provenance rather than impersonating Root or starting another activity for the indexing beneficiary.

At invocation entry the personal runner captures the concrete client and quota alias together for capability selection, model labels, and requests.

Auxiliary generation within that invocation uses the captured client and alias.

The next invocation resolves changes to the model binding or forwarded handler.

The explicit model-input estimate includes prompt content, system instructions, eligible notification content, and transmitted tool definitions and JSON Schema.

Prompt and maximum-output capacity are reserved before dispatch, factual usage settles once, confirmed-unsent requests refund, and unknown sent usage remains charged conservatively.

The framework estimate permits normal differences from provider tokenization while enforcing its detected budget boundary.

One zero-limit alias is disabled even when an estimated request budget happens to be zero.

The provider-neutral client interface receives `list[Tool]`, with adapters translating schemas to the actual SDK protocol.

### Request and Quota Lifecycle

An ordinary personal provider attempt proceeds through distinct preparation, dispatch, and settlement boundaries.

1. Capture the invocation's concrete client and alias and prepare a fresh valid context frame.
2. Estimate the explicit input and configured maximum output capacity required by the request.
3. Atomically accept the request and budget reservation with the concrete Agent, frame, and presentation-claim references.
4. Acquire permitted provider capacity and record dispatch evidence around the actual call.
5. Validate the response and generation before accepting personal output or allowing subsequent tool effects.
6. Settle usage and presentation from the known outcome, retaining uncertainty when sending or usage cannot be established.

Reservations prevent concurrent Agents, audit participants, and indexers from spending the same remaining alias budget.

Audit requests bind their scoped participant and assessment evidence, while optional indexing binds its retained beneficiary, source segment, and input digest.

Both use the shared reservation and settlement service with their own provenance instead of creating an ordinary personal frame for the indexing beneficiary or a permanent ordinary owner for a temporary auditor.

Settlement returns unused capacity when usage is known and refunds confirmed absence of dispatch.

Potentially spent capacity remains accounted for after transport loss, so a restart cannot turn an uncertain request into newly available credit.

The physical request/claim combinations are specified in [Model Requests, Presentation, and Token Settlement](../Database/Request_and_Token_States.md).

Capturing client and alias together also prevents a Host binding change midway through an invocation from labelling a response or charging quota to a different provider.

The next invocation resolves the updated binding, including a changed forwarded generator handler under an existing alias.

Historical alias evidence continues to identify the resource that actually accepted the earlier request.

A foreground tool using `generate_with_retry(..., manager=manager)` has an auxiliary request under its current invocation and captured model binding.

Its retries keep the tool's original prompt and instruction, share the same Agent's provider slot and model quota, and leave ordinary notification presentation and the unfinished Native tool batch with the parent request.

## Retry and Availability

Defaults are three extra attempts, a one-second exponential base, a thirty-second Full Jitter cap, a 120-second request timeout, a 600-second whole-sequence budget, and a sixty-second recoverable re-admission delay.

For retry index `k` starting at one, ATT draws from `0..min(cap, base * 2 ** (k - 1))`.

A valid provider wait instruction is an independent lower bound and may exceed the jitter cap.

Admission waits, requests, checkpoint work, provider waits, and backoff consume the sequence budget.

A provider wait beyond the remaining budget ends the sequence and preserves earliest-admission evidence rather than sending early.

Typed authentication, configuration, programming, and validation faults require Host remediation instead of periodic transient recovery.

Quota failures belong to the binding that made the request.

If the Host has already selected a different provider with remaining capacity, the old invocation ends and a fresh invocation evaluates the current binding and its quota.

Parent resource decisions retain their exhausted provider for the lifetime of the pending attempt, including when a handler changes under the same alias.

Adapters must represent one upstream attempt or explicitly budget their SDK's retries within ATT's limits.

Timeout and cancellation requests do not prove that a synchronous or cancellation-resistant local provider call stopped.

The dispatcher retains the live local owner/capacity claim until actual completion, fences late results, and does not refund unknown usage unconditionally.

Remote work after lost transport or process lifetime remains uncertain; ATT does not claim physical control of an external provider.

### Interpreting the Time Budgets

The single-request timeout bounds a particular provider attempt, and the whole-sequence budget limits the combined admission, preparation, attempts, and delays for one retry sequence.

The retry count limits additional attempts even when time remains.

Provider earliest-retry evidence can further delay a permitted next attempt.

For example, a recoverable response may require waiting longer than the sequence's remaining budget.

ATT ends that sequence and records the availability boundary instead of holding an invocation indefinitely or violating the provider's requested delay.

A subsequent eligible recovery uses the same person's validated current context and pending information.

It does not automatically replay a tool that the person previously issued.

Clearing model unavailability after Host remediation permits reevaluation of the resource.

The operation preserves spent quota, provider wait evidence, and local request ownership until the actual call ends.

A synchronous provider can continue using its worker thread after its asyncio waiter has timed out, so freeing local capacity immediately would falsely permit overlapping live ownership.

Generation and request checks fence that late response from a newer personal context.

## Registered Operations

Text ReAct and Native share strict parsing, signature/type/schema validation, the auditor, typed outcomes, execution retries, and invocation-scoped identity.

An execution records its owner, actual invocation or authenticated Host origin, captured scope/generation, validated registered operation, source provenance, and protected input before side effects begin.

Auditor denial or invalid arguments create no fictitious dispatched attempt.

Each actual execution retry has its own attempt evidence and follows the separately configured typed retry policy.

Retry safety does not grant background permission.

Self-modifying and undeclared effects cannot detach, and omitted custom contracts remain foreground-only.

Eligible execution faults may create the default ten-minute same-Agent/tool cooldown for new calls only.

Correctable input, missing paths, ordinary denial, and business refusal do not impose that cooldown.

Denied cooling calls neither extend the deadline nor cancel previously accepted healthy executions, and expiry does not replay a failed operation.

The `tool_cooldown` result reports a finite remaining duration at rejection in whole seconds, rounded up for display in Text ReAct and Native.

If calculating the duration overflows, the rejection reports that the remaining time is too large to display.

Concurrent same-Agent/tool faults serialize their cooldown record versions, and the candidate monotonic deadline becomes live only after its matching accepted receipt.

Observer cancellation after acceptance preserves that boundary, while rejected persistence cannot replace it with an unaccepted cooldown.

### Classified Feedback and Replay Permission

Argument validation occurs before actual executor dispatch, and the auditor evaluates an admitted operation's intended use before an attempt runs.

An invalid argument or permission denial gives the model a factual correction opportunity without claiming that the external operation executed.

Actual attempts retain separate evidence so transient execution retry can be distinguished from another model choosing a new call.

The tool's typed retry configuration determines whether the same execution may make another attempt.

Its background declaration independently determines whether the owner may stop waiting synchronously.

An operation can be safe to continue in the background while being unsafe to replay, such as a remote submission that may already have created a job.

A same-Agent/tool cooldown limits new admissions after an eligible execution fault.

The observation identifies the remaining time, allowing that person to choose another action while already admitted healthy executions retain their own lifetime.

This preserves the distinction between one failing registered operation and the availability of an entire AgentTeam or another person's tools.

## Detachment and Resources

Explicit background admission and automatic detachment use the same original execution, attempts, result, and ownership.

The configurable default threshold is 120 seconds from actual executor start, including retries/backoff and excluding initial preflight/queueing.

Absolute monotonic deadlines prevent delayed timer scheduling from restarting that interval.

Completion and promotion serialize their accepted transitions so a Native call receives either its completed result or one task-handle observation.

A later outcome is an accepted protected result and owner notice, not a second observation for the old provider call ID.

Detached workers start with deliberately seeded execution authority and cannot inherit mutable personal windows, unfinished batches, caller transactions, or stale dependency chains.

Cross-owner resource reservations serialize conflicting physical paths, directory descendants, managed-link targets, and both move endpoints in deterministic order.

Independent resources may proceed concurrently, and a blocked queue entry does not prevent unrelated eligible work from using executor capacity.

Unresolved external independence uses conservative exclusion or an explicitly trusted Host responsibility rather than inferred safety.

Live ACL, lifecycle, generation, binding, and reserved-resource checks apply at protected access and final publication.

Resource serialization and atomic publication permit semantic last-writer overwrite; they do not detect every modification derived from an older read.

### One Execution Across the Foreground Boundary

Execution admission fixes the owner, original scope, arguments, binding, and effect declaration before work starts.

Automatic detachment changes the observation returned to the issuing tool call and the task's visibility to its owner.

The running operation and its attempt identities remain the same.

Consider a Native batch containing a quick lookup and a long-running eligible export.

The lookup returns its normal result, and the export returns one handle when its detachment boundary wins against completion.

Those two observations close the batch, allowing another model request to consider new information.

When the export finishes, its accepted outcome and owner notice provide a new source for deliberate inspection.

The worker's execution authority is narrower than the person's future activity.

Moving to another team cannot retarget that export or give it the new team's grants.

Resource claims also identify actual protected targets, so retargeting a managed link cannot silently move an admitted write to an unreserved file.

### Resource Coordination and Its Limits

Resource exclusion is shared by foreground and background operations across owners.

Two reads of the same declared resource can coexist, while an overlapping write waits for the conflicting reservation.

Subtree claims cover affected descendants, and a move coordinates its source and destination together.

This protects physical execution order and publication boundaries.

If two people both read version A and later write different replacements serially, the second write can still supersede the first person's interpretation.

Applications that need an additional semantic merge or approval procedure must deliberately supply one through their own work process.

## Outcomes and Controls

The five execution states remain independent of health, attention, suspension/cancellation requests, acknowledgements, and uncertainty.

Cancelling queued work prevents dispatch, while a running operation needs a meaningful declared acknowledgement before it can be recorded as stopped.

A known returned outcome owns local finalization and cannot be replaced by speculative cancellation merely because persistence is still settling.

Synchronous work retains its reservation until actual return; cancelling a Future does not stop its thread.

Unacknowledged work loses managed mutation authority and produces factual uncertainty and Host risk evidence.

Shutdown bounds external waits while accepted local outcomes and commits settle without an arbitrary persistence deadline.

A terminal execution result describes the registered operation's factual outcome.

For a tool whose contract is submitting a remote job, successful submission can return a job ID while the remote business work remains unfinished.

Bindings should define that boundary clearly so task inspection reports precisely what completed.

Cancellation follows an evidence protocol.

Queued work can be stopped before dispatch, while started work needs actual cooperative completion or a supported provider acknowledgement.

If the result has already returned, its local finalizer owns acceptance and source revalidation even while a cancellation observer is waiting.

A retained uncertainty annotation describes the last known fact when stopping cannot be confirmed.

See [Tool System](../Tool_System.md) for parser and retry configuration and [Background Tasks](../Background_Tasks.md) for executor registration, result access, attention, and cancellation APIs.

## Implementation and Behavioral Evidence

The [model dispatcher](../../src/ai_team_team/core/manager/activity/models.py), [execution admission](../../src/ai_team_team/core/manager/executions/dispatch.py), [outcome service](../../src/ai_team_team/core/manager/executions/outcomes.py), and [resource coordinator](../../src/ai_team_team/core/manager/executions/resources.py) own these boundaries.

The [provider-binding tests](../../test/test_att/test_agent_activity/test_invocation_provider_binding.py), [model-request tests](../../test/test_att/test_agent_activity/test_model_requests.py), [detachment tests](../../test/test_att/test_background_tasks/test_detachment.py), and [resource/privacy tests](../../test/test_att/test_background_tasks/test_resources_and_privacy.py) exercise actual ownership, timing, and authority behavior.
