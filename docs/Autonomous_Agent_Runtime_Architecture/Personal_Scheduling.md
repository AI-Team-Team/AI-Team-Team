# Personal Scheduling and Continuation

ATT admits model-driven activity by stable Agent identity rather than by team membership or discussion round.

## One Owner

An Agent has one coordinated personal activity, one bounded invocation at a time, one Working Context, and continuous owned memory across memberships.

Registration is inert until authoritative admission and runtime bindings are ready.

`activate_agent()` returns a new `QUEUED` admission or a `COALESCED` reference to the existing owner admission.

Coalescing does not replace a busy person's captured scope or start another invocation.

Different eligible people may progress independently even when they share an AgentTeam or one member remains silent.

Personal ownership is the scheduling key because all of a person's memberships share its instructions and model window.

A new message contributes information for that person to consider alongside its existing activity.

It cannot independently select another current team or acquire a second mutable window for the same identity.

Registration creates the identity and its resources, while admission establishes an accepted reason to run model-driven activity.

Keeping these steps explicit permits the Host to finish binding clients, tools, and persistence before any model work starts.

It also permits active identities without memberships to maintain personal activity and receive addressed information.

### Admission Through a Personal Boundary

The ordinary admission and continuation path has the following ordering.

1. Accept an explicit Host activation, or commit an addressed source together with its notification references.
2. Validate the exact active owner, runtime generation, requested scope, and applicable wake and resource conditions.
3. Coalesce with an existing admission or register one new admission and enqueue that owner once.
4. Acquire the person's invocation guard and capture one scope for the bounded invocation.
5. Prepare a fresh frame before each provider request and complete each issued tool exchange.
6. Accept checkpoints of the personal window and its causal records throughout the invocation.
7. At the invocation boundary, apply any accepted scope or intent control and either requeue continuing activity or retain idle/sleep state.

The acceptance of an incoming source precedes its scheduling handoff.

An unavailable model or exhausted activity capacity can delay presentation while the source and delivery references remain recorded.

A `COALESCED` result identifies the existing personal admission rather than promising that the newly requested scope replaced the scope already in use.

## Admission and Fairness

The manager deduplicates ready work by owner and uses bounded activity/model capacity.

The personal invocation guard coordinates the same person's model requests and context mutation.

Per-invocation request and tool-batch budgets create accepted checkpoints and fair queue yields.

They preserve continuing intent and do not require another arrival to restart work or another member's answer to make progress.

Capacity, tool availability, model availability, and the person's explicit intent remain independently observable.

Accepted sources survive backpressure rather than depend on a successful callback or an unbounded Task per membership.

An admission can span several invocations as the Agent continues working.

The request and tool-batch budgets limit how much one invocation performs before returning to the scheduler.

For example, an Agent doing repeated file inspections can yield its slot after a bounded invocation, allowing another ready Agent to proceed, then resume from its own committed context without waiting for a new message.

Activity capacity, provider-request capacity, and executor capacity protect different resources.

A person waiting for a foreground tool still has continuing intent and a serial personal invocation, while other people can run when capacity permits.

A background handle lets that person finish the current tool exchange and choose its next action while the original execution continues separately.

The runtime does not synchronize all members of an AgentTeam at these boundaries.

Fairness applies to independently ready people, so a quiet or resource-blocked member supplies no barrier to another member's progress.

## Current Invocation Surface

The manager exposes separate admission, inspection, checkpoint, and answer-observation methods over this scheduler.

| Host operation | Returned fact |
| --- | --- |
| `await activate_agent(agent_id, scope=...)` | A new or coalesced `ActivityAdmission`, without waiting for an answer. |
| `inspect_agent_activity(agent_id)` | An `ActivityView` of current intent, availability, admission, and scope. |
| `await wait_for_activity_checkpoint(admission_id, intent=...)` | An accepted personal boundary, optionally filtered by intent. |
| `await execute_agent_interaction(agent, prompt, team=...)` | An `InteractionResult` reporting that person's answer, explicit stopping boundary, or deferred instruction. |

The [public API reference](../user/API_Reference.md#-attmanager) defines full signatures and observer-cancellation behavior.

Technical budgets bound one invocation and supply no whole-team completion or synchronization contract.

## Explicit Controls

Activity continues by default without a required `continuing` tool declaration.

`set_activity_intent` accepts deliberate idle or finite sleep, while `set_operation_scope` requests the next authorized scope.

An ordinary answer, silent reading, tool use, or artifact writing supplies no implicit stop, shared publication, or business-completion result.

A Native batch allows at most one intent control and one scope control, with duplicate or contradictory controls rejected before their effects.

Controls apply only after every issued call has a complete observation or valid background handle and the checkpoint transaction succeeds.

A rejected stop checkpoint withdraws staged control state without erasing factual observations.

An observer cancelled after a successful stop receipt cannot reopen the completed admission.

The pending control is deliberately distinct from the committed choice.

An idle tool can return `PENDING_BOUNDARY` while another call in the same Native batch is still producing its observation.

Once the stop checkpoint commits, the runner arms any sleep timer and settles eligible Host interactions before waiting to release incident claims.

A timed wake chooses its current authorized scope under the same activity lock that admits the next invocation.

If the checkpoint fails, the pending control is withdrawn and factual observations remain available for error handling.

Scope controls use the same boundary so that sibling calls cannot race to operate under different teams.

The requested team is validated when the control is submitted and again when the transition is accepted.

Losing membership while waiting therefore prevents that scope from becoming future authority.

## Addressed Interaction and Observation

`execute_agent_interaction()` submits a personal instruction and observes an actual answer or explicit stopping boundary through the same runtime.

A completed `InteractionResult` takes both `invocation_id` and `team_id` from the same committed invocation record and includes the instruction's `message_id`.

When do-not-disturb suppresses an accepted instruction and the runtime confirms it was withheld from the provider, the Host's observation ends with `DEFERRED` and the committed mail ID.

The runtime checks the recipient's preference when preparing an interaction, reserving its model budget, and handing its input to the provider.

An instruction-only wake preserves the Agent's previous idle or sleep choice during preparation, including any finite sleep deadline.

If suppression removes the only reason to wake before provider entry, preparation ends and the Agent keeps that choice.

An independent activation can take over the prepared activity and continue in its captured scope.

If the eligible instructions change before dispatch, an unused reservation settles as confirmed unsent and the runtime prepares a replacement within the same sequence budget.

A provider response confirms presentation even when its answer fails protocol validation, so the observer can still receive a valid subsequent answer.

If the provider may have received the instruction and suppression prevents another presentation, the Host receives `INCOMPLETE` with the mail ID and the unconfirmed presentation reason.

Deferred text remains available in the recipient's inbox.

When a preference ends during an in-flight attempt, its unread summary leaves the instruction with its existing observer so a confirmed-unsent attempt can still retry it.

When an Agent requests a scope change and chooses idle or sleep in one batch, the result shows the team of that invocation and `inspect_agent_activity()` shows the accepted scope for the person's next invocation.

Tool-only responses, fairness checkpoints, and scope changes alone do not satisfy an answer observer.

An eligible instruction waiting for presentation when the person chooses idle or sleep remains observable through a subsequent admission.

Cancellation before instruction acceptance leaves no partial source or admission, while cancellation after acceptance cannot discard the accepted source or its scheduling handoff.

Cancelling an observer does not cancel another person's already dispatched model request.

Genuine synchronous dependencies reserve identity edges and reject self-dependencies and cycles of any length.

A person waiting for another person's answer yields its activity-capacity slot and rejoins the same FIFO capacity gate, allowing acyclic dependencies to progress with one available slot.

Observer cancellation releases its dependency reservation without waiting for or cancelling the downstream personal activity.

Close and state replacement explicitly release observers whose response can no longer arrive from that runtime generation.

For a synchronous dependency, suppose Agent A awaits an answer from B while B awaits an answer from C.

The identity dependency graph records A-to-B and B-to-C before accepting those waits.

A C-to-A wait would complete a cycle and is rejected before another instruction is admitted, regardless of the length of the chain.

Capacity handoff solves a separate problem in an acyclic chain.

With only one activity slot, A must let B use that slot while A observes B's answer.

After the answer becomes available, A rejoins the ordinary FIFO capacity gate before continuing its own invocation.

The dependency reservation and capacity ownership are released through cancellation cleanup even when B's already accepted activity continues.

Ordinary delegation and formation avoid this dependency entirely by returning accepted references and delivering addressed initial work.

An organization can be created without its creator synchronously waiting for a shared member to re-enter model activity.

## Failure Boundaries

Malformed tool arguments, unknown tools, missing files, permissions, and business refusals are classified observations that leave personal activity available for correction or another choice.

Eligible execution faults may cool new calls to the same tool without ending the organization or unrelated people.

Unavailable providers retain a resource reason and recovery/remediation boundary rather than change the person's deliberate intent.

Cancellation, persistence failure, shutdown, and state-integrity faults retain their framework-level propagation rather than become synthetic personal answers.

See [Model and Tool Execution](Model_and_Tool_Execution.md) for the distinct retry and cooldown contracts.

The classified result lets the Agent decide whether to correct an argument, use another tool, ask for information, or choose idle.

A missing file or denied operation is useful factual feedback in that choice.

Framework cancellation and persistence or integrity failures instead retain their authoritative error path, because continuing with an invented successful observation would hide an unresolved state boundary.

## Implementation and Behavioral Evidence

The [activity service](../../src/ai_team_team/core/manager/activity/service.py), [runner](../../src/ai_team_team/core/manager/activity/runner.py), and [checkpoint service](../../src/ai_team_team/core/manager/activity/checkpoints.py) implement admission and bounded continuation.

The [admission/control tests](../../test/test_att/test_agent_activity/test_admission_and_controls.py), [answer-observation tests](../../test/test_att/test_agent_activity/test_interaction_answer_boundaries.py), and [dependency tests](../../test/test_att/test_agent_activity/test_interaction_dependencies.py) exercise coalescing, explicit stopping, answer provenance, cancellation, cycle detection, and capacity handoff.
