# Recovery and Runtime Publication

ATT restores a validated checkpoint and separately settles evidence of interrupted personal activity and executions.

## Restoration and Interruption Recovery

Restoration reconstructs committed identities, owned state, relationships, files, and technical evidence.

Interruption recovery interprets which admitted activities or executions lack a confirmed ending and prepares the corresponding annotations and notifications.

The same persistent Agent remains the owner, while new Python objects and scheduling indexes implement its activity in the published runtime generation.

This distinction matters when an execution may have affected an external service before ATT stopped.

The checkpoint can establish its admission and last-confirmed dispatch without establishing the service's present outcome.

Recovery preserves that uncertainty for the owner's deliberate investigation and does not turn stored input or an external handle into another automatic execution.

## Preflight and Staging

Restoration acquires database ownership and the runtime admission boundary, settles accepted writes, and rejects live operations that could mutate the generation being replaced.

This includes admitted lifecycle, countdown, formation, governance, migration, resource, audit, and unfinished read-delivery handoffs even while they wait for their domain locks.

An open auto-save batch containing accepted but unsubmitted changes causes restore to fail immediately, leaving those changes in the original batch.

Manager APIs that register persistent model metadata or team presets reject mutations during restoration and shutdown.

A resource decision that is preparing or applying blocks restoration, while its dormant deadline can wait for the publication result.

The restoration start time anchors saved countdown remainders.

Read and validate all identities, lifecycle states, stable active-model bindings, ownership, source references, intervals, view projections, cases, ballots, cooldowns, quotas, and publication evidence before publication.

Missing private libraries, participants, or historical references are corruption rather than a reason to fabricate replacement identities.

Required interruption changes are derived in a detached manager without making external execution or status calls.

Stage restored DocLib contents on the managed filesystem without admitting model activity.

Validation establishes a complete candidate graph before it can replace current authority.

For example, an execution's owner, original scope, request provenance, protected payloads, and notification references must agree with the retained identities and domain records.

A missing owner is corruption, while a valid admitted execution with no confirmed terminal outcome is interruption evidence.

Treating those conditions separately prevents recovery from fabricating identities or silently repairing an invalid authorization graph.

Runtime bindings supply current clients, tools, executors, and callbacks.

Required active model aliases are checked before publication, while historical inactive identities and completed task evidence do not require their old execution connections to be recreated.

## Recoverable Publication

A fsynced namespace journal and durable publication manifest link the source checkpoint, previous/target generation, staged directories, and required recovery transaction.

Managed access is gated while file materialization is provisional, and directory readers continue to see the last complete registry snapshot.

Required interruption updates and recovery notices commit with the publication decision before the synchronous live-registry switch.

No await, observer dispatch, or new public registry exposure occurs between that accepted decision and the registry publication step.

SQLite and several filesystem renames are coordinated recoverable operations rather than one operating-system atomic instruction.

The namespace writer lease serializes publishers but is not a cross-process executor coordinator for arbitrary Host filesystem edits.

Rollback and cleanup require the namespace lease and the current operation's journal intent.

### Publication Across SQLite and DocLib Directories

Restored state includes both SQL records and managed filesystem materialization.

Several directory renames and a SQLite transaction can fail at different moments, so publication retains a recoverable decision linking their generations.

1. Validate and hydrate detached runtime state and stage its DocLib contents on the managed filesystem.
2. Retain a durable manifest and namespace journal identifying the source checkpoint, target generation, affected directories, and required recovery changes.
3. Gate managed access while materializing candidate directories, retaining the previous complete public registry projection.
4. Accept the recovery records and publication decision, including the before-images needed if live publication must roll back.
5. Switch the live registries, activity indexes, supervision results, and deadline indexes in one reversible synchronous installation.
6. Settle the previous generation's observers and timers, finalize cleanup, and admit eligible work against the accepted generation.

The journal and manifest let a later startup reconcile a process exit between these steps before granting managed mutation authority.

For a restore into a different workspace, SQLite records the destination and publication ID before staging begins.

A later start can find and settle that destination using only the checkpoint path, even if the saved workspace still points to the original location.

An accepted publication decision supplies evidence for choosing the complete generation instead of guessing from whichever directories happen to exist.

Permanent Agent deletion checks retained references and journals the intended private directory removal.

The retiring identity is reserved from the reference check through directory cleanup, covering new team references and registration of the same Agent ID.

Before the namespace journal is created, SQLite records the operation's identity and the managed root containing the private library.

Recovery can find the journal even if the database has no committed application configuration yet.

The identity and library deletions have their own SQLite receipt, including when the Host has an open auto-save batch.

If a process stops during deletion, reconciliation uses that receipt to finish removing the directory or settle the uncommitted intent.

## Failure Boundaries

Validation or staging failure preserves the original manager and files.

Cancellation keeps a checkpoint's SQLite lease while any accepted read, including preflight, is still using the database.

A rejected restore releases any lease and store acquired solely for its candidate after that work and any compensation settle.

The restore call reports its publication errors directly, while the existing primary writer retains its own error reporting.

A failure before publication completes restores the old registries, directories, timer admission, and provisional SQL changes, or retains a fail-closed resource fence if safe rollback cannot complete.

The previous runtime retains its observer futures, original deadlines, and Agent bindings until the live installation succeeds.

Work that was waiting before a replacement must check its captured runtime generation before submitting a save or applying an institutional change.

Manifest before-images restore prior versions of existing request, quota, and other whitelisted recovery rows as well as remove new provisional additions.

Crash reconciliation applies the complete inverse graph under deferred restrictive foreign-key checks.

A rollback timestamp is at least as late as preparation and any previous durable decision for that publication, including when the wall clock has moved backward.

A later startup reconciles prepared, published, and rollback decisions before allowing new managed mutation.

Cleanup or callback failure after committed publication is observational and does not undo the accepted generation.

The manager reports a former checkpoint's release failure through a system event and the log, and continues the accepted generation's recovery handoffs.

A post-publication scheduling failure leaves pending notices against the new generation instead of claiming rollback or falsely recording activation.

Old DocLib references and late provider or executor results cannot access a newly published runtime generation.

The failure phase determines the applicable guarantee.

Before publication, the candidate can be rejected while the old manager remains authoritative, with rollback or fencing if filesystem reconciliation itself fails.

After publication has committed, a scheduling or observer error belongs to the new runtime and must be reported there.

Claiming that such a later failure restored the old runtime would contradict the accepted database and directory decision.

Before-images cover updates to existing recovery rows as well as newly inserted notices.

Removing only new additions would leave old quota, request, or other retained state partially changed after a failed publication.

Reconciliation restores the complete referenced graph before restrictive foreign keys are checked at the end of that inverse transaction.

## Domain Recovery

Ordinary, audit, and optional-index requests retain factual dispatch and outcome independently from token settlement.

Confirmed-unsent claims refund, factual usage settles once, and uncertain potentially spent reservations remain charged.

Communication processing returns to pending after validation, and institutional bookkeeping never supplies missing ballots, invitation attitudes, or consent.

Queue coalescing and incremental inbox writes merge immutable mail identities and first-read receipts so overlapping snapshots preserve every accepted arrival and read receipt.

Pending first-read times are visible only to their own commit snapshot and enter the live inbox after acceptance.

Restoration checks that an approved membership proposal's recorded final tally has a nonempty electorate and meets the approval threshold.

Interrupted parent-resource attempts expire without replaying their original invocation or applying late choices.

Unfinished audits become retained UNKNOWN evidence, audit participants are not recreated, and claimed incidents return to pending with release evidence.

Receipt-owned incident-delivery outboxes resume eligible notification dispatch after publication without rerunning the assessment that produced them.

Optional candidates remain retained artifacts without a detached job to resume.

An already recorded uncertain execution does not repeatedly wake its owner merely because the checkpoint is loaded again.

## Activation and Execution Facts

| Latest committed evidence | Behavior after successful publication |
| --- | --- |
| Continuing or active personal activity | Admit the same eligible person with a protected interruption summary. |
| An owned execution was affected, including while its owner was idle or asleep | Admit the same owner with affected IDs and last-confirmed facts. |
| Unaffected sleep with no other protected arrival | Preserve the saved sleep plan and countdown remainder. |
| Confirmed terminal execution history only | Retain history without a restart-only activation. |
| Retained, archived, dead, or physically absent person | Preserve valid historical evidence without automatic reactivation or reconstruction. |

Recovery activates the person rather than the previous external execution.

Queued and running evidence retains its last-confirmed state and an unconfirmed-current-outcome annotation where applicable.

Cancellation requests do not become acknowledgements, and confirmed terminal outcomes remain terminal.

Historical handles are not automatically replayed, reconnected, polled, or refreshed.

A deliberate later operation receives a distinct identity while the earlier uncertain evidence remains retained.

### An Unconfirmed External Execution

Suppose an export was admitted and recorded as running, but ATT stopped before accepting its result.

After restoration, inspection retains the recorded running fact with an explicit unconfirmed-current-outcome annotation.

That qualification keeps it out of freshly verified live counts and identifies it in the uncertainty summary.

The owner receives an interruption notice through its own eligible personal activity, even if it had been asleep when the export was affected.

The owner can deliberately investigate the external identifier or start another operation using current bindings and live authority.

The old record remains available to explain the possible earlier side effect.

Stable interruption identities prevent another load of the same uncertain record from repeatedly waking a person that already received that evidence.

Conversely, a confirmed completed execution retains its result and terminal history without receiving a false running-interruption label.

A cancellation request with no stop acknowledgement cannot be promoted into confirmed cancellation during this reconstruction.

## Timers, Context, and History

Running sleep and timed suppression resume at restoration start after deducting elapsed offline time by default.

If staging consumes that remainder, wake dispatch waits until publication succeeds.

Protected interruption findings may independently require earlier owner activation.

Tool and migration cooldowns use their captured offline-time accounting policy, which counts downtime by default.

An Agent's accepted retirement normally persists a frozen remaining duration for each personal countdown.

Those durations survive offline time, and the corresponding clocks restart at the accepted reactivation.

Persisted countdown precision includes checkpoint interval, event-loop scheduling, and commit delay rather than an exact final instant before a crash.

Restored personal context must be provider-valid; incomplete Native exchanges remain factual evidence without fabricated successful tool output.

Before publication, the candidate Journal must contain every already committed destination event with the same sequence and JSON contents.

JSON comparison distinguishes booleans from numbers while ignoring object key order.

A stale or divergent checkpoint is rejected rather than written over newer immutable history.

The Host reacquires restored objects from the published manager rather than retaining old object references as current authority.
