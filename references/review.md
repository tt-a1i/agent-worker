# Review and triage

Frame the review around the decision the user faces. Identify the target
and intended behavior. Include the user's concerns. Leave room for an
unexpected finding or a conclusion that nothing material needs to change.

> Review this branch against main. What, if anything, should hold up merging?
> For changes you recommend, explain who would encounter the problem, what
> they would lose, and why the fix is worth its ongoing cost.

For a full inventory, include minor observations too. Keep them distinct
from issues that affect the decision.

## Decide what merits a fix

A finding can be real, worth fixing, and still safe to ship without the fix.
The host weighs the evidence before assigning repairs. Severity labels alone
cannot make that decision.

- **What happens if we leave it alone?** Check the actual requirement, how
  users reach the problem, the harm, and whether they can recover. Reproducing
  a behavior proves it can happen. It doesn't establish how often it happens
  or whether the test expects the right behavior.
- **What is the simplest adequate remedy?** Compare the benefit with the
  implementation, ongoing maintenance, risk of regressions, and cost of delay.
  Respect explicit acceptance criteria. Consider a cheaper remedy before
  rejecting a valuable fix because the suggested design is expensive.
  Prefer eliminating a rare case (constrain input, refuse the state, or drop
  the option) over adding branches and tests to support it.

A preview wrapping onto one extra line at an unusual width may be fine if
all content is accessible and fixing it requires a custom layout engine.
Silently dropping data from a saved document can justify blocking a release
even when the trigger is rare. Unknown frequency is not evidence of rarity.
If one missing fact would change the decision, check that fact.

## Act within scope

After a read-only review, pass only accepted work to an authorized writer.
When the user wants review and repair in one run, ask the worker to weigh
the trade-offs before editing. Use writable mode without review flags or
a native target.

```bash
python3 "$runner" claude -C "$repo" <<'TASK'
Review this branch against main for the draft-saving change. Fix defects
where the harm to users warrants the complexity and regression risk.
Verify the affected behavior. Explain any remaining risks. Keep edits local.
TASK
```

For a read-only Codex diff review, a native target (`--base`, `--commit`, or
`--uncommitted`) enforces sandbox protection and accepts no brief. For a custom
question about a local diff, use `--review --strict-read-only` and describe
the target in the prompt.

## Know when to stop

After repairs, verify the diff, required checks, and plausible regressions
in affected behavior. Say which revision you verified. A passing local
repair may still be absent from the branch under review.

- **Stop patching a recurring mechanism:** If the same mechanism draws new
  material findings in two consecutive rounds, stop adding special-case
  patches. Simplify or drop the edge case, invert the rule into a smaller
  allow-condition that removes machinery, or escalate to the user to cut or
  gate it.
- **Spot narrowing rounds and accept residual risk:** Before adding another
  review, ask **what unresolved risk could change our decision, and what
  would this pass establish?** When later rounds require tighter interleaving
  or contrived sequences, they are finding what code theoretically permits
  rather than what users hit. Explicitly accepting a small residual risk is a
  legitimate outcome—if only low-value suggestions remain, finish and report
  any verification gaps. Minor observations need no automatic ticket. Revisit
  an accepted trade-off only if evidence, scope, or requirements change.
