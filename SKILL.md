---
name: agent-worker
description: >-
  Delegate repository implementation, debugging, plan/architecture critique, or
  independent cross-model code review to local coding agents (`codex`, `claude`,
  `qoder`, `kimi`, `devin`, `minimax`, `pi`, `opencode`, `agy`) from any host agent (Claude Code, Codex,
  Antigravity, Cursor, etc.). Use when the user asks to delegate to
  Codex/Claude/Qoder/Kimi/Devin/MiniMax/Pi/OpenCode/Antigravity or when a task materially benefits from an
  autonomous edit-verify loop, parallel read-only reviews, or a fresh
  second-opinion critique of a design plan or diff.
---

# Agent Worker

## Operating Rules

1. **No premature timeouts or polling:** Omit `--timeout` by default (set only for an explicit user deadline). Run each worker in its own native background call (never detach batches with `> /dev/null &`, which hides `[start]` and errors); never use shell polling loops, timers (`schedule`), short host notification timeouts (3–8 min), or frequent `manage_task(status)` checks. Report only observable milestones—never guess remaining time or claim a run is "wrapping up."
2. **One writer per checkout (host included):** Never launch a second writer while another may still be active. Treat `0 steps`, silence, missing `sid`, or a single platform error as **unknown state**, not "no edits made"—confirm exit and inspect `git status --short` before switching writers.
3. **Read-only scope:** Follow the [review and session rules](#review-and-sessions) below. A read-only request remains read-only across delegation, retries and handoffs. If even temporary output is forbidden, inspect directly in the host.

4. **Verify startup parameters:** Omit `-m` unless you have confirmed the exact model ID via `--doctor`, `<cli> models`, or the user. Immediately check the printed `[start]` line (`model`, `effort`, `tier`, `mode`, `protection`) against explicit user requests (e.g., `-e persistent`) before waiting.
5. **Verify completion beyond exit code:** On exit `0`, read the printed report (`out.md`); on failure, read `failure.md` first. Never equate `exit 0` with business completion—check `git diff`, test evidence, and whether the worker stopped for a decision. Preserve the worker's caveats and uncertainty bounds when summarizing to the user; never inflate a plausible code path into a "100% confirmed root cause."

## Choose a worker

Honor explicit delegation. Otherwise delegate when independent investigation or an edit-test loop adds value. Choose by authorization, availability, capability and existing context, then cost and diversity. Ask before replacing a required backend or model, changing to an unapproved provider or account, expanding write access, or increasing cost beyond approval.

| Backend | Normal run | `--review` | Typical role |
|---|---|---|---|
| Codex | CLI default, medium | CLI default, high | Flagship architecture, complex fixes, high-stakes audits |
| Claude | `opus`, medium | `opus`, high | Flagship implementation & deep reviews |
| Qoder | `DeepSeek-Flash`, **high** | `DeepSeek-Flash`, **high** | Fast/cost-effective triage, cross-review, bounded edits |
| MiniMax | mcode default, medium | mcode default, high | Frontend/UI design & polish |
| Devin | `swe-2-1-high` | same | Heavy backend implementation & deep audits (no `-e`) |
| Antigravity (`agy`) | `gemini-4-neon-high` | same | General coding, debugging & reviews (no `--fork`/`--ephemeral`) |
| Kimi, Pi, OpenCode | local defaults | same | General/second-opinion (`OpenCode --review` uses `--agent plan`) |

Check [backend options and session support](references/backends.md) for flags, isolation, and recovery. Run `--doctor [backend]` to inspect local config and CLI versions (zero model cost).

## Execute & Briefing Principles

Set `runner` to `scripts/run_worker.py` under this skill and `repo` to the checkout. Omit `-d` by default (`run_worker.py` creates a temp run dir and prints `dir=...`; only pass `-d` when archiving across `/compact`).

**High-freedom, unbiased briefing:**
- **Keep briefs thin (boundaries + references, not specs):** State the goal, verifiable raw facts (preserve raw values/sources), necessary **read-only access pointers** (log paths, SSH aliases, read-only endpoints/CLIs, time windows/IDs—never raw secrets; if live timestamps/hosts are cited, either include read-only access pointers or explicitly scope to static code), permission boundaries (point to `AGENTS.md` instead of re-pasting repo rules), and acceptance criteria. When referencing prior investigation/design reports (`out.md`), pass the path plus approved scope, user decisions, and hard invariants—do not re-dictate function-level code or restate the report verbatim. Let the worker choose its own path and design.
- **Keep first-pass investigations, brainstorming, and independent reviews unbiased:** Do not leak host hypotheses, suspect bug checklists (including `such as <specific bug guesses>`), leading rhetorical questions or loaded labels (e.g., *"is X just throwing away Y?"*, *"why not replace A with B?"*), or preferred solutions; invite the worker to challenge assumptions and state plainly when no code defect explains the issue. When stress-testing a specific user idea, mark it as an open hypothesis and invite alternatives. For blind dual-checking ("you and worker both look"), launch the unbiased worker first, investigate independently in host, and reconcile consensus vs. divergences afterward.
- **Live access & user config:** Pass `--include-user-config` only when local MCPs/CLI configs are genuinely needed (note it can activate extra user hooks/rules). For live read-only checks, prefer read-only credentials or endpoints over relying on prompts alone, and ask workers to run a quick read-only probe first, report missing access explicitly, and still finish what can be verified without it.
- **Clear, lightweight handback (no rigid template):** Ask workers to lead with the conclusion and key evidence (`path:line` or commands run), separating confirmed facts from inferences and unknowns without dumping large code blocks. For open discussions or brainstorming, skip report boilerplate altogether and let the worker think freely and challenge assumptions.
- **Context continuity & effort sizing:** For same-branch follow-up fixes on a worker's own diff, prefer `--resume <impl_sid>` at `-e medium` (the normal default effort; escalate to `high` only for complex cross-cutting fixes) instead of cold-starting a new `-e persistent` run. Reserve `-e persistent` / `-e ultra` for explicitly requested or genuinely open-ended deep work, and start fresh only on context rot, capability mismatch, explicit user request, or when true independence is needed.

```bash
python3 "$runner" codex -C "$repo" <<'TASK'
Fix old tags reappearing after the second save. Reproduce with pytest tests/test_tags.py -k save_twice. Preserve the legacy format. Weigh any broader changes against user impact and maintenance cost. Report what changed, commands run, and anything left unverified.
TASK
```

Default instructions for **all** runs forbid unrequested `git commit`/`git push`, credential reads/edits, unrequested dependency installs, and in-repo report files. Heartbeat `[hb]` lines back off from 40s → 80s → 120s during silence and reset on progress.

## Code review judgment

When delegating code reviews or fixes, put the relevant principles below directly in the worker prompt, including on resume when needed. Tailor them to the task and leave unrelated discussions free of review instructions. The runner does not add these principles. For a read-only Codex diff review that needs a brief, use `--review --strict-read-only` and describe the diff in the prompt.

- **Investigate broadly.** Encourage unexpected findings. Check the trigger, the user's actual exposure, and the requirement or invariant at stake. A reproduction shows what happens. Check whether the expected behavior in the test is justified.
- **Decide what merits a change.** Weigh likely harm against implementation cost, ongoing maintenance, and regression risk. Rare data loss or security failures can warrant immediate attention. A minor edge case that requires a new subsystem may warrant leaving the code unchanged. Surface scope changes for a decision and respect the original write permissions.
- **Reassess after fixes.** Verify affected behavior and inspect the diff. Continue when another pass could resolve a material uncertainty, especially if fixes expose a broader problem. When required checks pass, no blockers remain, and further review is unlikely to change the decision, stop even if suggestions remain. Flag unresolved risks and missing verification.
- **Host triage before fixing (stop P2 churn):** After an independent review returns, the host must triage findings instead of forwarding every item blindly to a fix pass. Fix confirmed **P0/P1** blockers (and trivial, zero-risk P2s only); defer edge-case or speculative P2s to follow-ups so repair passes do not introduce new regressions. Aim for **one fix pass + one targeted re-review**—once checks pass and no P0/P1 blockers remain, stop and ship.

## Review-and-Fix

For a high-risk branch with remaining uncertainty, consider a fresh writable review (preferably a different backend). Include the trade-off in the worker brief:

```bash
python3 "$runner" claude -C "$repo" 'Review the branch against main. Follow important leads even if unexpected. Weigh user impact against maintenance and regression costs. Fix worthwhile in-scope defects with targeted tests. Run affected checks. Report blockers, important deferred findings and uncertainties separately.'
```

Inspect `git status --short` and `git diff HEAD` before accepting the result.

## Review and sessions

- Custom `--review` relies on instructions with normal tool and network access. Use runner `-o` to save reports outside the repo.
- For enforced isolation add `--strict-read-only` (Codex offline sandbox or Pi offline read-only tools). Other backends reject it. Keep `-d` and `-o` outside the repo.
- Native Codex diff reviews (`--base`, `--commit`, `--uncommitted`) take no prompt and require sandbox isolation and external output paths.

```bash
python3 "$runner" codex -C "$repo" --review 'Review the diff against main. Follow unexpected leads. Explain who is affected and when. Weigh the harm against maintenance and regression risks, including when deferring a fix makes sense.'
python3 "$runner" codex -C "$repo" --review 'Investigate staging auth_timeout errors between 00:45-01:15 on staging-host-1 (build abc1234, runs #101/#102). Use authorized read-only APIs, host logs, and repo source. Separate confirmed findings, inferences, unknowns, and next checks.'
python3 "$runner" codex -C "$repo" --strict-read-only --base "$base"
```

**Session boundaries:** `--review`, `--resume` and `--fork` are mutually exclusive. For another read-only pass, start a fresh review with the required protections and relevant evidence. Never infer write permission from a finding or a session ID.

Only after fixes are authorized, a short custom review with a confirmed `$d/sid` may resume writable. Omit `--review`, explicitly lift read-only for the approved scope, and repeat any non-default model or effort settings. Native Codex diff reviews cannot resume. See [backend support](references/backends.md) for fork and ephemeral restrictions.

```bash
python3 "$runner" codex -C "$repo" -e high --resume "$(cat "$d/sid")" 'Write access is now authorized only for the accepted issue. Fix it and rerun affected checks. For new findings, weigh user impact against maintenance and regression risk. Flag decisions outside scope.'
```

After a long run or timeout, inspect the checkout, `result.json`, and `failure.md` first, then start a fresh session with a concise handoff and omit `--timeout`. See [recovery and configuration](references/backends.md#recovery-and-configuration) before retrying.
