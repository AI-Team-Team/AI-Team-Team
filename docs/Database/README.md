# ATT Database Architecture

ATT stores accepted identities, relationships, personal activity, execution facts, and institutional decisions in a versioned SQLite checkpoint.

This section describes the implemented database as a complete system rather than successive schema extensions.

The current schema version is `16`.

Unsupported versions and layouts are rejected before writable connections or schema changes, without migration or compatibility loading.

## Documents

| Document | Responsibility |
| --- | --- |
| [Current Schema](Schema.md) | All current table groups, identity references, ordering, and relational constraints. |
| [Relational Constraints](Relational_Constraints.md) | Exact primary/unique keys, partial indexes, cross-row authority, delete actions, and dependency order. |
| [Conversation Projections](Conversation_Projections.md) | Shared sources, ordered relationships, live/frozen personal views, read delivery, retained previews, and exact command evidence. |
| [SQL Reference](Schema.sql) | Complete schema 16 column, check, foreign-key, unique-key, and index declarations. |
| [Request and Token States](Request_and_Token_States.md) | Shared ordinary/audit/index request matrices, token settlement, presentation evidence, and interruption handling. |
| [Ownership and Evidence](Ownership_and_Evidence.md) | Ordinary identities, temporary audits, private data, historical authority, and runtime-only bindings. |
| [Transactions and Validation](Transactions_and_Validation.md) | Immutable capture, dependency closure, writer ownership, exact receipts, cancellation, and validation reuse. |
| [Recovery and Publication](Recovery_and_Publication.md) | Detached validation, file publication, rollback, interruption settlement, countdowns, and activation. |

For public save/load usage, see [State Persistence](../State_Persistence.md).

For scheduling and invocation boundaries, see [Autonomous Agent Runtime Architecture](../Autonomous_Agent_Runtime_Architecture/README.md).

For executable correctness requirements and measured evidence, see [Verification](../dev/verification/README.md).

## Implementation Map

The [model package](../../src/ai_team_team/database/models/) declares the physical tables, checks, foreign keys, and indexes.

The [persistence package](../../src/ai_team_team/database/persistence/) owns SQLite connections, immutable records, writer coordination, schema preflight, and publication reconciliation.

The [restore service](../../src/ai_team_team/core/manager/restore/) prepares a detached manager and publishes an accepted runtime generation.

Domain services retain responsibility for authorization and business-specific decisions; a successful database write cannot supply missing consent or a ballot.

## How the Database Supports Continuing Activity

Personal activity can span many provider requests and executions without a single final team response.

Accepted source records and bounded checkpoints therefore preserve progress throughout that activity, while exact receipts identify the authoritative transitions that other operations may rely on.

Worker-side serialization consumes immutable captured values so a slow disk does not read an inconsistent live model window.

The same records distinguish continuing identity from changing authority.

Agent ownership persists across memberships, relationship intervals order historical chat entitlement, and execution records retain their original scope with live checks for protected access and result acceptance.

Temporary audit profiles preserve their own evidence without making short-lived participants permanent ordinary identities.

After interruption, detached validation reconstructs those facts and derives recovery annotations before publishing files and registries.

Only then can scheduling resume eligible people and timers, while uncertain external operations remain evidence for deliberate investigation.

The [transaction guide](Transactions_and_Validation.md#what-an-accepted-change-establishes) explains identity and version roles, and the [recovery guide](Recovery_and_Publication.md#restoration-and-interruption-recovery) follows the full publication and interruption protocol.
