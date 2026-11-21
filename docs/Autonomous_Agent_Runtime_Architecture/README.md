# Autonomous Agent Runtime Architecture

ATT provides an autonomous Agent runtime for scheduling and executing each Agent's continuing personal activity.

An Agent remains one continuing individual with its own identity and memory across team memberships.

The runtime admits personal activity, prepares valid model contexts, coordinates tools and executors, and publishes accepted state transitions.

Formation consent, governance cases, communication policy, topology decisions, and health assessment retain their separate rules and authority while using these execution services.

## Identity, Organization, and Execution

An Agent may investigate a question for one team, receive a personal invitation, and review a result produced while acting for another team.

All three matters reach the same person, whose instructions, memory, model binding, inbox, and private workspace remain continuously owned by its stable Agent identity.

Membership supplies relationships and applicable organizational authority for that person's actions.

The runtime coordinates this activity at the Agent level because each model request reads and extends the person's Working Context.

Independent invocation loops for every membership would let several requests interpret and update that same context concurrently, with incompatible assumptions about current scope and pending tool results.

One serial personal activity gives those updates an order while allowing different Agents and authorized background executions to progress independently.

An AgentTeam supplies a shared conversation, membership, documents, topology, and collective authority.

Its members can participate at different times and pursue different aspects of their work.

Explicit publication lets each person decide which conclusions or requests to share, while the organization remains available when an individual chooses silence, idle, or sleep.

Several runtime identities describe different parts of this process.

| Identity | Lifetime and purpose |
| --- | --- |
| Agent ID | The continuing person across relationships, activity, and restored runtimes. |
| Admission ID | One accepted period of personal activity, potentially spanning several bounded invocations. |
| Invocation ID | One captured scope and bounded sequence of model requests and tool batches, with a committed context boundary. |
| Model request ID | One provider attempt with its own frame, transport evidence, outcome, and quota claim. |
| Execution ID | One registered operation with its original owner and scope, including retries and any later background detachment. |

These lifetimes allow a person to continue after a technical scheduling yield, an execution to outlive its foreground wait, and a restored runtime to describe interruption without pretending to resume a Python coroutine.

## A Continuing Personal Activity

Consider Mira, a member of a research AT and a writing AT, currently acting in research scope.

1. A Host admission or eligible addressed arrival schedules Mira's identity through the common personal runtime.
2. The runner captures the research scope, prepares the current personal window and eligible notification references, and admits a bounded provider request.
3. A writing-team message arriving during that request remains an accepted source for a later valid frame.
4. Mira may deliberately read the new message and request a subsequent writing scope, while every call in the current tool batch retains its original research scope.
5. A background-capable operation can continue under its original execution identity while Mira proceeds with another matter.
6. A checkpoint accepts the complete personal exchange and any staged scope or intent change before the next invocation begins.

The same process handles addressed governance mail, but only the institution's explicit choice tool can submit a ballot.

A scope transition also grants only the authority of the selected scope and live relationships, even when the personal memory contains information from several teams.

The scheduling, context, execution, and institutional chapters below explain the acceptance and failure boundaries within this sequence.

## Documents

| Document | Responsibility |
| --- | --- |
| [Personal Scheduling](Personal_Scheduling.md) | One admitted owner, bounded invocations, fair continuation, explicit controls, and answer observers. |
| [Context and Notifications](Context_and_Notifications.md) | Captured scope, source references, presentation claims, unread state, checkpoints, and privacy. |
| [Authority and Privacy](Authority_and_Privacy.md) | Continuing ownership, current grants, source retention, worker authority, institutional profiles, and secondary disclosure. |
| [Model and Tool Execution](Model_and_Tool_Execution.md) | Provider-neutral requests, quota reservations, retries, executor admission, detachment, and resources. |
| [Executor Integration](Executor_Integration.md) | Strict effect/scope declarations, binding hooks, resource resolvers, health evidence, and a custom executor example. |
| [Execution Health](Execution_Health.md) | Declared signals, independent deadlines, observation ordering, attention, uncertainty, and supervision boundaries. |
| [Institutional Services](Institutional_Services.md) | Explicit ballots, formation, communication, topology, resource decisions, and restricted audits. |
| [Lifecycle and Recovery](Lifecycle_and_Recovery.md) | Intent, availability, sleep, suppression, retained death, shutdown, and restoration handoff. |
| [Concurrency and Observers](Concurrency_and_Observers.md) | Lock responsibilities, accepted transactions, isolated execution context, and ordered callbacks. |

For public usage, start with [Personal Activity](../Personal_Activity.md), [Personal Conversations](../Personal_Conversations.md), and [Background Tasks](../Background_Tasks.md).

For physical state and publication mechanics, see [Database Architecture](../Database/README.md).

## Service Ownership

| Component | Owned responsibility |
| --- | --- |
| [Personal activity](../../src/ai_team_team/core/manager/activity/) | Admission, scheduling, captured invocation context, notifications, controls, model waits, and checkpoints. |
| [Messaging](../../src/ai_team_team/core/manager/messaging/) | Explicit team/direct sources, relationship authorization, personal views, read state, and reminders. |
| [Execution](../../src/ai_team_team/core/manager/executions/) | Registered operation admission, attempts, resources, detachment, results, controls, and factual health. |
| [Governance](../../src/ai_team_team/core/manager/governance/) | Exact cases, frozen eligibility, strict ballots, and institution-specific outcome publication. |
| [Manager facade](../../src/ai_team_team/core/manager/facade/) | Public Host entry points over the cooperating services. |
| [Restore](../../src/ai_team_team/core/manager/restore/) | Detached reconstruction, interruption settlement, recoverable publication, and post-publication handoff. |

Accepted source records are authoritative; process-local ready queues and Tasks are scheduling mechanisms over those records.

An ordinary answer, an empty queue, a successful tool, or a health finding does not certify completion of the AIs' work.

Work plans and business judgments remain deliberate artifacts in existing personal and team DocLibs, without a compulsory WorkItem model or framework-appointed business evaluator.

The [work and completion boundary](../Personal_Activity.md#work-conversation-and-completion) distinguishes these artifacts and participant judgments from conversation, registered execution, and institutional authority.

## Durable Facts and Reconstructed Runtime

Accepted records preserve sources, ownership, scopes, personal checkpoints, decisions, and execution evidence.

Queues, locks, timer Tasks, provider connections, and executor workers implement those records in the current process.

This separation lets scheduling apply backpressure while accepted messages remain available, and lets recovery rebuild eligible activity without replaying uncertain external actions.

Authority is checked where an operation acts on a resource or accepts a domain transition.

The person remains the owner across a membership change, while its ability to publish for the former team or access that team's documents follows the current relationship and ACLs.

Runtime generations and revocable execution authority additionally prevent an old local worker from using a newly restored graph.

The [database guides](../Database/README.md) explain the records and exact receipt boundaries, and [institutional services](Institutional_Services.md) explain how consent and collective decisions use this infrastructure.
