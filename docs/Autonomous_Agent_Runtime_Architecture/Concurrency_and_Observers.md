# Concurrency, Acceptance, and Observers

ATT protects each state domain at its authority boundary without introducing an all-member activity barrier.

A person's serial model invocation, an institution's ballot acceptance, and a library's conflicting writes need different protection.

The invocation guard orders interpretation and memory updates for that identity.

Domain locks order authoritative changes to relationships and decisions, while resource reservations order protected operations that may belong to several different people.

These protections let unrelated participants progress without weakening a shared boundary.

## Protection Responsibilities

| Protection | Responsibility |
| --- | --- |
| Personal invocation guard | One person's model-driven activity and Working Context mutation. |
| Short activity-state protection | Owner admission, arrivals, presentation generation, controls, and idle handoff. |
| Runtime/publication gate | Restore eligibility, generation lifetime, accepted local operations, and registry publication. |
| Team relationship/state lock | Ordered membership, shared publication, revisions, withdrawal, and departure-view capture. |
| Pair/lifecycle protection | Direct-contact endpoints, friendship, blocks/refusal, and shared send/edit allowance. |
| Institutional locks | Exact case, electorate, ballot, request, and outcome transitions. |
| Resource reservations and managed leases | Cross-owner conflicts, binding identity, live ACLs, and final physical publication. |
| Short synchronous registry protection | Internally consistent discovery and thread-visible publication. |

Personal checkpoint transactions order activity state before runtime admission and domain-record acceptance.

The following orders describe specific workflows, not a universal total order for every lock in ATT.

Each workflow revalidates captured identities, lifecycle, membership, and source authority after its admission waits.

### Service-Specific Lock Ordering

| Workflow | Acquisition order | Release and revalidation boundary |
| --- | --- | --- |
| Personal checkpoint | `PersonalActivityService.lock` → `manager._runtime_gate` → `DurableRecordService.lock`. | The runner owns the activity lock while accepting its checkpoint; the domain transaction publishes the exact receipt before releasing acceptance protection. |
| Host team dissolution | `team.state_lock` → `manager._topology.transition_lock` → `manager._activity.lock` → domain acceptance. | Recheck the registered team and lifecycle after admission, then commit departure views, membership closure, and parent-loss changes together. |
| Execution admission | `owner.lifecycle_lock` → `manager._activity.lock` → domain acceptance. | Recheck owner lifecycle, captured scope, binding, and cooldown before registration; resource waiting and executor dispatch occur after admission releases these locks. |
| Chat edit or withdrawal | Message-domain lock → `manager._activity.lock` → domain acceptance. | The message lock resolves to `team.state_lock` for team chat or the canonical contact-pair lock for direct chat; recheck author, membership or contact controls, and current revision before acceptance. |
| Governance ballot submission | `manager._governance.lock` → domain acceptance. | Validate the actual actor, strict choice, exact case, and electorate before accepting an immutable ballot; no other voter's model work is awaited. |
| Governance case creation and renewal | `manager._governance.lock` → `manager._activity.lock` → domain acceptance. | Capture the latest eligible electorate and its intervals before committing the case and addressed mail. |
| Retained Agent death | Affected team state locks → owner lifecycle lock → failover lock → governance lock → topology transition lock → activity lock → domain acceptance. | Commit the lifecycle transition, relationship changes, and affected resource attempt and case closures before stopping local workers and timers. |
| Communication approval outcome | Broker `_transaction_lock` → `manager._governance.lock` → `manager._topology.transition_lock` → `manager._activity.lock` → domain acceptance. | Revalidate the case and actual route, then commit a pending/denied outcome, stale successor, or final Request/Agreement transition without waiting for model work. |
| Migration outcome | `manager._migration.lock` → `manager._governance.lock` → `manager._topology.transition_lock` → `manager._activity.lock` → domain acceptance. | Revalidate exact authority, original/target positions, parent acceptance, Host policy, and cooldown before the position transition. |
| Domain capture | `manager._runtime_gate` → `manager._records.lock` → short synchronous resource/snapshot protection. | Capture the immutable candidate and submit its writer operation without holding synchronous locks over the receipt wait. |
| Accepted domain publication | Resource protection → nonblocking topology acquisition → snapshot protection. | If topology is contended, release resource protection before waiting and retry; publish only the acknowledged operation's records and runtime projections. |

The checkpoint path is implemented in [the personal runner](../../src/ai_team_team/core/manager/activity/runner.py) and [checkpoint service](../../src/ai_team_team/core/manager/activity/checkpoints.py).

[Archive finalization](../../src/ai_team_team/core/manager/messaging/archive.py), [execution admission](../../src/ai_team_team/core/manager/executions/dispatch.py), [message mutation](../../src/ai_team_team/core/manager/messaging/writes.py), and [domain acceptance/publication](../../src/ai_team_team/core/manager/durable_records.py) define the remaining workflows in the table.

[Ballot submission](../../src/ai_team_team/core/manager/governance/submissions.py), [communication outcomes](../../src/ai_team_team/core/broker/approvals.py), and [migration outcomes](../../src/ai_team_team/core/manager/migration.py) define the institutional lock paths.

No short state, domain-record, or synchronous registry lock is held while waiting for model generation, an external executor, retry backoff, or another person's ballot.

Resource authority is released while waiting for contended topology admission and revalidated before registration/publication, avoiding a revocation deadlock.

Remaining genuine synchronous identity dependencies use cycle detection and fair activity-slot handoff.

### Avoiding a Lock Around Another Person's Decision

A communication request can wait for several people to submit choices over a long period.

The broker records the request and cases under its short transaction protections, then releases them before personal activity considers the addressed mail.

Each ballot later acquires only the acceptance protections required for its own transition.

The final outcome reacquires the relevant locks and revalidates the route and electorate.

Holding a domain or topology lock while waiting for a voter would prevent that voter's tools from safely inspecting or changing the same domain.

Returning pending references makes the wait an explicit institutional state, allowing the required people and unrelated work to proceed.

Captured versions and final validation connect the separated preparation and application steps.

## Acceptance Before Observation

Domain producers capture operation-local candidate state, validate exact authority, and await the matching accepted receipt before publishing registries or scheduling dependent activity.

Cancelling an observer after acceptance cannot undo the operation or release its mutation protection before settlement.

For example, execution admission first validates a candidate, then acquires owner-lifecycle and activity protection and rechecks authority before submitting its domain delta.

If the observer is cancelled during the writer wait, receipt settlement still determines whether that exact operation was accepted.

An accepted admission publishes its execution registration before protected cleanup completes; rejection leaves no runnable registration, and a returned foreground admission whose observer was cancelled receives the explicit cancellation handling defined by the execution service.

Admission releases its lifecycle/activity locks only after receipt-bound registration and local bookkeeping settle, preserving the boundary for competing coordinated lifecycle operations.

Provisional entities and mail do not become visible through unrelated snapshots or ordinary discovery.

Long operations use task-local nested save suppression only for their own batching; continuing activity uses bounded authoritative checkpoints.

### Cancellation Around a Commit

Consider a message send whose caller is cancelled while the writer is processing its domain delta.

The service retains operation ownership until the exact receipt or rejection is known.

If the write succeeds, the source, recipient projection, and notification handoff are published as accepted facts even though the original caller lost its response.

An identical retry uses the operation identity to obtain that receipt without delivering another message.

If validation or the writer fails, the unaccepted candidate is withdrawn and the persistence error remains observable.

Releasing the domain lock merely because the caller was cancelled would allow another transaction to proceed without knowing whether the earlier source exists.

Receipt-bound settlement therefore protects competing operations as well as the cancelled caller's own state.

Candidates stay operation-local during that wait.

An unrelated full save can capture accepted state while a formation or read update is pending without accidentally making the provisional candidate durable.

Rollback patches only the state owned by the rejected operation, preserving independently accepted mail, read receipts, and other transactions.

## Isolated Execution Context

Activity, executor, indexing, and callback tasks receive deliberate context rather than inheriting caller authority accidentally.

Activity and execution services retain workers in explicit task registries through completion and owned cleanup rather than relying on garbage collection to preserve pending work.

A detached execution carries its captured identity and revocable authority without retaining an unfinished Native batch, mutable personal Session, or stale dependency chain.

Returning from a tool does not authorize arbitrary child tasks to mutate managed state later.

Already entered atomic local operations may settle, while newly started late accesses must pass generation and live-authority checks.

Execution authority records both the runtime generation and the admitted operation's revocable lifetime.

Generation prevents an old worker from targeting replacement registries after restore.

Revocation also prevents a completed or cancelled tool's child task from initiating new managed effects in the same generation, even when its Agent has begun a later invocation.

Synchronous callables and callbacks may outlive their asyncio wait because cancellation cannot forcibly stop a worker thread.

Strong worker ownership, resource reservations through actual return, and managed-access checks account for that lifetime.

Fresh task context prevents an accidental copied ContextVar from supplying authority, but the operation must still validate its actual lease and protected resource at access.

## Ordered Observational Callbacks

Synchronous and asynchronous callbacks share one ordered event-loop/worker-thread ingress.

`flush_callbacks()` observes events accepted into that ingress before the flush.

Callbacks run in fresh contexts with no inherited Agent or AgentTeam authority.

Each callback has an isolated observation task so its cancellation or exception does not cancel the dispatcher or discard subsequent accepted events.

Synchronous functions run on worker threads and need a thread-safe handoff when notifying an asyncio Event.

Observer failures remain recorded observational failures and cannot invalidate committed state.

Shutdown cancels or detaches uncooperative observers without indefinitely delaying core close, while already accepted persistence settles independently.

Callback fields contain permitted IDs, scopes, transitions, and results rather than private bodies or sensitive arguments.

For example, an accepted execution outcome can enqueue an observation while its owner's next activity is being scheduled.

A slow synchronous callback runs on a worker thread, so it does not hold the personal event loop or become a prerequisite for accepting another domain fact.

The ordered ingress preserves callback order for accepted events, and `flush_callbacks()` waits for the accepted prefix visible when it is called.

An observer has no inherited right to invoke a team-sensitive model tool.

Any administrative operation deliberately performed by trusted Host callback code uses the corresponding explicit Host API and its own authority checks.

This keeps observational delivery failures separate from the accepted operation that caused the event.

See [Transactions and Validation](../Database/Transactions_and_Validation.md) and [Performance Measurement](../dev/Performance_Measurement.md) for correctness and measurement boundaries.
