# Conversation Sources, Personal Views, and Receipts

ATT stores shared conversation facts separately from each person's authorized view and notification state.

This document explains how stream ordering, revisions, membership intervals, read watermarks, captured reminders, and command receipts form one validated conversation model.

The [conversation guide](../Personal_Conversations.md) describes the public behavior and tools, while the [schema reference](Schema.md#conversations-and-historical-relationships) lists physical records and constraints.

## Source Facts and Personal Projections

A shared message has one actual author and publication event, followed by an ordered sequence of immutable content revisions.

Its current projection identifies the latest revision and any accepted withdrawal.

Each eligible recipient, including the author, has a separate personal view referencing the revision and withdrawal facts that person is authorized to inspect.

Those references permit a shared source to change while a departed recipient's view stays frozen at its own relationship boundary.

| Record | Role |
| --- | --- |
| `chat_streams` | One organizational or direct conversation and its next event position |
| `chat_events` | Ordered send, edit, withdrawal, join, leave, and dissolution evidence |
| `chat_messages` | Stable publication identity, author, invocation or Host origin, and operation key |
| `chat_revisions` | Immutable numbered Markdown content and title with its source event |
| `chat_withdrawals` | Author-attributed withdrawal of the exact latest revision under the applied window |
| `chat_message_projections` | Current revision and withdrawal pointers for each shared source |
| `chat_personal_views` | One person's eligible live or departure-time information and personal controls |
| `chat_reminder_previews` | Bounded recipient-owned evidence captured for an addressed revision notice |
| `chat_operations` | Owner-scoped command identity, canonical input digest, and accepted metadata result |

Source and view records are validated together before acceptance.

A valid foreign key alone would still allow a view to point to another message's revision or an interval belonging to another person, so cross-row ownership and temporal checks are necessary.

## Stream Order and Membership Intervals

One team stream orders membership transitions and shared source changes through its event sequence.

Wall time remains useful provenance, but equal timestamps cannot determine whether a publication preceded a concurrent departure.

An interval records its exact join event and optional leave event, and a team publication is eligible only when its sequence lies strictly between those boundaries.

There is at most one open interval for a given team and Agent, and successive intervals cannot overlap.

Current `team_members` rows must match the accepted open intervals.

The writer derives that current projection from relationship facts, preventing a delayed metadata snapshot from restoring a membership that already ended.

### Ordered Example

Suppose a stream contains these accepted events.

| Position | Event |
| --- | --- |
| 10 | Mira joins |
| 11 | A message is published as revision 1 |
| 12 | The author appends revision 2 |
| 13 | Mira leaves |
| 14 | The author appends revision 3 |
| 15 | Another message is published |
| 16 | Mira rejoins |
| 17 | A new message is published |

Mira's first interval authorizes the message published at position 11, with its departure-time view pointing to revision 2.

The revision at 14 cannot replace that frozen pointer, and the message at 15 was published outside either membership interval.

The new message at 17 belongs to the later interval, while Mira retains her earlier eligible archive and the same Agent identity.

Counts, search, explicit revision reads, reminders, and reply references use the applicable personal projection before returning information.

Migration with unchanged membership contributes no synthetic leave-and-rejoin interval.

## Live and Frozen Projection Validation

A live team view must have an open exact membership interval and match the current shared revision and withdrawal pointers.

A frozen view must name its interval's closing sequence and the latest revision preceding that cutoff.

Its withdrawal pointer is present only when the accepted withdrawal also preceded departure.

For a direct stream, views belong to the two relationship endpoints and have no team-membership interval.

Changing friendship or block state leaves those previously authorized personal views intact while governing new delivery independently.

The graph validator also checks that every publication has its complete eligible view set.

An omitted recipient view is inconsistent accepted state even when every remaining row has valid references.

Personal hiding preserves the underlying eligible view record, so source updates cannot silently restore content that the person deleted from its own display.

Dissolution closes remaining intervals, freezes eligible views, and ends shared publication while retaining historical team identity.

## Revisions, Withdrawal, and Reminder Evidence

Revision numbers start at one, remain contiguous, and agree with their ordered send or edit events and actual author.

The current message projection must point to the latest accepted revision.

A withdrawal references that latest revision and stores the finite positive window actually applied.

Validation checks elapsed time against the referenced successful edit or original send, so a later Host configuration change cannot reinterpret the accepted historical deadline.

Once withdrawn, the live source exposes its author-attributed withdrawal marker through the corresponding personal view.

Earlier source bodies are unavailable through live revision selection, while a prior frozen departure view still follows its own authorized cutoff.

Captured reminders retain bounded evidence addressed to their individual recipient.

It can preserve the bounded preview delivered for an earlier unread revision even after the live source is withdrawn.

Consequently, one unread message can have several eligible captured revision previews, and preview counts can exceed unread-message counts.

Retained previews remain bounded and owner-authorized without reopening withdrawn source bodies through search or linked retrieval.

## Read Watermarks and Delivery Acceptance

Each personal view records a monotonic `read_revision_number` together with `read_at` and an explicit `unread_override`.

If revision 2 was read and revision 3 later arrives, the watermark identifies the newer unread version even when both events share the same wall-clock timestamp.

Explicitly marking the message unread changes the override without manufacturing another arrival generation.

Reading an older eligible revision can advance factual read evidence only for that returned version and cannot clear a newer unread revision or an intervening personal control.

### Personal Tool Observation

A personal runtime read first prepares an authorized, version-bound body slice through the content-token gate.

Its read acknowledgement is attached to the actual successful tool observation and joins the accepted Working Context checkpoint.

Read state remains unchanged while the batch has not accepted the observation, including when a cancelled sibling prevents the batch from publishing it.

The returned version, observed view version, and accepted current projection determine whether an unread override can be cleared.

### Host Delivery and Compensation

A Host read has no personal model checkpoint to own that delivery boundary.

If cancellation arrives after its read preparation committed but before the response is returned, receipt-bound compensation can restore its exact prior read fields where still applicable.

The proof names the accepted preparation and its unchanged projection, so compensation cannot retract another operation's read or modify revision, deletion, or source authority.

Restore excludes unfinished local body-delivery handoffs and their settlement to keep the owner and view generation coherent.

## Exact Command Receipts

`chat_operations` records the acting owner, command, operation key, canonical request digest, actual invocation where present, and metadata-only result.

The Host can deliberately reuse its stable key after a lost response, while model tools use the framework execution identity for their command key.

Reusing a provider call ID in another request supplies no idempotency identity for a new framework operation.

An identical accepted retry returns its prior command result, while a conflicting input under the same key fails.

Command validation checks the retained business evidence as well as the receipt's JSON shape.

| Command family | Required retained evidence |
| --- | --- |
| Publication | Actual author, stream, original revision, invocation or authenticated Host source, and matching notice references |
| Edit | The author's exact appended revision and canonical edit input |
| Withdrawal | The author's accepted withdrawal and its referenced latest revision |
| Personal control | The actor's authorized view and command-specific metadata |
| Friendship response | Actual sender or recipient authority, request identity, historical generation, and accepted response |

Historical receipt validation preserves the original accepted result even when today's relationship, read preference, or current message revision has changed.

For example, an accepted friendship response can remain valid evidence from an earlier relationship generation without reestablishing friendship now.

These domain receipts describe accepted chat commands, while the common transaction receipt additionally binds the authoritative record submission and its state dependencies.

## Recovery and Corruption Boundaries

Detached restoration validates stream ordering, interval ownership, complete eligible views, revision chronology, source projections, captured previews, read limits, and command-specific receipts together.

A missing view, mismatched author, post-departure revision pointer, or redirected receipt is corruption rather than an ordinary uncertain delivery.

Valid accepted sources and personal controls are reconstructed without replaying sends or changing another person's read state.

Notification presentation and recovery notices retain their separate roles, so rebuilding scheduling cannot cast a ballot, reset a friendship generation, or mark a message read.

## Implementation and Behavioral Evidence

The [view resolver](../../src/ai_team_team/core/manager/messaging/views.py), [membership transaction](../../src/ai_team_team/core/manager/messaging/membership.py), [read acknowledgement service](../../src/ai_team_team/core/manager/messaging/read_receipts.py), and [command validator](../../src/ai_team_team/database/persistence/store/validation/chat_operations.py) implement the projections and proofs.

The [history/read tests](../../test/test_att/test_conversations/test_history_and_reads.py), [read compensation tests](../../test/test_att/test_conversations/test_read_compensation.py), [operation-receipt tests](../../test/test_att/test_conversations/test_operation_receipts.py), and [withdrawal-projection tests](../../test/test_att/test_state_integrity/test_withdrawal_projection_boundaries.py) cover authorized views, cancelled delivery, retained history, and corrupt references.
