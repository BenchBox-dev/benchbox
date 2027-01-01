# Decide, plan and deliver

An explicit request to `deliver` authorizes tracking and implementing the
named objective, not merely discussing it. Use the one clear current proposal
if no argument is given. If absent or ambiguous, ask and wait before writing.
A request for decisions, planning or review alone does not invoke delivery.
Limit writes to the current project and any others the user explicitly names.
Respect repository gates, approvals, holds and the requested terminal state.

1. **Gather facts first.** Check the agreed goal, prior decisions, existing
   items, claims, branches and PRs. Use the tracker preflight for each
   intended store; stop on a missing or incorrect binding. Do not ask the
   owner to look up facts a tool can establish.
2. **Resolve decisions.** Use the host's blocking question tool. Group
   independent choices in one mobile form where supported, one question per
   decision. Offer radio buttons or checkboxes with context, tradeoffs and
   a recommendation. Preselect a recommendation only for a reversible
   preference, never an owner-only action. Ask dependent questions after the
   prerequisite answer. Without a blocking tool, ask directly and pause
   dependent work. Only an actual answer settles a decision; a skip,
   timeout, cancellation, silence or generic “proceed” does not. Follow the
   project's decision procedure: keep affected work blocked, record open
   questions and sourced answers on the governed items, and never clear an
   unrelated hold.
3. **Plan the whole set.** Use `references/spec.md` and `references/queries.md`
   to reuse, create or update the agreed items. Respect required confirmation
   before saving. Include dependencies, scope limits, owner gates and
   pass/fail evidence. Use `references/review.md` on each item, then map
   every approved outcome and accepted finding to the ordered set. Correct
   omissions and cycles before implementation; report excluded work and why.
4. **Deliver.** Use `references/implement.md` for ready work and
   `references/batch.md` only when explicitly authorized and supported.
   Run independent work in parallel where permitted. While waiting, advance
   other ready work. Stop only when done or all remaining authorized work
   is blocked. Verify delivery before closing items. Report item IDs, checks,
   PRs, outcomes and what would clear each blocker.
