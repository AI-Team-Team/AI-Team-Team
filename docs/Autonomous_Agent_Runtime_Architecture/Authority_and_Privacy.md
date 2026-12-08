# Authority and Privacy Across Activities

ATT preserves each Agent's continuing identity while evaluating authority for the particular operation it is performing.

This document explains how invocation scope, organizational decisions, personal history, document permissions, execution lifetime, and information disclosure interact.

## Continuing Ownership and Current Authority

An Agent owns its instructions, model binding, Working Context, inbox, private artifacts, and executions across all memberships.

A membership establishes a relationship with an organization and the authority that relationship currently permits.

For example, an Agent leaving a research AT keeps its personal notes and the history it was entitled to retain, while a new write to the research library must satisfy current membership and ACL checks.

This distinction lets the same person remember earlier work without making every earlier permission permanent.

The framework also records the origin of information and operations so retained ownership can be distinguished from current access.

| Relationship or record | Authority established |
| --- | --- |
| Active membership | Eligibility to act in the selected team under its applicable rules |
| Personal friendship | Direct-contact permission subject to current blocks and refusal |
| Communication Agreement | An organizational message channel in its allowed direction |
| Exact formation attitude | The person's disclosed position on that proposal revision |
| Accepted governance ballot | One eligible person's strict choice in that exact case |
| Team-library ACL | READ or WRITE for the specified team and normalized path |
| Private-library ownership | Personal access for the active owning Agent |
| Historical chat view | Inspection of the information authorized by that relationship interval |
| Accepted execution | One owned operation under its original captured scope and declaration |

Each record answers its own authorization question.

A friendship can permit direct conversation while an organizational channel remains unavailable, and an organizational channel can exist while the counterpart has no file access.

## Captured Invocation Scope

An ordinary invocation captures the registered Agent, invocation identity, runtime generation, and one `PersonalScope` or `AgentTeamScope`.

The selected scope is stated in the model instructions and retained in operation provenance.

A person belonging to several ATs can see eligible summaries from those conversations while each team-sensitive action uses the one captured team.

The model-facing tool resolves its actor and team from invocation context instead of accepting another sender, voter, owner, or policy override.

Host APIs that take an explicit actor validate the actual registered object and its eligibility through their own entry points.

### Scope Changes During a Native Batch

Suppose an Agent acting in team A issues a file write together with `set_operation_scope` selecting team B.

Every issued sibling keeps team A's captured scope, including its file authorization and publication provenance.

The requested B scope becomes effective only after the complete exchange and accepted personal boundary, with membership validated again.

This gives all calls in the batch a consistent authority context even when they execute concurrently.

### Membership Loss During a Wait

An in-flight model response can contain information lawfully produced before membership ended.

The runner can preserve that personal output while returning explicit denied observations for calls issued under the ended team scope.

The following valid personal invocation carries the same memory without current authority from the former AT.

Selecting a new team afterward provides only that new scope's live rights.

See [Context and Notifications](Context_and_Notifications.md#ending-a-team-scope) for the provider-valid transition.

## Documents and Explicit Publication

Private DocLib access is checked against the invocation's active registered Agent and the library's actual owner.

Team ACLs, public discovery, metadata queries, and managed links cannot expose an entire private library.

`publish_private_file` deliberately copies a selected ordinary file into the current team's built-in library after source-owner, membership, and target WRITE checks.

The private source remains personally owned, while the accepted copy becomes available under the target library's own access rules.

Team and external-library operations check the selected team's current ACL at each applicable protected access and publication boundary.

ACLs and persisted file identities use the exact normalized spelling, and each library rejects case-only sibling collisions across files, directories, and links.

Managed file links retain registered library IDs and exact relative paths, with every hop and the terminal file checked during use.

Deleting or moving the target file leaves the link available for restore as an unavailable reference, and recreating an ordinary file at its exact path makes the link usable again under the live ACL.

Revoking a grant can prevent access through an existing link, and a write through a link requires an existing target file.

Filesystem symlinks remain outside this managed-link mechanism and are rejected by DocLib path traversal.

The [file-reading guide](../Gated_Reading.md#4-authorization-and-privacy) specifies the public tools, token budgets, normalization, and native-symlink protection.

## Personal History and Source Changes

Personal ownership permits retained history within the information boundary that originally authorized it.

Team-chat eligibility follows actual membership intervals, and departure freezes the authorized revision and withdrawal facts at that ordered boundary.

A later edit or withdrawal changes live recipient projections without rewriting an earlier departure archive.

Rejoining adds another eligible interval while preserving the gap during which the person was absent.

Friendship removal, refusal, and blocking govern current direct deliveries without erasing previously authorized correspondence.

Foreground private-file reads, private filename listings, episodic recall, and explicit reads of background results use transient observation storage.

The model can use the raw observation in that invocation while durable snapshots, message history, and the Journal use a placeholder.

The owner can deliberately write a conclusion into an authorized artifact, but the framework does not automatically publish private observations into team chat or audit input.

Retained historical references consequently do not imply unrestricted retention or access for every kind of source body.

## Execution Authority Through Time

An execution captures its original owner, scope, tool declaration, resource claims, and runtime generation before side effects begin.

Detachment lets the owner proceed with other activity while that same execution continues with its captured authority.

Every accepted background result is stored as a protected record, including results of tools declared transient for foreground use.

Current membership, lifecycle, library identity, source bindings, and ACLs are still checked where the operation accesses or publishes protected resources.

### Source Revocation and Accepted Results

Consider an export admitted in team A whose owner subsequently moves to personal scope.

The export keeps A as its original scope and cannot borrow the owner's later team memberships.

If source permission is revoked before result acceptance, the new protected content cannot be retained merely because execution started earlier.

The service can instead accept a constant framework denial while preserving execution facts.

If the result was already lawfully committed, the default retained-result policy permits the owner to inspect that personal record after a later source revocation.

With `executions.retain_results_after_source_revocation=False`, retrieval requires current original-source authority and fails closed when that authority cannot be established.

Opaque external source declarations do not establish current source authorization in restrictive mode, while an explicitly source-free resolver has no source grant to revalidate.

This policy governs retained results and never permits a new source read or write under an expired grant.

### Generation and Operation Lifetime

A runtime generation identifies the published graph to which a live object and worker belong.

Replacing that graph prevents an old DocLib object or late executor from acting through the new manager state.

Execution authority is also revocable within the same generation.

When a tool ends or is cancelled, an inherited child task cannot use its old authority to start new managed effects merely because the same Agent has begun another invocation.

Already entered atomic local operations and accepted transactions have their own settlement responsibility, with final physical and source checks still applied.

See [Concurrency and Observers](Concurrency_and_Observers.md#isolated-execution-context) and [result acceptance](../Background_Tasks.md#result-acceptance-and-later-source-revocation) for the lifetime protocols.

## Institutional and Supervisory Authority

Formation, governance, communication, migration, and resource selection validate their own subjects and decision-bearing records.

A personal email, ordinary answer, read receipt, or presented notification supplies information for a choice without making that choice.

Temporary supervisory activity uses an ordinary team operation scope together with a trusted restricted audit profile.

That profile selects permitted evidence and tools for one assessment while its operation scope retains the ordinary `AgentTeamScope` representation.

Auditors can inspect explicitly admitted evidence and submit findings, with no implicit access to a subject's private library, direct correspondence, personal window, or task result.

Fresh audit participants share the normal scheduling and execution services while their retained forensic evidence remains separate from ordinary personal ownership.

A health conclusion or incident attention notice supplies no additional file, membership, repair, or model-switch permission.

## Disclosure Through Secondary Interfaces

Authorization applies before producing counts, previews, search results, pagination metadata, and linked references as well as before body retrieval.

For example, a former member's current-team unread count cannot disclose messages created after departure even when the person retains an older authorized archive.

Background task lists and searches inspect the owner's declared metadata rather than scanning protected result bodies.

Notification frames retain source references and authorized bounded summaries without storing a complete raw provider prompt.

Generic callbacks, logs, receipts, discovery, and health counters expose their explicit metadata fields rather than private bodies or sensitive arguments.

The original source's own retention, read, deletion, and access rules continue to govern deliberate inspection.

## Host Integration Boundary

ATT enforces these checks through its supported APIs, tools, managed resources, and execution services.

The process hosting ATT is a trusted administrator with access to its own filesystem, database, and runtime bindings.

A Host integration declaring external isolation, cancellation, or mutation safety must implement that capability for the raw resources it owns.

Internal leases can revoke subsequent ATT-managed operations, while a cancellation-resistant external call can retain an unconfirmed outcome outside that managed boundary.

After restore, Host code reacquires current Agent, team, and library objects before further supported operations.

## Implementation and Behavioral Evidence

The [resource gate](../../src/ai_team_team/core/manager/resources.py), [invocation context](../../src/ai_team_team/tool/context.py), [execution source checks](../../src/ai_team_team/core/manager/executions/queries.py), and [personal view resolver](../../src/ai_team_team/core/manager/messaging/views.py) enforce these boundaries.

The [execution-authority tests](../../test/test_att/test_agent_activity/test_execution_authority.py), [source-provenance tests](../../test/test_att/test_background_tasks/test_source_provenance.py), [discovery privacy tests](../../test/test_att/test_discovery/test_scope_and_privacy.py), and [audit runtime tests](../../test/test_att/test_institutional_runtime/test_health.py) exercise live access, secondary disclosures, and restricted evidence.
