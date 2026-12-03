# Hierarchical Dynamic Delegation Specification

This document details the lifecycle, execution protocol, spawning gates, and safe ReAct tool parsing of the **Hierarchical Dynamic Delegation** framework under the ATT topology.

## 1. Dynamic Spawning & Lineage Hierarchy

An Agent may explicitly propose a specialized AgentTeam; ordinary tasks do not automatically create organizations.

ATTManager tracks an explicit forest rather than assuming every team descends from Root AI:

* **Agent parent**: Any explicitly eligible Agent, including Root AI, can be recorded as an organizational parent.
* **Independent AT**: A team with no organizational parent, regardless of its creator; membership must satisfy `config.min_subagent_team_size` (default: three).
* **Attached AT**: A team with an explicit Agent or AgentTeam parent; creation depth is constrained by `config.max_delegation_depth`, and prospective-parent acceptance governs later attachment.

Both individual `Agent` instances and `AgentTeam` instances support dynamic spawning via the unified `launch_att()` method.

Agents inspect each team's purpose and progress through explicit discovery queries.

New Agent identities support **heterogeneous LLM model routing** through stable aliases backed by directly registered clients or the generator handler.

For a detailed visual of spawning and topology changes, see [Lineage Tree Mutations](flowcharts/Lineage_Tree_Mutations.md).

## 2. Dual-Mode Bounded Reasoning Loops & Safe Parsers

Agents act through their continuing personal runtime, with Text or Native protocol selected by configuration and explicit client capability.

### Provider Protocol Selection

One common continuing-person runtime supports two provider protocols without a separate team execution engine:

1. **Text ReAct Mode (`"text_react"`)** parses a balanced Python-call or XML Action, validates literal arguments, and feeds the classified observation back to the same personal Working Context.
2. **Native Tool Calling Mode (`"native"`)** passes provider-neutral `List[Tool]`, normalizes returned calls, executes independent calls concurrently, and retains valid call/result sequencing.
3. **Auto Mode (`"auto"`)**: Uses the manager's safe capability probe, which selects Native only for a synchronous literal `True`.

   Invalid outcomes received by that probe emit a sanitized event and fall back to Text ReAct.

   Direct clients and wrapped generator handlers use the [documented capability contract](Tool_System.md#2-one-runtime-with-two-provider-protocols), with the concrete binding captured for the current invocation.

### Prompt Sequence Protocol

1. **System Instruction**: Injects ReAct formatting instructions alongside the dynamic identity profile and the list of available tools:

   ```text
   Thought: Analyzing rule constraints in database.
   Action: query_sqlite("SELECT status FROM characters WHERE name = 'Iris'")
   Observation: [('dead',)]
   
   Thought: The character Iris is dead in the DB.
   Final Answer: Timeline conflict found: Iris is dead, contradiction exists.
   ```

   * **Continuation boundary**: An ordinary final answer neither stops personal activity nor publishes to team chat; technical request and tool-batch limits create fairness checkpoints, not discussion rounds.

2. **Robust Action & Safe Argument Parser**:
   The ReAct parser accepts the following action formats and validates their arguments before execution:
   * **Alternative XML Tag Format**: The parser natively extracts actions structured as XML tags, e.g. `<action name="tool_name">arguments</action>`.
     If the arguments inside the XML block are wrapped in Markdown code fences (e.g., ` ```python ... ``` `), the parser automatically strips them.
   * **Standard Action Format with Markdown Code Block Stripping**: The parser supports the classic `Action: tool_name(arguments)` pattern and handles wrapping inside Markdown code blocks (e.g., `Action: ```python tool_name(arguments) ``` `).
   * **Balanced Python-Call Scanner**: The standard Action scanner tracks `()`, `[]`, `{}`, single and double quotes, triple quotes, escapes, multiline content, Markdown fences, and Unicode.
     It closes the invocation only when the outer call delimiter closes, so parentheses inside string values cannot truncate the call.
   * **Literal-Only Arguments**: Arguments must be valid Python literals or keyword assignments.
     Truncated expressions, duplicate keywords, expanded `*args`/`**kwargs`, identifiers, unknown parameters, and type mismatches become `invalid_arguments` observations and never execute the tool.
     There is no positional-string fallback.

3. **On-Demand Entity Discovery**:
   Text ReAct, Native, and personal interactions advertise the available `list_entities`, `search_entities`, and `inspect_entity` tools instead of automatically injecting the global Agent directory or full AgentTeam topology.
   Agents may discover collaborators, peer teams, and potential migration parents across ordinary topology branches, while every action still performs its own consent and authorization checks.
   `manager.render_topology_tree()` remains a trusted-host diagnostic; see [Agent and AgentTeam Discovery](Agent_and_AgentTeam_Discovery.md) for public directory fields, ordering, and entity-position pagination.

## 3. Explicit Escalation

`delegate_escalation(objective, rationale)` addresses the current AT's actual AgentTeam parent through the configured communication gate.

The tool is unavailable for an Agent parent or an independent AT; there is no implicit Root recipient.

Escalation does not bypass an Agreement requirement, force another person's intent or scope, or start a group discussion.

The receiving people can explicitly inspect the addressed reference and choose how to respond through their ordinary activity.

AgentTeam-to-AgentTeam messaging follows ATTConfig at every actual depth, including the defined independent-side exemptions.

See [Autonomous Communication Governance](flowcharts/Autonomous_Communication_Governance.md) and [Team Governance](Team_Governance.md).

## 4. Consolidated Autonomy Tools

The available tool set is resolved for every invocation.

`dispatch_subagent` is hidden when dynamic delegation is disabled or the current depth reaches `max_delegation_depth`.

Creation and publication commands are unavailable when dynamic delegation is disabled; optional candidate validation and existing invitations remain inspectable without granting creation authority.

At maximum depth, a person may still propose an independent AT or an explicitly Agent-parented AT rather than attach another child beneath the current team.

Every ordinary creation path enforces the live parent depth, including direct Host creation, optional draft publication, explicit confirmation, and automatic creation after consent.

Staging and authoritative creation commits revalidate the limit, so a changed configuration or parent position cannot turn an earlier valid candidate into an over-depth AT.

Depth-limit denials are business results, not malformed tool arguments or automatic Agent health faults.

`delegate_escalation` is hidden when the current team has no AgentTeam parent, including when its parent is an Agent; voting tools follow the live voting configuration.

Identity prompts describe only tools that are actually available, so configuration changes and migrations affect the next model call immediately.

The [personal activity guide](Personal_Activity.md) explains admission and scope boundaries, while [background execution](Background_Tasks.md) retains the same owner without synchronously waiting for child business work.

* **`dispatch_subagent(...) -> JSON`** Creates a child of the current AT or opens its exact-revision consent request and returns the corresponding reference after the operation commits.
  `propose_team_formation` instead offers `organizational_parent="none"`, `"self"`, or `"current_team"`, with independence as its default.
  An initial task becomes addressed initial mail, not a synchronous discussion or fabricated completion.
* **Formation and Agent inbox tools**: `list_agent_inbox`, `mark_agent_inbox_read`, `inspect_team_formation`, `prepare_team_formation_draft`, `inspect_team_formation_draft`, `publish_team_formation_draft`, `revise_team_formation`, `respond_team_invitation`, `create_team_from_formation`, `abandon_team_formation`, and `decide_team_formation_late_join` operate from the invocation-scoped Agent identity.
  Every authorization-bearing action names the exact proposal revision it reviewed, and no tool accepts an acting-Agent override.
  See [Consensual Existing-Agent Team Formation](Consensual_Team_Formation.md).
* **Entity discovery tools**: `list_entities`, `search_entities`, and `inspect_entity` expose only public Agent and AgentTeam records and remain available independently of delegation depth or optional episodic memory.
* **`delegate_escalation(objective: str, rationale: str) -> str`**: Sends a help request to the direct parent AgentTeam through the configured peer gate and returns the delivery result without nested parent execution.
* **`update_team_purpose(new_purpose: str) -> str`**: Updates the purpose string of the caller's team.
* **`update_team_status(purpose: str, progress: str) -> str`**: Updates the current team's purpose and progress, which other Agents may inspect through explicit discovery.
* **`request_peer_communication(team_id: str, rationale: str) -> str`**: Requests a durable channel under the configured parent- or lineage-approval institution.
  The caller cannot override policy, direction, sender, or principals.
* **`send_peer_message(team_id: str, message: str) -> str`**: Durably sends from the invocation-scoped AgentTeam.
  Approval institutions require an active Agreement; permissive mode does not.
* **`revoke_peer_agreement(agreement_id: str, reason: str) -> str`**: Lets either endpoint AgentTeam revoke a channel.
* **`list_peer_requests(status: str = "pending") -> str`**: Lists communication requests visible to the current endpoint or approval AgentTeam.
* **`list_peer_agreements(active_only: bool = True) -> str`**: Lists Agreements whose endpoints include the current AgentTeam.
* **`add_team_member(team_id: str, role_name: str, model_name: str, role_description: str, system_instructions: str) -> str`**: Allows parent teams to administratively add a new member with custom configurations to a child team.
* **`remove_team_member(team_id: str, agent_name: str) -> str`**: Allows parent teams to administratively remove a member from a child team, enforcing the configured minimum team size.
* **`initiate_membership_vote(...) -> str`**: Proposes adding or removing a member and sends eligible voters ordinary system mail.
* **`list_membership_votes(active_only: bool = True) -> JSON`** / **`inspect_membership_vote(proposal_id: str) -> JSON`**: Shows proposals and current visibility settings in the selected AgentTeam scope.
* **`set_membership_vote_visibility(proposal_id, show_votes_during=None, show_votes_after=None) -> JSON`**: Lets the initiating Agent change either setting while a proposal is active.
* **`cast_vote(proposal_id: str, vote: str, public: bool = True, rationale: str = "") -> str`**: Records a member's `Agree`, `Disagree`, or `Abstain` ballot.
* **`retract_membership_vote(proposal_id: str) -> str`**: Withdraws an active individual proposal the caller initiated or an active proposal initiated by the caller's current AgentTeam.
* **`request_migration(target_parent, rationale) -> JSON`**: Returns a durable request reference while actual principals decide; `target_parent` is an explicit Agent/AgentTeam principal or `None` for voluntary detachment.
* **`inspect_migration_request(request_id: str) -> JSON`**: Lets the moving, target, or original-parent AgentTeam inspect pending or terminal migration progress.
* **`create_doc_library(name: str, description: str, is_public: bool) -> str`**: Creates a new document library owned by the caller's team.
* **`update_library_metadata(lib_id: str, description: Optional[str], is_public: Optional[bool]) -> str`**: Updates metadata or visibility of a library owned by the caller's team.
* **`list_public_libraries() -> str`**: Lists all document libraries registered as publicly visible.
* **`grant_library_permission(lib_id: str, path: str, target_team_id: str, permission: str) -> str`**: Owner team grants READ/WRITE permission to a target team for a path in their library.
* **`revoke_library_permission(lib_id: str, path: str, target_team_id: str) -> str`**: Owner team revokes permissions.
* **`write_library_file(lib_id: str, path: str, content: str) -> str`**: Writes content to a file in a library (requires WRITE permission).
* **`read_library_file(lib_id: str, path: str, start_line: int = 1, end_line: Optional[int] = None, start_character: int = 1, character_count: Optional[int] = None, expected_file_version: Optional[str] = None) -> FileReadResult`**: Reads a token-bounded normalized text range with live READ permission and effective-model token counting.
* **`recall_memory(memory_id: str, start_line: int = 1, end_line: Optional[int] = None, start_character: int = 1, character_count: Optional[int] = None, expected_segment_version: Optional[str] = None) -> MemoryRecallResult`**: When optional episodic memory is enabled, recalls an Agent-owned historical segment with exact line/Unicode-character continuation coordinates and Segment-version validation.
* **`delete_library_file(lib_id: str, path: str) -> str`**: Deletes a file or directory in a library (requires WRITE permission).
* **`list_library_files(lib_id: str, path: str) -> str`**: Lists files and directories under a path in a library (requires READ permission).
* Custom tools (e.g. database query, semantic search) can be registered dynamically by the host application on `ATTManager`.

## 5. Atomic Team Creation

`create_agent_team()` validates the creator, team size, new-member configuration, existing active Agent references, duplicate identities, model aliases, initial document paths and bodies, and mutually exclusive fields before any mutation.
Existing Agent inputs open invitations; they do not enter the creation transaction until they accept.

`await manager.create_agent_team_async(...)`, `dispatch_subagent`, and `propose_team_formation` wait for the exact accepted team or proposal before returning its reference.

Accepted initial instructions are addressed to the new team's members and can start eligible work independently of the caller.

Every consent-bearing proposal starts at revision `1`.
Material changes create immutable revision history, reset retained invitation attitudes, and require renewed consent; stale callers cannot respond or create from an older revision.
An optional validated candidate can be prepared by the initiator during current activity and explicitly published, but is never a compulsory draft or detached synthesis job.

New Agent identities, their Private DocLibs, the Team DocLib, and initial files are created under a detached staging directory after the formation becomes eligible.
Accepted existing members retain the same object, UUID, identity fields, model binding, memory, invocation lock, lifecycle state, Agent inbox, and Private DocLib; formation notifications are appended to that existing inbox rather than replacing it.

The topology lock then revalidates and commits registry and parent/child state while DocLib directories are atomically published.

A failure at validation, construction, or publication restores registries, pointers, dirty state, and filesystem directories; callbacks, logging, and auto-save begin only after commit.
A successful commit adds only `team_id ↔ agent_id` relationships for existing Agents and introduces no framework-level team role.

Parent-side member administration rechecks the child's captured position and the caller's current authority when the membership change commits.

Synchronous delegation admission applies to work that actually waits for an Agent invocation.
Existing-Agent formation is asynchronous and does not reserve a dependency merely because an invitation exists; the general wait-for graph still rejects any later synchronous direct or transitive cycle.

A later personal activity failure does not roll back an already committed AgentTeam.

Nonblocking formation itself creates no model-wait dependency; operations that actually synchronously wait still reject arbitrary transitive wait cycles.

## 6. Team Governance & Democratic Voting System

To ensure team autonomy and collaborative membership management, the ATT framework introduces an optional, asynchronous democratic voting system:

* **Optional Activation**: Enabled via `ATTConfig(enable_membership_voting=True)`.
  By default, it is disabled (`False`).
* **Proposal Mechanics**
  Any current member can call `initiate_membership_vote` to propose adding a new Agent (defining their role, description, instructions, and model) or removing a member.
  An individual proposal records a public `Agree` ballot for its initiator.
  An AgentTeam proposal starts with an empty ballot set.
* **Personal Mail**
  At proposal creation, eligible members who have yet to vote receive a system email through the ordinary personal inbox and notification path.
  A member who joins during voting receives the same email for each active proposal with stored visibility settings on which they still have a ballot to submit.
  The inbox retains one notice per recipient and proposal across subsequent departures and rejoins.
  The email contains a proposal reference, which the recipient can open before selecting the proposal's AgentTeam scope and inspecting it.
  Opening or marking mail read leaves the ballot unchanged.
* **Unanimous Participation**
  A proposal can settle once **all** current members have explicitly cast a vote (`"Agree"`, `"Disagree"`, or `"Abstain"`).
  `Abstain` counts as participation.
  Silence leaves a ballot unsubmitted.
  A departed member's stored ballot does not count while that member is absent.
  If a departure leaves a complete set of current ballots, a current voter can repeat their exact submission to settle the proposal.
* **Consensus Gate**: If all members have voted, the framework calculates the ratio of `"Agree"` votes.
  A **$\ge 2/3$ majority** of total members is required to approve the proposal.
  Approved proposals commit their membership effect immediately through the common relationship transaction; no discussion-round boundary delays execution, and removal does not retire the person.
  Rejected proposals are closed without modification.

### Ballot Visibility

The initiating Agent sets `show_votes_during` and `show_votes_after` when creating a proposal and can update either setting while it is active.

Both settings default to `True` and apply independently to the corresponding phase.

Current members can always inspect the proposal, its settings, its status, and their own ballot from the selected AgentTeam scope.

When the applicable setting is open, `inspect_membership_vote` shows the identity, choice, and rationale of each public ballot in the tally.

During voting, the view includes the number of current members who have voted and the size of the electorate.

After closure, the view includes the final counts for `Agree`, `Disagree`, and `Abstain`, including private ballots, using the electorate at closure.

Only the voter can inspect an individual private ballot through the tools.

Closing a query setting takes effect on subsequent queries.

Reopening it includes public ballots already cast while the view was closed.

Previously obtained observations stay with the Agent that received them.

Proposal changes, live access checks, and ballot settlement share the AgentTeam state lock.

The proposal and its initial mail commit together.

A new member's vote mail commits with the joining relationship, and a complete ballot commits with its membership effect.
