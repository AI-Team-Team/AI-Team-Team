# Continuing Personal Activity

ATT allows each Agent to act independently and continue its work across team memberships while preserving its identity and personal state.

This document explains how ATT schedules personal activity and manages invocation scope, checkpoints, sleep, notifications, resource availability, and recovery.

Joining or leaving an AT changes membership relationships while the Agent retains its Working Context, personal inbox, Private DocLib, and serial model invocation mechanism.

The Autonomous Agent Runtime schedules that person's work; Governance, Team Formation, communication, migration, resource decisions, and supervision retain their own authority and durable protocols.

## Admission, Answers, and Checkpoints

| Observation | What it establishes |
| --- | --- |
| `ActivityAdmission(status="QUEUED")` | Personal activity was accepted for scheduling, with an admission ID and explicit durability mode. |
| `ActivityAdmission(status="COALESCED")` | The same person's existing activity receives the input without a concurrent model-driven copy or scope replacement. |
| `InteractionResult` | An observed personal answer with actual invocation provenance or a deferred instruction with its committed mail ID. |
| `ActivityCheckpoint` | The admitted activity committed a personal context boundary with an intent of `continuing`, `idle`, or `sleep`. |
| `SourceDeliveryReceipt` | A deliberately published source and its delivery references were committed. |
| `BackgroundTaskHandle` | An owned execution was admitted; it does not establish execution completion. |

An ordinary answer does not publish a message, cast a ballot, certify business completion, or choose idle.

Technical model-request and tool-batch budgets provide fair scheduling boundaries rather than discussion rounds or whole-team completion barriers.

The Agent continues until it explicitly chooses idle or finite sleep, or a distinct resource, lifecycle, shutdown, or integrity boundary intervenes.

See the [complete offline Quickstart](user/Quickstart.md#a-complete-offline-example) for a runnable admission, explicit idle, persistence, and restoration sequence.

For an already configured manager, the Host can admit a person without waiting for an answer:

```python
from ai_team_team.core.activity.contracts import PersonalScope

admission = await manager.activate_agent(person.agent_id, scope=PersonalScope())
checkpoint = await manager.wait_for_activity_checkpoint(admission.admission_id, intent="idle")
```

This waits for the Agent's actual idle choice; it is not a Host command to force that choice.

`execute_agent_interaction(person, prompt, team=None)` instead delivers a personal instruction and observes an answer from the same activity.

The answer observer is registered when the addressed instruction commits, before a continuing Agent can answer it.

When the runtime confirms that the Agent's do-not-disturb preference kept the instruction from the provider, the Host receives `InteractionStatus.DEFERRED` and the committed `message_id`.

The instruction remains available in the personal inbox for deliberate reading, and its mail arrival does not wake an idle or sleeping Agent while the preference applies.

When the instruction is the only reason for a wake that is still being prepared, a preference set before provider entry can defer the instruction and preserve the Agent's original idle or sleep choice.

A provider response confirms presentation even if the response needs protocol correction.

When the provider may have received the instruction and suppression prevents another presentation, the Host receives `InteractionStatus.INCOMPLETE` with the same `message_id`.

Cancelling an answer or checkpoint observer does not cancel the person, undo an accepted operation, or acknowledge an unread source.

### Continuing Across Several Matters

Consider an Agent working in a research AT while also belonging to a writing AT.

A writing-team message and a personal invitation can arrive during its research activity without starting another model-driven copy.

The next eligible frame presents their references, and the Agent chooses whether to inspect them, continue its current work, or request another scope.

The admission remains personal even when the information concerns several organizations.

One admission may span several bounded invocations.

At a technical budget boundary the runner saves a valid context and yields fairly to other ready people, then requeues continuing activity.

The Agent can therefore pursue a long investigation without another arrival or a mandatory answer from its teammates.

A returned answer is one observation of that activity.

Deliberate publication, such as `send_team_message`, determines what becomes shared conversation, and explicit idle or sleep determines when the person stops model-driven continuation.

This leaves silent reading, artifact writing, and personal observations available without interpreting silence as failure.

## Work, Conversation, and Completion

An Agent is the continuing owner of personal state, while an AgentTeam supplies organizational relationships and authority.

A conversation identifies an exchange or subject, and a background task identifies one registered execution; neither defines the complete business objective.

`WorkItem` is a conceptual distinction for the outcome or activity the Agents describe, not a required runtime object, database table, or measurable-result contract.

Agents may maintain their own plans, criteria, reviews, and completion judgments in personal or team DocLibs.

ATT does not require business work to have a requester, external verifier, mandatory progress field, or deadline; participants choose those arrangements when useful.

One piece of work may involve several conversations and executions, and one team may pursue several pieces of work.

Personal work remains personally owned, and a message or conversation does not need a WorkItem association.

Agents may exchange or record votes about whether they consider work complete, but ATT supplies no general completion-vote API, fixed electorate, threshold, requester-acceptance gate, or automatic binding effect for those judgments.

Any work-specific procedure is chosen by the participants and does not replace membership consent, institutional ballots, live permissions, or other framework authority.

Choosing not to speak can coexist with reading, tools, writing artifacts, or other activity; it does not choose idle, leave the team, retire the Agent, cancel owned tasks, or close the conversation for other members.

An ended invocation, empty queue, read receipt, acknowledged notification, or stopped utterance does not certify a business outcome.

Migration and conversation interruption do not themselves complete, delete, or replace work artifacts; ordinary file authority and explicit lifecycle policies still apply.

A novel, an exploratory investigation, and a software repair can use different criteria for worthwhile progress and completion.

Their participants may revise those criteria as they learn, record a review process, or invite somebody to evaluate a result.

ATT preserves their plans and evidence through ordinary artifacts and authorized communication without appointing a universal business evaluator.

For example, a successful export tool establishes that its registered operation returned a result.

The owner can then inspect the result, discover that the underlying question needs more research, and continue.

Conversely, the participants can deliberately record a satisfactory conclusion while a separate optional execution still runs.

Execution outcomes, personal intent, organizational membership, and the participants' work judgments each retain their own meaning.

## Scope and Tool Availability

Every invocation captures personal scope or one authorized AgentTeam scope.

An unfinished Native batch retains that scope for all required calls and observations.

| Scope | Available authority |
| --- | --- |
| Personal | Own private artifacts, personal mail and direct chat, authorized historical conversation reads, discovery, permitted formation operations, and registered tools whose scope permits them. |
| AgentTeam | The same person plus the current team's live membership authority for deliberate team publication, peer communication, governance, and team DocLib operations. |
| Restricted audit | Only the exact admitted evidence, scoped audit conversation, structured findings, and explicit idle controls supplied by the temporary assessment profile. |

Configuration, current depth, live membership, and optional features further filter the tool view on each request.

Membership voting and episodic-memory tools appear only when their corresponding features are enabled.

An Agent requests a subsequent scope explicitly:

```json
{
  "type": "tool_call",
  "name": "set_operation_scope",
  "arguments": {
    "scope": {
      "kind": "agent_team",
      "team_id": "AT-example"
    }
  }
}
```

The result is `PENDING_BOUNDARY`, and the requested scope takes effect after the complete batch's checkpoint commits with current authority.

If the requested team dissolves or the Agent loses its membership before that checkpoint, the Agent keeps its current authorized scope or falls back to personal scope when that authority has also ended.

An accepted idle or sleep choice can still end the invocation at this boundary.

The Host cannot replace an already active person's scope by submitting another admission or interaction with a different requested scope.

If a former team scope ends, the next valid personal invocation grants no posting, voting, or file authority from that membership.

An Agent can remember legitimately acquired information from another team while acting in its current scope.

That memory remains personal, while a fresh file read, team publication, or organizational decision must satisfy its own current authority checks.

Showing summaries from several teams helps the person decide where to direct attention and does not combine those teams' privileges.

The boundary also protects parallel Native tools.

If a batch requests both a scope change and a team file operation, the file operation keeps the batch's original team scope.

Only after the complete exchange and accepted checkpoint can the requested next scope govern a subsequent invocation.

## Explicit Idle, Sleep, and Reminders

Idle is an explicit personal choice:

```json
{
  "type": "tool_call",
  "name": "set_activity_intent",
  "arguments": {
    "intent": {
      "kind": "idle"
    }
  }
}
```

Sleep always has a finite safeguard, even when early wake conditions are supplied:

```json
{
  "type": "tool_call",
  "name": "set_activity_intent",
  "arguments": {
    "intent": {
      "kind": "sleep",
      "countdown": {
        "hours": 1
      },
      "early_conditions": [
        {
          "kind": "message",
          "source_kind": "agent",
          "source_id": "person-id"
        }
      ]
    }
  }
}
```

Supplied day, hour, and minute components must be positive integers; omit unused units rather than supplying zero or null.

The Host's default total bounds are five minutes through two days.

Early conditions may refer to a current AgentTeam membership, an active ordinary Agent, or an execution owned by the sleeping person.

An ordinary reminder wakes sleep early only when its trusted source type and ID match an admitted condition and the reminder is eligible for presentation.

Initial team instructions follow the same rule as ordinary mail from the new AgentTeam, and each recipient's admission is independent.

Unattributed mail remains available in the personal inbox, and the finite countdown still applies when an early-wake source becomes unavailable.

Protected membership, position, permission, health, and interruption notices bypass personal suppression.

Scheduling policy still applies: a queue-mode health notice does not itself activate an idle or sleeping person, while a wake-mode protected notice may end sleep without an ordinary early condition.

Permanent or timed do-not-disturb preferences suppress ordinary reminders rather than source delivery or deliberate inspection:

```json
{
  "type": "tool_call",
  "name": "set_notification_suppression",
  "arguments": {
    "preference": {
      "scope": "all",
      "countdown": {
        "minutes": 30
      }
    }
  }
}
```

Omit `countdown` for a permanent preference, or select `scope="agent"` or `scope="agent_team"` with its `source_id`.

These preferences belong to the Agent across memberships and grant no access to the selected source.

Removing or expiring a preference summarizes eligible unread sources and counts without titles, previews, bodies, read changes, or replaying every individual reminder.

Another active preference still filters those summaries.

The Host equivalents accept an explicit `actor`; model tools never accept another Agent's identity.

Sleep is useful when the person chooses to wait for information, while suppression is useful for deferring ordinary reminders during sleep or continued work.

Both preserve otherwise authorized delivery, so the person can deliberately inspect sources even while ordinary activation is suppressed.

The finite sleep safeguard remains usable if a selected sender never writes or an execution never returns.

A notice about a governance choice uses ordinary personal mail and its explicit decision tools.

Merely labelling an email as system mail does not make it a protected permission, membership, health, or interruption notice.

These distinctions let a person defer voluntary social and institutional requests while retaining trusted operational safeguards.

## Resource Availability Is Separate from Intent

`ActivityView.intent` describes personal continuation, idle, or sleep, while `availability` describes such runtime facts as `waiting_model`, `waiting_tool`, or `unavailable`.

A provider failure does not mean the Agent chose idle or became unhealthy.

Per-request timeouts, the whole retry-sequence budget, provider earliest-retry instructions, and atomic model quotas constrain model admission independently.

Hard quotas reserve estimated input, system instructions, full tool definitions, and maximum output before dispatch, then settle reported or estimated usage.

Accounting estimates can differ from a provider's tokenizer; concurrent requests still share one atomic ledger and cannot reserve the same remaining capacity twice.

The finite sleep deadline remains effective while a provider is unavailable, but ending sleep does not bypass its retry boundary or Host-remediation requirement.

Parent-governed model selection remains a separate bounded resource decision under the actual designated Agent or AgentTeam parent.

## Recovery, Lifecycle, and Memory

Durable sessions require an explicit database path; intentionally volatile receipts carry no restart guarantee.

Restoration validates detached state and managed files, commits required recovery facts, publishes the new runtime, and only then schedules eligible people and timers.

For an active Agent, offline time counts toward sleep, timed suppression, and tool cooling by default.

After publication, due sleep enters wake scheduling, due suppression is settled and releases eligible reminders, and an elapsed tool cooldown permits subsequent admissions.

An admitted timer handoff excludes restore through its local lock waits and receipt settlement, while dormant timers wait for publication or rollback.

Affected active owners receive interruption evidence through their own activity; old external tasks are not replayed, polled, or reconnected automatically.

Unchanged persistent UUIDs identify the same people after restore, although Python Agent and configuration objects are reconstructed.

The Host must reacquire current objects, using `manager.root_ai` or its active Agent index and saved IDs, before further operations.

Host-confirmed Agent death is terminal, retains personal history and private artifacts, closes current relationships, and settles outstanding personal observers even if no worker started.

`reactivate_agent()` applies only to retained or archived identities.

Retiring an Agent with `retain` or `archive` freezes sleep, timed suppression, and tool cooldowns at the accepted retirement by default.

Reactivation resumes frozen durations at acceptance, including after a restart during retirement.

Advanced episodic memory remains optional and disabled by default; personal activity and voting do not depend on indexing.

See [API Reference](user/API_Reference.md), [State Persistence](State_Persistence.md), [Team Governance](Team_Governance.md), and [Selective Episodic Memory](Selective_Episodic_Memory.md) for the corresponding contracts.

The [personal activity flowchart](flowcharts/Personal_Activity.md) summarizes admission, intent, and resource boundaries.
