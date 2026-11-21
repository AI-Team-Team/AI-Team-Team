# Invocation Context and Notification Boundaries

ATT presents information to one continuing person while keeping operation authority, source records, and personal observations distinct.

## Captured Scope

An invocation binds the actual registered Agent, invocation ID, positive runtime generation, and one personal or AgentTeam scope.

Selecting team scope requires active membership, and protected operations revalidate current membership and ACLs when accessing or publishing resources.

Every model request identifies its current scope without replacing personal instructions or memory.

A requested scope change applies after the complete batch and checkpoint boundary; every Native sibling keeps the original captured scope.

Already admitted executions retain their original owner and scope independently of a later personal scope change.

Several visible conversation summaries confer no combined team authority.

Former-member history inspection is a personal entitlement rather than renewed posting or file authority.

Model tools resolve the actor from invocation context and accept no sender, voter, owner, or policy override.

Scope identifies the authority under which a particular invocation acts, while the model window remains the person's own continuing context.

For example, remembering a document read while in team A does not authorize a later file operation in team B to use A's grants.

The operation names its actual resource, and the framework checks the currently captured scope and live ACLs before protected access.

Tool availability is recalculated for the next provider request from current configuration, team position, optional features, and the active Agent.

A tool visible in an earlier request is consequently subject to another authority check when it is actually used.

This accommodates membership loss and permission revocation without replacing the person's identity or erasing its history.

## Ending a Team Scope

Loss of the captured team authority preserves lawfully returned personal model output while denying issued team-sensitive calls before their side effects.

The next valid personal scope grants no posting, voting, or file authority from the ended membership.

The same person's context and Journal remain owned history, and a vanished team cannot remove a finite sleep safeguard.

If membership ends while a provider request is in flight, a lawfully returned answer can still become personal history.

Calls issued under the ended team scope receive explicit denied observations before executing their team effects.

The runner closes the invocation at a valid boundary and proceeds in personal scope, where the person can inspect eligible historical chat and choose a later authorized action.

An already admitted background execution also retains its original scope, with source and publication authority rechecked by the execution service.

## Sources and Presentation

Team chat, direct chat, personal mail, organizational peer delivery, execution outcomes, and system incidents remain separate domain sources.

Durable notification references identify the source, recipient, trusted classification, arrival generation, and deduplication identity without copying every source body into mail.

Source and notice acceptance precede scheduling or delivery acknowledgement.

Before each model request, including the one following a tool wait or retry, the runtime captures fresh eligible references and a provider-valid context frame.

Already submitted requests cannot be edited retroactively, and new arrivals wait for the next safe boundary without another copy of the person.

An unfinished Native exchange must close before ordinary notifications enter its following model request.

Claims separately record reserved, dispatched, presented, and uncertain information.

Presentation does not mark mail or chat read, submit a ballot, express an invitation attitude, accept friendship, or acknowledge task attention.

Already presented unanswered information does not repeatedly re-admit a deliberately idle person.

Marking a source unread does not fabricate another arrival generation.

The accepted idle checkpoint and arrival-generation comparison share admission protection, preventing a message arriving at the transition from being stranded.

### Source, Notification, Frame, and Read State

A source owns the domain fact being delivered, such as one shared chat message, an inbox mail item, or an execution outcome.

A notification owns an addressed reference to that source and the trusted rules for presenting it to one person.

A frame records the references prepared for a particular model input, while claims bind those references to the actual provider request and its outcome.

The source remains independently inspectable according to its domain authority.

| Observation | Established fact | Subsequent explicit operation |
| --- | --- | --- |
| Accepted source and notice | Information is recorded for the recipient with its required provenance. | Scheduling may admit or coalesce personal activity. |
| Reserved frame claim | A particular request selected the notice. | Dispatch and response evidence determine its presentation state. |
| Presented claim | A completed request supplies presentation evidence. | The person can decide whether to inspect or handle the source. |
| Personal read receipt | An accepted domain read or explicit mark-read operation changed that person's read state. | A ballot, invitation attitude, reply, or acknowledgement still requires its own operation. |

This separation supports uncertain transport outcomes.

A request lost after possible dispatch can leave presentation uncertain while the mail, chat message, and any previously accepted decisions remain intact.

The [request and claim matrices](../Database/Request_and_Token_States.md) define the permitted evidence combinations.

### Arrival During a Tool Batch

Suppose a Native response issues two tools and a new direct message arrives while one tool is waiting.

1. The direct message and recipient notice commit independently of the waiting tools.
2. The currently issued batch keeps its captured scope and original call identities.
3. Each call produces its matching observation, including a background handle when eligible execution detaches.
4. The complete exchange reaches a personal checkpoint.
5. Before the next provider request, frame preparation selects fresh eligible references and current bounded summaries.

This ordering preserves the provider's tool-call/result protocol and gives the next request information that arrived during the wait.

Notifications also refresh before a retry, so a transient provider failure does not indefinitely retain an obsolete invocation-start frame.

### Arrival at an Idle Boundary

The runtime increments an owner's arrival generation with accepted addressed information and retains presentation progress separately.

Idle completion and scheduling eligibility are serialized through the activity admission lock.

An arrival accepted during boundary settlement remains pending for the finishing runner or its subsequent admission handoff.

A delayed scheduling task rechecks presentation before admitting the person, because an existing invocation may already have shown the notice.

This prevents both a stranded new arrival and repeated activation from the same already presented information.

Unread summaries can still show the same authorized unread message during activity started for another reason.

Persistent unread status and a fresh reason to wake are independently tracked, allowing the person to read later or deliberately leave a matter unanswered.

## Protected Information and Personal Summaries

Only trusted membership/position, permission, health, and recovery mechanisms may issue protected notices that bypass ordinary sleep or suppression filters.

Queue-mode health notices are an explicit scheduling exception: they remain presentable to active owners but do not themselves schedule activation.

A wake-scheduled protected notice may end sleep without matching an ordinary early condition; the same person then decides how to act, with no implicit ballot or incident acknowledgement.

Generic Host mail, a chat title, urgency text, or friendship cannot select that classification.

Suppression defers ordinary presentation and activation without rejecting otherwise authorized source delivery.

Removing or expiring suppression produces authorized source-and-count summaries without titles, previews, or replaying every old reminder.

Remaining preferences, personal deletion, and frozen-history boundaries still filter those counts.

Message-detail preferences control bounded unread previews separately from counts, retention, read state, and suppression.

Conversation frames distinguish unread-message totals from displayed preview counts and disclose clipped eligible previews, as described in [Unread Counts and Bounded Previews](../Personal_Conversations.md#unread-counts-and-bounded-previews).

Every ordinary personal request includes the owner's [task summary](../Background_Tasks.md#model-visible-task-summary), even with zero counts and regardless of the current membership scope.

Execution, stalled health, attention, and uncertainty counters can overlap; protected task bodies remain deliberately retrieved through authorized tools.

### Suppression Summary Coverage

When a preference ends with eligible unpresented arrivals still outstanding, its accepted transition can create one ordinary owner-addressed summary.

`notification_summary_items` records which original notice identities that summary covers, with each original arrival covered at most once.

This allows the summary to replace individual reminder presentation without modifying the source's read state, invitation attitude, ballot, or execution attention.

The summary recomputes eligible source counts when presented instead of persisting old titles and bodies.

Its counts group covered eligible notices by source, while conversation unread-message counts and task-state counters retain their own aggregation rules.

If a covered message has since been read, personally hidden, frozen by departure, or suppressed by another active preference, the current eligibility rules still filter it.

An outstanding governance mail reference also remains subject to the exact case's current eligibility.

The original notices retain their provenance and coverage, so repeated removal, delayed scheduling, or restoration cannot turn one ended preference into a replay of every old arrival.

The [summary service](../../src/ai_team_team/core/manager/activity/suppression/summaries.py) implements coverage and current eligibility, with [suppression privacy tests](../../test/test_att/test_agent_activity/test_notification_suppression_privacy.py) checking late preference changes and authorized counts.

## Checkpointed Personal Memory

Working Context is bounded using complete exchanges and source references while the sanitized append-only Journal retains committed history.

Frame preparation and complete-batch checkpoints capture their causal source, invocation, execution, and ordinary-owner dependencies.

Incomplete Native exchanges remain issued evidence without becoming an invalid restored model window.

Private-read and episodic-recall bodies retain transient redaction and cleanup at invocation boundaries, including scope changes and cancellation.

The optional memory catalogue remains owner-scoped and disabled by default.

Background executors publish accepted results and owner notices instead of writing another mutable copy of the person's model window.

The Working Context and Journal serve different recovery needs.

The window must form a valid provider conversation, while the append-only Journal preserves committed observations and provenance even when a later window is compacted.

An open Native exchange can therefore have issued-call evidence in the Journal while its incomplete tail is excluded from the saved model window.

Once every observation is available, the complete batch and its dependencies can be checkpointed together.

Private file and episodic-recall content use transient observations with durable redaction.

Their temporary presence in a request does not authorize complete raw-prompt storage in frames, callbacks, or audit input.

Compaction operates on complete exchanges and retained references, allowing later deliberate retrieval through the person's permitted tools.

Neither notification frames nor generic callbacks store complete raw prompts or provider-hidden reasoning.

See [Personal Conversations](../Personal_Conversations.md) for source/view/read behavior and [Selective Episodic Memory](../Selective_Episodic_Memory.md) for optional indexing and recall.

The [authority and privacy reference](Authority_and_Privacy.md) follows permissions and retained information across scope changes, background execution, historical views, and restricted audit activity.

## Implementation and Behavioral Evidence

The [notification service](../../src/ai_team_team/core/manager/activity/notifications.py) selects pending references and schedules eligible arrivals, while [context preparation](../../src/ai_team_team/core/manager/activity/context.py) builds scoped instructions and provider-valid windows.

The [notification/tool tests](../../test/test_att/test_agent_activity/test_notifications_and_tools.py), [scope-boundary tests](../../test/test_att/test_agent_activity/test_scope_boundaries.py), and [mail-read transaction tests](../../test/test_att/test_agent_activity/test_mail_read_transactions.py) exercise safe presentation, ended authority, and read acceptance.

The [chat read-checkpoint tests](../../test/test_att/test_conversations/test_read_checkpoint_durability.py) cover observation-bound read acknowledgement.
