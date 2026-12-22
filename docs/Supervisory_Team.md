# Supervisory Team

Health supervision is event-driven and does not grade ordinary business output, progress, quality, or completion.

Each admitted assessment creates a real, fresh, privileged AgentTeam through Manager's staged team creation.

The temporary people use the same personal scheduler, provider-request service, invocation locks, ToolExecutor, quota ledger, and writer as ordinary people.

There is no separate audit reasoning engine, discussion round, whole-team session lock, or reused auditor memory.

## Purpose and Assessment Authority

Health assessment interprets explicitly admitted technical evidence about an Agent, AgentTeam, or ATT.

It helps distinguish a repeated protocol problem, supported operational degradation, and insufficient evidence while leaving the participants' ordinary work judgments to them.

A story's style, an unfinished investigation, or a quiet conversation supplies no general framework criterion for failure.

A temporary audit AT gives the assessment real participants, scoped communication, normal invocation protection, and the common execution and quota services.

Its predefined privileges constrain those participants to one assessment.

Fresh participants keep audit-specific context isolated between cases, and dedicated evidence records preserve accountability after the temporary identities disappear.

## Triggering an assessment

The strict defaults in `ATTConfig.health` are:

| Evidence | Default behavior |
| --- | --- |
| Confirmed permission-execution or state-integrity fault | Apply the trusted deterministic protection immediately and retain an incident; do not wait for an audit. |
| Model protocol corruption | Three consecutive structurally classified failures for one Agent within 600 seconds request assessment; a valid response resets that streak. |
| Invalid tool arguments | Five consecutive errors of the same category for one Agent and tool within 600 seconds request assessment; a successful call to that tool resets its streak. |
| Semantic suspicion | Disabled unless the Host enables a detector and explicitly supplies its authorized evidence provider. |
| Silence, normal waiting, permission or business denial | Do not automatically trigger health assessment. |

Provider timeouts, disconnections, and availability faults belong to resource availability, not automatic Agent blame.

Reaching a threshold means that inspection is warranted, not that the Agent is unhealthy or an intervention is authorized.

The observation window ages detection samples only; it never expires a retained incident.

Each logical model response or tool invocation contributes at most one detection observation; internal execution retries, duplicate callbacks, and replayed observers do not multiply that count.

Detection streaks belong to the same immutable Agent identity across memberships, so joining or leaving an AT does not reset them.

A tool's argument streak remains separate from other tools and groups consecutive failures by argument-error category.

Even when semantic detection is enabled, repetition, special characters, or non-English output alone are insufficient evidence of a health problem.

The Host-supplied detector must use explicitly authorized evidence rather than treating a language or writing style as a failure classification.

The Host can explicitly request an assessment:

```python
from ai_team_team import HealthSubject

admission = await manager.request_health_assessment(
    HealthSubject(kind="agent", subject_id=agent.agent_id),
    {"kind": "host", "facts": ["An explicitly authorized technical observation."]},
)
result = await manager.wait_for_health_assessment(admission.audit_id)
```

Equivalent active assessments coalesce by subject and stable evidence fingerprint.

A temporary inability to provision auditors retains the threshold evidence and incident without converting it into a personal activity failure.

This includes temporary filesystem failures while staging audit workspaces; incomplete staging leaves no registered auditors or private directories behind.

Persistence and integrity failures remain explicit failures.

For example, repeated invalid arguments to one tool can request assessment after the configured threshold while other tools and teammates continue normally.

A successful call to that tool resets its corresponding streak, and a move to another team leaves the same person's detector evidence intact.

The threshold supplies a reason to inspect, while the resulting assessment can still be healthy or unknown.

Provider timeout and authentication evidence instead follows the resource-availability path.

Confirmed permission-enforcement or state-integrity violations require immediate trusted protection and an incident because delaying enforcement until an auditor responds would leave the authoritative boundary unresolved.

The audit can assess admitted evidence about that fault after deterministic protection has already been applied.

## Fresh managed lifecycle

Each assessment creates new auditor identities, private working contexts, and a genuine temporary AgentTeam.

The predefined electorate is retained before auditor execution begins.

The total deadline defaults to `health.audit_timeout_seconds=600`, starts at admission, and includes scheduler queueing, provider waits, tool work, and communication.

The live deadline uses the runtime's monotonic clock, so wall-clock corrections leave the admitted duration intact.

Findings record elapsed time against the wall-clock interval captured at admission.

It is independent of the 120-second parent-failover deadline.

Late provider responses or finding tools cannot acquire authority after that deadline.

Durable settlement and cleanup may finish after the model-execution deadline.

Auditors can explicitly read only admitted evidence, share permitted findings in their restricted team, inspect that conversation, submit their own structured finding, and choose idle.

Their tool view excludes ordinary private files, business tools, recruitment, topology changes, model selection, and peer communication.

Every predefined auditor must submit a valid finding before a strict majority can form a health conclusion.

Text answers and discussion summaries are not findings, and no chosen member compiles an authoritative consensus on behalf of the others.

A missing finding, failure, cancellation, tie, or deadline produces `UNKNOWN`.

Cancelling an accepted assessment before its auditors start still records `UNKNOWN` and cleans up the temporary team and its Agents.

Audit activity does not recursively trigger more audits.

### Assessment Sequence

1. Accept the subject, authorized immutable evidence, predefined participants, and total deadline.
2. Stage and register one temporary team and fresh restricted Agents through Manager's team mechanisms.
3. Admit each auditor through the common personal runtime with its exact audit scope and evidence access.
4. Let auditors explicitly inspect evidence, exchange permitted findings, and submit individual structured results.
5. Aggregate complete valid participation under the audit contract, or record UNKNOWN on missing evidence, failure, cancellation, tie, or deadline.
6. Accept the result and applicable incident evidence, then remove the temporary runtime team, people, and workspaces through owned cleanup.

The total deadline includes time waiting for scheduler or provider capacity.

Starting another call or exchanging another finding does not renew it.

Required evidence settlement and teardown can finish afterward, since the model-work deadline cannot invalidate an already accepted local commit.

## Evidence and privacy

Assessment admission accepts a small immutable evidence object and explicitly authorized observation references.

It does not sweep personal windows, private libraries, direct chat, background-task results, or hidden model reasoning.

Scoped model requests, sanitized execution observations, explicit shared findings, individual structured findings, identities, deadlines, and the final result remain retained in audit-specific records.

Audit prompts and transient observations do not join ordinary Agent Journal or episodic-memory ownership.

Temporary teams, auditors, and DocLibs are omitted from ordinary topology, discovery, and state snapshots.

Completion or failure removes the temporary runtime identities after accepted evidence has settled.

Restore retains the evidence and marks interrupted assessments unknown; it never restores or reuses the temporary people or automatically replays the audit.

Admitted evidence is an explicit access boundary.

The audit service does not automatically read a subject's private documents to explain its behavior, and a shared ordinary membership gives auditors no additional file rights.

Auditors obtain allowed facts through their restricted evidence tools, so retained provider and tool records can be checked against exactly what the assessment was permitted to inspect.

This also isolates concurrent assessments.

Each has its own team, people, evidence references, invocation contexts, and findings while ordinary Agents continue with their own model windows.

A full save taken during those activities preserves ordinary owners and audit-specific evidence without turning temporary auditors into persistent ordinary recruits.

## Result model

`AuditResult` has independent health and operational axes:

```python
AuditResult(
    status=AuditStatus.HEALTHY,
    reason="Every predefined auditor supplied a valid finding.",
    cause=None,
    operational_status=OperationalStatus.HEALTHY,
    operational_reason="Independent operational evidence was assessed.",
)
```

Health status is `HEALTHY`, `UNHEALTHY`, or `UNKNOWN`.

Operational status is `HEALTHY`, `DEGRADED`, or `UNKNOWN`.

A subject can be unhealthy and operationally degraded at the same time.

`operational_status_decision_mode="framework"` preserves the admitted framework operational evidence while auditors assess health.

`"supervisor"` requires the structured auditor findings to decide both axes.

`"framework_then_supervisor"` allows review and preserves the framework operational result when no trustworthy operational majority exists.

## Incident lifecycle

Non-healthy assessment results and configured operational degradation create or merge durable incidents.

A stable fingerprint retains occurrence count, first time, latest time, and technical references without message or private-file bodies.

There is no incident TTL and no hard limit that drops unique alerts.

`audit_unknown_escalation_mode` accepts `"queue"` or `"wake"`, while `operational_degraded_escalation_mode` additionally accepts the default `"none"`.

Attention follows the subject's actual current organizational authority rather than an implicit Root or a stale notification recipient.

Incident claims and acknowledgements revalidate that authority at their commit boundary, so waiting behind a topology change cannot preserve a former parent's authority.

Queue mode records an addressed notice without forcing activation.

An already active person may receive that queued notice in the next eligible model frame.

Wake mode requests eligible personal activity, and the protected health notice may end sleep even without an ordinary early-wake condition.

The same Agent chooses how to respond; presentation does not supply a reply, ballot, incident claim, or acknowledgement.

A busy person's invocation retains its captured scope, while a subsequent admission revalidates current scope authority.

Incident handling is explicit:

```python
incident = manager.inspect_health_incident(incident_id)
async with manager.handle_health_incident(incident_id) as claim:
    # Perform authorized technical handling.
    await manager.acknowledge_health_incident(
        incident_id,
        incident["occurrence_count"],
        claim_token=claim.get("token"),
    )
```

Reading an email does not claim or acknowledge an incident.

A new occurrence invalidates acknowledgement of an older generation.

Failure, cancellation, and restart release active claims to pending, and explicit Host clearing acknowledges attention without deleting retained evidence.

Whole-ATT and root-level attention uses ordered metadata-only `on_system_event` callbacks.

Neither a health finding nor an incident implicitly grants business-repair, file, membership, permission, or model authority.

### Occurrence Generations and Explicit Handling

Suppose an authorized handler claims an incident at occurrence count 3 and a fourth occurrence arrives before acknowledgement.

Acknowledging the older generation cannot close attention for the new occurrence.

The stable fingerprint merges the repeated condition while its count and first/latest times preserve the evidence that it continued.

Claims provide exclusive handling evidence, and failure or cancellation releases them to pending.

Retiring an Agent under `retain` or `archive` releases all claims it holds.

The retained death receipt also releases that Agent's claims, so a new handler can take over while external tasks are still stopping.

When an Agent leaves the designated parent AgentTeam, including through team dissolution, only its claims held through that team are released.

When an AgentTeam changes parent or becomes independent, the position change releases claims for that AgentTeam held by Agents who lose handling authority.

The Host and any Agent authorized under the new parent may continue handling an incident they already claimed.

The release commits with the authority change, preserves the incident's evidence and occurrence count, and requires the next handler to obtain a new claim token.

Reading a notice, reaching idle, or completing an unrelated task supplies no handling acknowledgement.

This permits long-lived incidents without a TTL and avoids creating an unbounded new record for every repeat of the same condition.

The [health runtime tests](../test/test_att/test_institutional_runtime/test_health.py) exercise restricted auditor inputs, actual findings, concurrent ownership, and cleanup.

The [incident authority tests](../test/test_att/test_institutional_runtime/test_incident_authority_publication.py) cover authority revalidation around accepted attention transitions.

See [Personal Activity](Personal_Activity.md) for the shared execution mechanism and [Background Tasks](Background_Tasks.md) for factual execution-health signals and stop limitations.

The [execution-health reference](Autonomous_Agent_Runtime_Architecture/Execution_Health.md#relationship-to-health-supervision) distinguishes supported task observations from a subject's supervisory assessment.
