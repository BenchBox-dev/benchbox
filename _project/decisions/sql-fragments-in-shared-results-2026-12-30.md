# SQL fragments in shared result files: owner decision

Date: 2026-12-30
Status: Decided by the owner on 2026-12-30.

## Context

Result files have no field for the text of a query. Parts of a query can still
appear in two places, and anonymized exports keep both:

- **Error messages.** A failed query keeps the database's error message, and
  some databases quote the failing SQL. Anonymization removes secrets, URLs,
  local paths and personal data patterns from messages, not SQL.
- **Captured plans.** The `.plans.json` file holds table and column names and
  filter conditions with their values, such as `l_shipdate > '1995-03-15'`.
  Anonymized exports remove the raw plan text but keep the structured plan.

The queries of the standard benchmarks are public, so this matters only to
someone who runs private queries and then shares the files.

## Decision

These fragments are acceptable in shared result files. BenchBox documents them
and does not remove them.

## Rejected option

Removing SQL from error messages and values from plan filters in anonymized
exports. It would make shared errors and plans less useful.

## Consequences

- The user documentation tells people to check files from private queries
  before they share them.
- A finding that only reports one of these two fragments needs no new decision.
- Secrets, local paths and raw plan text are outside this decision. They must
  still be removed from anonymized exports.
