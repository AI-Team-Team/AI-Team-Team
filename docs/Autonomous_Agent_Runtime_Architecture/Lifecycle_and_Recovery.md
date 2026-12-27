# Personal Lifecycle and Runtime Handoffs

ATT distinguishes a person's deliberate activity intent, factual resource availability, and persistent lifecycle.

These dimensions can change independently.

An active Agent may choose sleep while an owned export runs, and a continuing Agent may be unable to call its provider until a retry boundary.

Leaving a team changes a relationship without choosing either of those states.

Explicit lifecycle operations determine whether the identity remains eligible for future activity.

| Dimension | Question answered | Example |
| --- | --- | --- |
| Intent | What personal activity has the Agent chosen? | Continue, become idle, or sleep with a finite safeguard. |
| Availability | What runtime resource currently permits or blocks progress? | Waiting for a provider or tool, or unavailable pending remediation. |
| Lifecycle | Is the persistent person eligible to act? | Active, retained, archived, or terminally dead. |

Recording these separately preserves the person's choice when a resource fails and preserves its identity when an organizational relationship ends.

## Intent and Sleep

Continuing, idle, and sleep describe personal model activity rather than membership, retirement, or business completion.

Sleep requires a finite latest-wake countdown and may add authorized source-message or owned-execution early conditions.

Any matching condition wakes the same person, without forcing a reply or a particular business action.

Durations accept positive integer days, hours, and minutes with omitted units, defaulting to a combined five-minute minimum and two-day maximum under strict Host bounds.

Seconds, explicit null units, booleans, fractions, and nonpositive components are invalid.

Permanent ordinary suppression has no expiration; timed suppression uses the same countdown bounds as sleep.

Neither form prevents otherwise authorized delivery, explicit inspection, protected notices, or sleep's finite safeguard.

Sleep and timed suppression use monotonic deadlines and sampled remaining durations, with the default thirty-second countdown checkpoint interval plus scheduling/commit error.

Provider unavailability can block a new request but cannot extend the person's saved sleep safeguard.

If the sleep expiry fails to commit, ATT retains the last accepted sleep and reports an `activity_timer_deferred` event.

The next eligible provider recovery or a successful Host model repair can settle the overdue expiry using the original deadline.

A background SQLite write failure remains visible to the Host through persistence operations and blocks model calls on that writer.

After a restart, ATT resumes sleep from its last committed remaining duration.

### Sleep, Suppression, and New Information

Sleep ends the current model-driven admission through a complete checkpoint and arms a finite timer.

Ordinary early conditions narrow which eligible arrivals can wake that sleeper before the safeguard expires.

Notification suppression separately controls whether ordinary arrivals prompt attention, including while the person is continuing other work.

Both operate over already authorized source delivery.

Suppose a person sleeps for two hours with an early condition for an owned execution.

Ordinary unrelated chat can remain recorded without ending that sleep, while the selected execution outcome can wake the person if its notice is eligible.

A wake-scheduled protected permission change can independently require attention, since acting later requires knowledge of the changed authority.

Queue-mode health delivery instead remains available to an active request without itself activating a sleeper.

Removing a suppression preference produces eligible source-and-count summaries.

Counts are recomputed under the remaining preferences and live or historical access rules, allowing one expired preference to summarize information without disclosing a still-suppressed source or replaying every old reminder.

### Remaining Duration Across an Outage

If a running sleep checkpoint records two hours remaining and ATT is offline for six hours, successful restoration makes the sleep immediately eligible for expiry.

Selecting `activity.sleep_downtime="exclude"` resumes the saved two-hour remainder from restoration start.

If staging then takes several minutes, those minutes count toward the resumed remainder even though no model activity is dispatched before publication.

An expiry during staging is handled after successful publication, while a failed restoration releases the original runtime's dormant timers with their existing elapsed deadlines.

The sampled remainder has the configured checkpoint interval and scheduling/commit delay as its precision boundary.

It represents the latest accepted timer fact rather than an invented exact reading at the instant of an unexpected crash.

Sleep, timed suppression, and tool cooldowns have separate settings for retirement and offline time.

## Clock Binding and Offline-Time Accounting

The Host may call `register_runtime_clock(clock)` before activity, timers, executions, or institutionally anchored records are admitted.

The binding implements synchronous `monotonic() -> float`, synchronous `wall_time() -> float`, and asynchronous `sleep(seconds: float) -> None`.

Monotonic readings order live deadlines; wall-time readings supply persisted timestamps and the configured downtime-inclusive cooldown accounting.

Monotonic readings govern running timers, and the elapsed wall time from the saved sample to restoration start supplies the default offline deduction.

An earlier restore wall reading contributes zero elapsed offline time.

Registration freezes after durable or pending institutional anchors exist, including audit deadlines, resource attempts, health observation windows, and position cooldowns.

Disposing temporary auditors does not unfreeze that lifetime binding, and restore must retain the protection of recovered anchors.

The clock's methods execute through their owning event-loop boundary where required; SQLite workers receive captured readings instead of inspecting mutable live Agents or clock-bound runtime state.

## Retained Lifecycle

Losing a membership, including the last membership, does not change Agent-owned state or automatically retire the person.

Retirement and reactivation preserve identity and private ownership under the selected retain/archive policy, with explicit stable binding required for reactivation.

Confirmed permanent deletion checks retained formation and migration references before staging the Agent's private files for removal.

Creator provenance alone does not require a person to remain active forever or a surviving team to dissolve.

Host-only retained death requires explicit confirmation, protects Root, and is terminal even for the Host.

It retains identity, personal history, instructions, saved alias, private artifacts, and historical creator/ballot references while ending active membership and authority.

The transition can handle members, creators, and active invocations without requiring an idle invocation lock.

Before authority closes, known returned outcomes for that owner settle locally with source revalidation; outstanding external waits do not delay death indefinitely.

Queued work is cancelled without dispatch, supported running suspension/termination is requested, and unacknowledged outcomes remain uncertain behind a resource fence.

Surviving teams and unrelated memberships remain intact, with only surviving direct children of a lost actual parent made independent.

The privileged retained-death transition may leave a surviving team below its ordinary creation minimum; normal membership-removal rules retain their separate validation.

Retained execution ownership is never assigned to another person.

### Retained Death as One Accepted Transition

The Host can inspect the death preview to identify affected memberships and unresolved executions before explicit confirmation.

Admission of death provisionally fences new work while the transition prepares its candidate state.

Readers continue to see the last published identity until the corresponding receipt succeeds.

Already returned outcomes for the dying owner finish local acceptance with current source validation before the death snapshot is captured.

Outstanding external calls instead receive the supported stop protocol and generation fencing, so permanent external waits cannot keep an ordinary identity active indefinitely.

The accepted transition closes memberships, archives private artifacts, ends sleep and suppression, and removes the person from live participation while retaining historical ownership.

If that person was an actual organizational parent, surviving direct child teams become independent.

Teams created by the person can also survive because creator provenance is a historical fact with its own retained identity reference.

The death of one member supplies no decision about other members' work or lifecycle.

Retain/archive retirement provides an explicit reversible lifecycle path with stable-alias reactivation.

The retirement receipt freezes eligible sleep, timed suppression, and tool cooldowns at acceptance in the same transaction as the lifecycle change.

Recovery preserves frozen durations for inactive owners, and reactivation establishes fresh monotonic deadlines from those durations.

If a timer is configured to continue during retirement, it accrues elapsed time and its due activity is considered after explicit reactivation.

The countdowns accrue elapsed time from accepted reactivation even when a pending death transition delays wake or suppression-expiry scheduling.

Terminal death preserves a different commitment, so the retained identity can support history and evidence while remaining permanently ineligible for activity.

## Shutdown

Close first stops new authoritative and personal admission and fences late managed mutation.

External model/executor waits and observational extensions cannot indefinitely delay shutdown.

Known returned outcomes, accepted authoritative writes, and required finalizers finish without an arbitrary persistence flush timeout.

Interrupted audit checkpoints and accepted findings are retained before the temporary auditors and their team are removed.

Queued migrations remain pending at shutdown and are checked against the restored topology and approvals when they resume.

Closing therefore separates external waiting from local authoritative settlement.

An already returned result may still need validation, serialization, and a writer receipt, and accepted changes need their durable flush.

Those local responsibilities finish before writer ownership is released.

An external provider that ignores cancellation instead loses managed mutation authority and leaves factual uncertainty for later inspection.

This ordering prevents an old worker from publishing through a closed manager while another manager owns the same database.

Trusted Host integrations remain responsible for raw external effects outside ATT's managed authority.

## State Replacement

Restore requires quiescent eligible local work and uses detached validation and recoverable file/registry publication.

Countdown handoffs, lifecycle admissions, unfinished body deliveries, and required cleanup retain their generation across lock waits and receipt settlement.

A rejected restoration releases dormant timers with their original elapsed deadlines rather than restarting them.

After successful publication, interrupted ordinary work receives stable protected evidence and the same eligible owner may be admitted once.

Unaffected sleep resumes from its saved remainder anchored at restoration start, while an affected owned task may independently require protected activation.

No old external execution is automatically replayed, polled, or reconnected, and historical temporary auditors are not recreated.

State replacement changes the current runtime generation as well as reconstructing Python objects.

An admitted timer expiry, lifecycle operation, read delivery, or authoritative finalizer keeps its generation ownership through lock waits and receipt settlement.

Restore rejects conflicting live handoffs before staging publication, rather than permitting their delayed cleanup to act on replacement objects.

After publication, recovery notices identify affected invocations and executions using retained references.

The eligible owner then uses its ordinary tools to decide whether to inspect a result, investigate an external job, or start a distinct new operation.

Rebinding runtime clients and executors supplies current capabilities without making historical handles executable instructions.

See [Recovery and Publication](../Database/Recovery_and_Publication.md) for the complete activation matrix and before/after-publication failure boundaries.

## Implementation and Behavioral Evidence

The [sleep service](../../src/ai_team_team/core/manager/activity/sleep.py), [suppression service](../../src/ai_team_team/core/manager/activity/suppression/), [activity recovery](../../src/ai_team_team/core/manager/activity/recovery.py), and [restore service](../../src/ai_team_team/core/manager/restore/) coordinate timer and generation handoffs.

The [timer-handoff tests](../../test/test_att/test_agent_activity/test_lifecycle_timer_handoffs.py), [suppression/privacy tests](../../test/test_att/test_agent_activity/test_notification_suppression_privacy.py), and [execution lifecycle-outcome tests](../../test/test_att/test_background_tasks/test_lifecycle_outcome_boundaries.py) exercise authority, retained outcomes, and interruption boundaries.
