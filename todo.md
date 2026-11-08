# Todo

This document records current work, confirmed unresolved issues, and actionable follow-up.

Completed work belongs in its historical record, and unimplemented architectural research belongs in the [Roadmap](Roadmap/Roadmap.md).

## In Progress

## Known Issues

### Membership Ballot Visibility

Membership ballots retain the actual voter identity, choice, rationale, and `public` preference, but the runtime has no anonymized membership-vote presentation.

Define the intended observers and field visibility before implementing that view; preserve authoritative distinct-voter validation and distinguish stored visibility intent from an anonymity guarantee.

The [membership-voting contract](docs/Dynamic_Delegation.md#6-team-governance--democratic-voting-system) documents the current limitation without removing the intended requirement or changing voting rules.

## Future Plans

Select actionable follow-up explicitly rather than treating research proposals as implementation commitments.

The [archived Todo](docs_archive/todo.md) preserves the previous list unchanged.
