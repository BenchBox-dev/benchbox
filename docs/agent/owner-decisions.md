# Owner decisions

Procedure behind `[OWNER-DECISION-001]` in `AGENTS.md`.

An owner decision is a choice only the owner can make: one an ADR, plan, or
tracker item reserves for the owner, or one whose options change scope, spend,
or published output that no recorded rule covers.

## Look for a rule first

If an ADR, a policy or an earlier owner answer settles the choice, it is the
answer. Apply it, cite it in the pull request and do not ask again. If an older
text says otherwise, correct that text.

Published benchmark results have such a rule. The
[results policy](../internal/adr/adr-results-policy.md) decides whether results
are split, labelled, published, unranked or rerun, and lists the few choices
that stay with the owner.

## Ask

1. Ask through the harness's blocking question tool (`ask`, `ask_question`,
   `AskUserQuestion`), one question per decision.
2. Give the options, the tradeoff, your recommendation, and every recorded
   decision, plan gate, or ADR line an option would change.
3. Treat only a reply to that question as the answer. After any other message
   ("proceed", "continue", "resume"), ask again and work only on what does not
   depend on the decision. Your recommendation stays a recommendation.

In a harness with no blocking tool, end the turn with the question as its last
paragraph.

Release work is the exception to both: put the question to the owner without
blocking or ending the turn, and continue what does not depend on it (see
[the release guide](../internal/release-guide.md#the-flow)). The rules above for
what counts as an answer, and the hold below, still apply.

## Hold the governed work

A sentence in an ADR or an item description leaves a governed item `ready`,
so the next agent to pick ready work builds it. Make the tracker hold it, with
the states `handoffs.md` already defines:

1. On each item the decision governs, state the question in `context`,
   release any claim, and set the item `blocked`.
2. When the owner answers, record the answer on each governed item, quoted
   word for word with its date and source, and move the item back to `open`.

Do step 1 in the turn the decision is found, before starting any item it
governs.
