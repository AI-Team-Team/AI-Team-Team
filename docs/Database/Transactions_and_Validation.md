# Transactions, Receipts, and Validation

ATT accepts domain changes through immutable versioned records, strict validation, and exact commit receipts.

## What an Accepted Change Establishes

An Agent can issue an operation, lose its response, and later inspect or retry it.

The database boundary must therefore identify the accepted domain facts independently of the lifetime of the coroutine that waited for them.

An exact receipt binds that operation to the records it accepted, so a message, ballot, or execution outcome has a stable meaning after cancellation and restoration.

Several identifiers protect different boundaries.

| Value | Purpose |
| --- | --- |
| Entity or source ID | Names the identity, message, case, execution, or other domain fact. |
| Operation ID | Identifies one authoritative submission and its exact idempotent receipt. |
| State version | Orders captured state and mutable projections during incremental writing and coalescing. |
| Domain sequence | Orders related events such as membership and chat changes even when timestamps match. |
| Runtime generation | Fences process-local authority when a restored graph replaces the current runtime. |

Version order selects which captured projection is newer, while operation identity determines whether a repeated submission is the same accepted action.

Generation checks additionally govern whether a live worker may still touch the current runtime.

Using these independently prevents a new invocation or a changed queue order from reopening an already settled fact.

## Database Admission

Durable operation requires an explicit database path and acquires an immediate-failure cross-process writer lease before managed resources are registered.

A second active writer for the same database raises `DatabaseOwnershipError`.

Read-only schema preflight checks the supported version, physical columns, declared constraints, restrictive references, and required indexes before a writable connection or `create_all()`.

Preflight reuses ATT's compiled table and index definitions and reads the current SQLite catalog in one query within the same read transaction as the version and column checks.

An active writer checks the layout and ATT schema version on its own connection after `BEGIN IMMEDIATE` and before any change to the checkpoint.

Restore reads validate the layout within the transaction that reads the persisted records.

Unsupported, incomplete, or corrupt layouts are rejected rather than repaired in place.

A crash-left WAL requiring index reconstruction is inspected through detached files so unsupported state is not modified.

Loading an empty checkpoint does not initialize it or change its journal mode.

Supported writable connections enable foreign keys, WAL, and a five-second busy timeout.

## Immutable Capture and Dependency Closure

Domain producers capture immutable records and copy-on-write containers from one consistent state version.

Worker-side serialization, body hashing, detached validation, and SQL work consume captured values rather than changing live objects.

Insert-only prerequisites include the concrete owner, libraries, teams, source events, intervals, invocations, frames, and other references needed by a first partial checkpoint.

Inserting a missing prerequisite cannot rewrite another person's existing window, a library's contents, or unrelated topology.

Causal personal-mail prerequisites are insert-only, so a delayed dependency or coalesced delta cannot overwrite the recipient's independently accepted read receipt.

Append-only identities reject conflicting bodies, while mutable projections advance by authoritative version.

Equal-version conflicts, regressing ordering cursors, reversed terminal facts, reopened admissions, and stale resurrection fail closed.

Relationship transitions publish their intervals and current projection without changing existing Agent-owned records.

Provisional formation, lifecycle, permission, and summary state remains operation-local until its own authoritative acceptance, preventing unrelated full exports from retaining later rejected changes.

### Why a Delta Captures Its Prerequisites

A first partial checkpoint can refer to an Agent whose normal full snapshot has never been written.

Its new execution may also refer to an invocation, team scope, relationship interval, and private ownership records.

Dependency closure captures the concrete prerequisites required to validate that operation without assuming an earlier save happened to include them.

Those prerequisites are insert-only where they represent an existing identity or source.

For example, capturing an absent voter identity as a ballot dependency cannot replace that voter's newer personal window or independently accepted inbox read receipt.

The writer receives immutable values selected by the producer, so background serialization observes one captured version rather than traversing a changing live Agent graph.

Operation-local candidates solve a related isolation problem.

A pending membership change may stage new Agents and addressed mail while another activity saves its own state.

The unrelated save must contain the last accepted membership projection, while the candidate's receipt decides whether its staged objects and notifications become authoritative.

Rolling back the candidate then removes only its own unaccepted state.

This boundary also commits friendship requests with their invitation mail, and formation outcomes with their addressed mail for living recipients.

An independent export during these operations includes the previously accepted inbox, relationship, and formation state.

## Bounded Writer and Exact Acceptance

The coordinator retains one executing delta and one coalescible pending delta instead of an unbounded list of completion Futures.

Merging follows captured version order, so an older full snapshot cannot replace newer pending state.

Exact receipt dependencies remain available for every accepted authoritative operation even when deltas coalesce.

`CommitReceipt` associates an operation identity with its accepted version, dependencies, and canonical state digests.

Retrying an accepted operation returns its exact receipt rather than applying its side effects again.

Receipt identity is independent of record ordering, and an invalid operation ID is rejected rather than silently replaced.

Authoritative domain commits await their own receipt rather than flush all unrelated dirty state.

Team DocLib metadata commits verify the stored description and public visibility inside the same transaction before the receipt can authorize live publication.

Position transitions bind their accepted timestamp and cooldown inside the actual SQLite transaction after materialization and validation, using an event-loop clock handoff.

Pending-delta merging retains that binding, and the canonical receipt covers its final values.

Rejected clock reads roll back the transaction, while elapsed online time after commit remains counted even when the observer receives its receipt later.

Callbacks and model scheduling are published only after the corresponding required state succeeds.

### Coalescing Without Losing Operation Identity

Suppose write A is executing while deltas B and C arrive.

The coordinator combines B and C into its pending captured state, preserving append-only sources and the newest compatible entity projections.

Each authoritative operation still retains its own receipt dependencies and completion result.

A later full snapshot with an older captured version cannot replace C merely because it was submitted later.

This bounds the writer's pipeline and avoids a separate queued write for every mutation.

An explicit export to another database captures the accepted runtime projection and uses a separate write queue for that destination.

The export queue retains one active snapshot and one coalescible pending snapshot, then releases the destination's writer lease once both have settled.

SQLite operations already using a destination retain their lease until the worker finishes.

While an export releases its destination, new saves to that path wait asynchronously and recheck the runtime before capturing a snapshot.

The export worker closes its SQLite engine and lease outside the queue lock so ordinary writes and admissions can progress.

Countdown remainders for a copy are sampled in its snapshot from the original runtime deadlines.

An export error reaches the export call, and the primary writer reports its own errors through primary saves, flush, and shutdown.

The amount of retained domain data can still grow with distinct accepted messages or history, and the pending delta can contain several changed entities.

Coalescing is a persistence scheduling mechanism rather than a dropping policy or a constant-size guarantee for all application state.

## Cancellation Settlement

Cancelling an observer does not cancel a transaction already accepted for persistence.

The operation retains its mutation protection until commit or rollback is known, including repeated cancellation and reconciliation-worker waits.

A persistence failure propagates rather than being hidden by a cancelled observer's lost response.

Already accepted local writes and finalizers settle without an arbitrary flush timeout during shutdown.

External model/executor waits and observational callbacks have separate bounded or fenced lifetimes.

If a caller is cancelled while SQLite is committing, releasing mutation protection immediately would let a competing operation act without knowing whether the first one took effect.

Settlement retains the accepted submission until its receipt or rejection is known.

A successful transaction publishes its local authoritative state and required handoff even if the observer receives cancellation afterward.

Rejection withdraws the candidate, and a real writer failure remains observable instead of being hidden by the lost response.

Shutdown uses this same distinction.

An external request can be fenced after its bounded wait, while local accepted state must finish settlement before the writer and ownership lease close.

Shutdown settles accepted ordinary changes from open auto-save scopes, including nested scopes, before disposing of the writer.

It captures the latest values of buffered file paths and consumes those batches so their eventual context exits are idempotent.

Operation-local provisional changes require their own domain acceptance.

## Reference and Incremental Validation

Full SQL validation is the reference path for restore, untrusted checkpoints, and equivalence tests.

Routine commits may reuse accepted table projections and refresh physical validation from actual writer mutations.

Shared cross-row validators enforce ownership, reverse references, current intervals, source projections, request/claim combinations, and institutional authority in both paths.

The [relational constraints](Relational_Constraints.md) and [request/token matrices](Request_and_Token_States.md) state these rules independently of the validator's implementation.

Volatile mode uses the same authority rules and immutable accepted records without claiming SQLite durability.

A validation candidate becomes reusable only after the real transaction commits.

Preparation failure cannot publish its candidate, and failed writes invalidate reuse.

Database/connection changes, out-of-band writes, full snapshots, unknown effects, and unmodelled triggers cause conservative reference validation.

Derived FTS exemptions recognize complete known writer statements rather than table-name mentions in literals, comments, or CTEs.

Replacing an active writer's database file is rejected instead of reusing a stale connection and cache baseline.

Validation and exact-receipt verification finish before SQL commit; runtime publication, cache promotion, and dependent dispatch follow success.

Graph and retained-history checks may scale with related state, so cache reuse is not a universal constant-time guarantee.

See [Performance Measurement](../dev/Performance_Measurement.md) for controlled measurements and equivalence checks.
